"""Side-by-side comparison of SFT LoRA vs Base baselines on FoRepBench (568) and Silent Blind Test (120)."""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path

import re

from evaluation.metrics import fraction, same_value
from src.dataset_loader import excel_formula, read_json, save_json


def _load_jsonl(path: Path) -> list[dict]:
    with path.open(encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def _orig_ok(row: dict) -> bool:
    t0 = row["runs"][0]
    return t0["gold"]["status"] == "ok" and t0["pred"]["status"] == "ok" and same_value(t0["gold"]["value"], t0["pred"]["value"])


def _multi_ok(row: dict) -> bool:
    return all(
        t["gold"]["status"] == "ok" and t["pred"]["status"] == "ok" and same_value(t["gold"]["value"], t["pred"]["value"])
        for t in row["runs"]
    )


def _norm_formula(s: str | None) -> str:
    if not isinstance(s, str):
        return ""
    return "".join(s.strip().upper().split())


GUARD_ON_DENOM_RE = re.compile(r"/\s*\(?\s*(IFERROR|IFNA|IF)\(", re.I)
GUARD_RE = re.compile(r"\b(IFERROR|IFNA|IF)\(", re.I)
FALLBACK_VALUES = ("", 0)


def _is_fallback(v) -> bool:
    return any(same_value(v, f) for f in FALLBACK_VALUES)


def _lenient_ok(row: dict) -> bool:
    """Original-table accuracy that treats `0` and `""` as interchangeable #DIV/0! fallbacks.

    Only applies when both gold and prediction are guarded (IF/IFERROR) and both land on a
    fallback value; numeric results must still match exactly.
    """
    if _orig_ok(row):
        return True
    if row.get("error") != "#DIV/0!":
        return False
    t0 = row["runs"][0]
    g, p = t0["gold"], t0["pred"]
    if g["status"] != "ok" or p["status"] != "ok":
        return False
    pred, ref = row.get("prediction") or "", row.get("reference") or ""
    return (
        _is_fallback(g["value"])
        and _is_fallback(p["value"])
        and bool(GUARD_RE.search(pred))
        and bool(GUARD_RE.search(ref))
        and not GUARD_ON_DENOM_RE.search(pred)
    )


def _split_div(norm: str) -> tuple[str, str] | None:
    i = norm.find("/")
    return (norm[:i], norm[i + 1 :]) if i >= 0 else None


def _hard_errors(row: dict, bad: str | None) -> list[str]:
    """Structural (non-convention) failure tags for #DIV/0! predictions."""
    if row.get("error") != "#DIV/0!":
        return []
    pred = row.get("prediction") or ""
    tags = []
    if GUARD_ON_DENOM_RE.search(pred):
        tags.append("guard_on_denominator")
    npred, nbad = _norm_formula(pred), _norm_formula(bad)
    if npred and nbad and npred != nbad and not GUARD_RE.search(pred):
        sp, sb = _split_div(npred), _split_div(nbad)
        if sp and sb and sp[0] == sb[0] and sp[1] != sb[1]:
            tags.append("denominator_swapped")
        elif not sp:
            tags.append("division_removed")
    return tags


def _diagnostics(rows: dict[str, dict], bad_by_id: dict[str, str]) -> dict:
    lenient = sum(_lenient_ok(r) for r in rows.values())
    strict = sum(_orig_ok(r) for r in rows.values())
    per_err = defaultdict(lambda: Counter())
    hard = Counter()
    for ident, r in rows.items():
        err = r["error"]
        per_err[err]["total"] += 1
        per_err[err]["strict_ok"] += int(_orig_ok(r))
        per_err[err]["lenient_ok"] += int(_lenient_ok(r))
        for tag in _hard_errors(r, bad_by_id.get(ident)):
            hard[tag] += 1
    n = len(rows)
    return dict(
        strict_orig_acc=fraction(strict, n),
        lenient_orig_acc=fraction(lenient, n),
        convention_only_rescued=lenient - strict,
        per_error={k: dict(v) for k, v in sorted(per_err.items())},
        div0_hard_errors=dict(hard),
        div0_hard_errors_total=sum(hard.values()),
    )


def compare_panel(
    base_scores_path: Path,
    sft_scores_path: Path,
    *,
    cases_path: Path | None = None,
    multi_test: bool = False,
) -> dict:
    base = read_json(base_scores_path)
    sft = read_json(sft_scores_path)
    b_rows = {r["id"]: r for r in base["rows"]}
    s_rows = {r["id"]: r for r in sft["rows"]}

    bad_by_id: dict[str, str] = {}
    if cases_path and cases_path.exists():
        for c in _load_jsonl(cases_path):
            bad_by_id[c["id"]] = excel_formula(c["bad"])
    else:
        from src.dataset_loader import forep_records
        for c in forep_records():
            bad_by_id[c["id"]] = excel_formula(c["bad"])

    check = _multi_ok if multi_test else _orig_ok
    both_ok = sft_only = base_only = both_wrong = 0
    per_err = defaultdict(lambda: Counter())
    sft_copied_bad = Counter()
    base_copied_bad = Counter()
    sft_fail_status = Counter()

    for ident, sr in s_rows.items():
        br = b_rows[ident]
        err = sr["error"]
        ok_s = check(sr)
        ok_b = check(br)
        per_err[err]["total"] += 1
        per_err[err]["sft_orig_ok"] += int(_orig_ok(sr))
        per_err[err]["base_orig_ok"] += int(_orig_ok(br))
        if multi_test:
            per_err[err]["sft_multi_ok"] += int(ok_s)
            per_err[err]["base_multi_ok"] += int(ok_b)
        if ok_s and ok_b:
            both_ok += 1
            per_err[err]["both_ok"] += 1
        elif ok_s and not ok_b:
            sft_only += 1
            per_err[err]["sft_only_ok"] += 1
        elif not ok_s and ok_b:
            base_only += 1
            per_err[err]["base_only_ok"] += 1
        else:
            both_wrong += 1
            per_err[err]["both_wrong"] += 1

        nbad = _norm_formula(bad_by_id.get(ident))
        if nbad and _norm_formula(sr.get("prediction")) == nbad:
            sft_copied_bad[err] += 1
        if nbad and _norm_formula(br.get("prediction")) == nbad:
            base_copied_bad[err] += 1
        if not ok_s:
            p0 = sr["runs"][0]["pred"]
            tag = f"{p0['status']}:{p0.get('error_type')}" if p0["status"] == "excel_error" else p0["status"]
            sft_fail_status[tag] += 1

    return dict(
        base_metrics=base["metrics"],
        sft_metrics=sft["metrics"],
        paired_matrix=dict(
            both_ok=both_ok,
            sft_only_ok=sft_only,
            base_only_ok=base_only,
            both_wrong=both_wrong,
            net_gain=sft_only - base_only,
        ),
        per_error={k: dict(v) for k, v in sorted(per_err.items())},
        base_copied_bad=dict(base_copied_bad),
        sft_copied_bad=dict(sft_copied_bad),
        base_copied_bad_total=sum(base_copied_bad.values()),
        sft_copied_bad_total=sum(sft_copied_bad.values()),
        sft_failure_statuses=dict(sft_fail_status.most_common()),
        base_diagnostics=_diagnostics(b_rows, bad_by_id),
        sft_diagnostics=_diagnostics(s_rows, bad_by_id),
        lenient_paired_matrix=_paired(b_rows, s_rows, _lenient_ok),
    )


def _paired(b_rows: dict, s_rows: dict, check) -> dict:
    m = Counter()
    for ident, sr in s_rows.items():
        ok_s, ok_b = check(sr), check(b_rows[ident])
        m["both_ok" if ok_s and ok_b else "sft_only_ok" if ok_s else "base_only_ok" if ok_b else "both_wrong"] += 1
    return dict(**m, net_gain=m["sft_only_ok"] - m["base_only_ok"])


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--base", required=True, type=Path)
    ap.add_argument("--sft", required=True, type=Path)
    ap.add_argument("--cases", type=Path, default=None)
    ap.add_argument("--multi-test", action="store_true")
    ap.add_argument("--out", type=Path, default=None)
    args = ap.parse_args()
    res = compare_panel(args.base, args.sft, cases_path=args.cases, multi_test=args.multi_test)
    if args.out:
        save_json(args.out, res)
    print(json.dumps(res, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
