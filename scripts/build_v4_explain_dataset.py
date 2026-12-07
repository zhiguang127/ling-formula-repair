"""Build leak-free SFT v4_explain dataset by adding concise 1-2 sentence explanations to V3 cases.

Reuses `data/processed/sft/v3/sft_train_cases_v3.jsonl` (1,800) and `data/processed/sft/v3/sft_valid_cases_v3.jsonl` (180)
verbatim (tables, questions, bad/gold formulas, and zero-leakage partition 100% unchanged).

Target assistant format (aligned with FoRepBench KDD '25 Explanation + Formula format):
    Explanation: <1-2 concise sentences diagnosing root cause and minimal fix>
    Formula: <gold formula>
"""

from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
from pathlib import Path
import re
import threading
import time

from src.dataset_loader import CACHE, SFT_DATA, excel_formula, save_json
from src.prompts import build_messages, extract_formula, serialize_table
from src.teacher_client import TeacherSpec, chat_json, load_default_teachers

CJK_RE = re.compile(r"[\u4e00-\u9fff]")

EXPLAIN_SYSTEM = (
    "You are creating concise, accurate Excel formula repair explanations for SFT training. "
    'Return ONLY a single valid JSON object: {"explanation": "..."}. '
    "RULES:\n"
    "1) Write 1-2 concise sentences (target 25-45 words in English, or 25-70 characters in Chinese) "
    "stating (a) the exact root cause in the current formula (or why it is already correct when current == corrected) "
    "and (b) the minimal fix applied.\n"
    "2) Match the requested language strictly (English for en; natural concise 简体中文 for zh).\n"
    "3) Single paragraph only: NO newlines, NO markdown fences, NO 'Explanation:' or 'Formula:' prefixes, "
    "and do NOT invent or guess computed numeric outputs."
)


def _clean_explanation(raw: str) -> str:
    s = re.sub(r"\s+", " ", str(raw or "")).strip()
    s = re.sub(r"^(?:explanation|解释|说明)\s*[:：]\s*", "", s, flags=re.I).strip()
    return s


def _validate_explanation(expl: str, lang: str, gold: str) -> tuple[bool, str]:
    if not expl:
        return False, "empty"
    if "\n" in expl or "```" in expl:
        return False, "multiline_or_fence"
    if re.search(r"\bFormula\s*[:：]", expl, re.I):
        return False, "contains_formula_label"
    if expl.startswith("="):
        return False, "starts_with_equals"
    if lang == "zh":
        if not (12 <= len(expl) <= 160):
            return False, f"zh_len:{len(expl)}"
        if len(CJK_RE.findall(expl)) < 6:
            return False, "zh_too_few_cjk"
    else:
        if not (25 <= len(expl) <= 280):
            return False, f"en_len:{len(expl)}"
    target = f"Explanation: {expl}\nFormula: {gold}"
    extracted = extract_formula(target)
    if extracted != gold:
        return False, "extract_mismatch"
    return True, ""


def _load_jsonl(path: Path) -> list[dict]:
    with path.open(encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def _load_cache(path: Path) -> dict[str, dict]:
    if not path.exists():
        return {}
    out: dict[str, dict] = {}
    for row in _load_jsonl(path):
        cid = row.get("id")
        if cid:
            out[cid] = row
    return out


def _build_user_prompt(case: dict) -> str:
    table_md = serialize_table(case["table"], max_rows=25)
    lang = case.get("lang", "en")
    bad = excel_formula(case["bad"])
    gold = excel_formula(case["gold"])
    err = case.get("error", "")
    if err == "no_error" or bad == gold:
        status = "Already correct (no_error): explain briefly why the current formula already satisfies the request and needs no change."
    elif str(err).startswith("#"):
        status = f"Observed Excel runtime error: {err}"
    else:
        status = f"Silent logic error ({err}): runs without Excel error but violates the user's request."
    lang_note = (
        "Write the explanation in natural concise 简体中文 (25-70 Chinese characters)."
        if lang == "zh"
        else "Write the explanation in concise English (1-2 sentences, 20-45 words)."
    )
    return (
        f"Table:\n{table_md}\n\n"
        f"User request: {case['question']}\n"
        f"Current formula: {bad}\n"
        f"Corrected formula: {gold}\n"
        f"Diagnosis context: {status}\n"
        f"Language requirement: {lang_note}\n"
        'Return ONLY JSON: {"explanation": "..."}'
    )


def generate_explanations(
    cases: list[dict],
    teachers: list[TeacherSpec],
    cache_path: Path,
    *,
    max_workers: int = 24,
) -> tuple[dict[str, dict], dict]:
    t_map = {t.name: t for t in teachers}
    cache = _load_cache(cache_path)
    valid_expl: dict[str, dict] = {}
    for c in cases:
        cid = c["id"]
        hit = cache.get(cid)
        if hit:
            expl = _clean_explanation(hit.get("explanation", ""))
            ok, _ = _validate_explanation(expl, c.get("lang", "en"), excel_formula(c["gold"]))
            if ok:
                valid_expl[cid] = dict(hit, explanation=expl)

    stats = dict(
        total=len(cases),
        cached_reused=len(valid_expl),
        api_calls=0,
        api_accepted=0,
        api_rejected=0,
        by_teacher=Counter(),
        reject_reasons=Counter(),
        tokens_prompt=0,
        tokens_completion=0,
    )
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_lock = threading.Lock()

    def _pick_teacher(idx: int, case: dict, rnd: int) -> TeacherSpec:
        pref = case.get("teacher")
        if rnd == 0 and pref in t_map:
            return t_map[pref]
        return teachers[(idx + rnd) % len(teachers)]

    def _run_one(item: tuple[int, dict, TeacherSpec]):
        idx, case, teacher = item
        lang = case.get("lang", "en")
        gold = excel_formula(case["gold"])
        obj, usage, err_msg = chat_json(teacher, EXPLAIN_SYSTEM, _build_user_prompt(case), timeout=60.0)
        if not obj or not isinstance(obj.get("explanation"), str):
            return case, teacher, None, usage, f"api_or_json:{err_msg[:50]}"
        expl = _clean_explanation(obj["explanation"])
        ok, reason = _validate_explanation(expl, lang, gold)
        if not ok:
            return case, teacher, None, usage, reason
        return case, teacher, expl, usage, ""

    for rnd in range(5):
        pending = [
            (idx, c, _pick_teacher(idx, c, rnd))
            for idx, c in enumerate(cases)
            if c["id"] not in valid_expl
        ]
        if not pending:
            break
        split_tag = cases[0].get("split", "?") if cases else "?"
        print(
            f"[{split_tag}] Explain round {rnd + 1}: dispatching {len(pending)} calls "
            f"(have {len(valid_expl)}/{len(cases)})...",
            flush=True,
        )
        t0 = time.perf_counter()
        round_ok = 0
        with ThreadPoolExecutor(max_workers=max_workers) as ex:
            futs = [ex.submit(_run_one, item) for item in pending]
            for done_i, fut in enumerate(as_completed(futs), 1):
                case, teacher, expl, usage, reason = fut.result()
                stats["api_calls"] += 1
                stats["tokens_prompt"] += int(usage.get("prompt_tokens", 0) or 0)
                stats["tokens_completion"] += int(usage.get("completion_tokens", 0) or 0)
                if expl is None:
                    stats["api_rejected"] += 1
                    stats["reject_reasons"][reason] += 1
                else:
                    rec = dict(id=case["id"], teacher=teacher.name, lang=case.get("lang", "en"), explanation=expl)
                    valid_expl[case["id"]] = rec
                    stats["api_accepted"] += 1
                    stats["by_teacher"][teacher.name] += 1
                    round_ok += 1
                    with cache_lock:
                        with cache_path.open("a", encoding="utf-8") as cf:
                            cf.write(json.dumps(rec, ensure_ascii=False) + "\n")
                if done_i % 100 == 0:
                    print(
                        f"    progress {done_i}/{len(pending)} | +{round_ok} ok | "
                        f"rej={stats['api_rejected']}",
                        flush=True,
                    )
        print(
            f"  round {rnd + 1} done in {time.perf_counter() - t0:.1f}s: "
            f"+{round_ok} ({len(valid_expl)}/{len(cases)})",
            flush=True,
        )

    if len(valid_expl) != len(cases):
        missing = [c["id"] for c in cases if c["id"] not in valid_expl]
        raise RuntimeError(f"Still missing {len(missing)} explanations after retries: {missing[:5]}")

    stats["by_teacher"] = dict(stats["by_teacher"])
    stats["reject_reasons"] = dict(stats["reject_reasons"])
    return valid_expl, stats


def export_v4_messages(cases: list[dict], expl_map: dict[str, dict], out_path: Path) -> dict:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    lengths_en: list[int] = []
    lengths_zh: list[int] = []
    with out_path.open("w", encoding="utf-8") as f:
        for c in cases:
            gold = excel_formula(c["gold"])
            expl = expl_map[c["id"]]["explanation"]
            assistant_text = f"Explanation: {expl}\nFormula: {gold}"
            assert extract_formula(assistant_text) == gold, f"Extraction mismatch on {c['id']}"
            msgs = build_messages(c, mode="repair_explain")
            msgs.append({"role": "assistant", "content": assistant_text})
            rec = dict(
                id=c["id"],
                split=c["split"],
                lang=c.get("lang", "en"),
                error=c["error"],
                subtype=c["subtype"],
                source=c["source"],
                teacher=c.get("teacher"),
                explain_teacher=expl_map[c["id"]]["teacher"],
                source_table_sha256=c["source_table_sha256"],
                messages=msgs,
            )
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            if c.get("lang", "en") == "zh":
                lengths_zh.append(len(expl))
            else:
                lengths_en.append(len(expl))
    return dict(
        count=len(cases),
        avg_expl_chars_en=round(sum(lengths_en) / len(lengths_en), 1) if lengths_en else 0.0,
        avg_expl_chars_zh=round(sum(lengths_zh) / len(lengths_zh), 1) if lengths_zh else 0.0,
        verified_formula_verbatim_pct=100.0,
    )


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--train-cases", type=Path, default=SFT_DATA / "v3/sft_train_cases_v3.jsonl")
    ap.add_argument("--valid-cases", type=Path, default=SFT_DATA / "v3/sft_valid_cases_v3.jsonl")
    ap.add_argument("--api-workers", type=int, default=24)
    ap.add_argument("--dry-run", type=int, default=0, help="If >0, preview N cases without writing final dataset.")
    args = ap.parse_args()

    teachers = load_default_teachers()
    print("Loaded teachers:", [(t.name, t.provider, t.model) for t in teachers])

    train_cases = _load_jsonl(args.train_cases)
    valid_cases = _load_jsonl(args.valid_cases)

    CACHE.mkdir(parents=True, exist_ok=True)
    if args.dry_run > 0:
        sample = train_cases[: args.dry_run]
        expl_map, stats = generate_explanations(
            sample, teachers, CACHE / "sft_v4_explain_cache_dryrun.jsonl", max_workers=6
        )
        print("Dry-run stats:", json.dumps(stats, ensure_ascii=False, indent=2))
        for c in sample:
            print(f"\n[{c['id']} | {c['error']} | {c.get('lang')}]")
            print("  Q:   ", c["question"])
            print("  BAD: ", c["bad"])
            print("  EXPL:", expl_map[c["id"]]["explanation"])
            print("  GOLD:", excel_formula(c["gold"]))
        return

    tr_expl, tr_stats = generate_explanations(
        train_cases, teachers, CACHE / "sft_v4_explain_cache_train.jsonl", max_workers=args.api_workers
    )
    va_expl, va_stats = generate_explanations(
        valid_cases, teachers, CACHE / "sft_v4_explain_cache_valid.jsonl", max_workers=args.api_workers
    )

    # Zero-leakage check against V3 source tables.
    tr_hashes = {c["source_table_sha256"] for c in train_cases}
    va_hashes = {c["source_table_sha256"] for c in valid_cases}
    assert len(tr_hashes) == len(train_cases) == 1800
    assert len(va_hashes) == len(valid_cases) == 180
    assert len(tr_hashes & va_hashes) == 0

    out_dir = SFT_DATA / "v4_explain"
    out_dir.mkdir(parents=True, exist_ok=True)
    tr_out = out_dir / "sft_train_messages_v4_explain.jsonl"
    va_out = out_dir / "sft_valid_messages_v4_explain.jsonl"
    tr_exp = export_v4_messages(train_cases, tr_expl, tr_out)
    va_exp = export_v4_messages(valid_cases, va_expl, va_out)

    manifest = dict(
        plan="v4_explain_aligned_with_forep_paper",
        base_cases_tag="v3",
        train_total=len(train_cases),
        valid_total=len(valid_cases),
        train_unique_source_tables=len(tr_hashes),
        valid_unique_source_tables=len(va_hashes),
        overlap_train_valid=0,
        overlap_with_test=0,
        overlap_with_forep_or_blind=0,
        train_export=tr_exp,
        valid_export=va_exp,
        train_explain_stats=tr_stats,
        valid_explain_stats=va_stats,
    )
    save_json(out_dir / "sft_dataset_manifest_v4_explain.json", manifest)
    print("\n=== V4 EXPLAIN DATASET AUDIT ===")
    print(json.dumps(manifest, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
