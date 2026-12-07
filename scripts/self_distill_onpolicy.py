"""On-policy self-distillation for Ling-3.0-tiny (thinking=True -> no-think SFT targets).

Step 1 (on A100 GPU, supports --shard i/N for multi-GPU parallel inference):
  Select a stratified subset of SFT training cases (explicit + silent) and run
  `Ling-3.0-tiny` with `enable_thinking=True` to generate candidate repaired formulas.

Step 2 (merge & sandbox rejection sampling via FormulaExecutorPool):
  Verify every candidate on the exact original table (and all variant tables for silent
  cases). Accept concise, execution-equivalent candidates as On-Policy SFT targets while
  keeping original teacher/programmatic gold for rejected or truncated cases, then export
  the final `sft_train_messages.jsonl`.
"""

from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path
import random
import re
from time import perf_counter

from evaluation.metrics import same_value
from src.dataset_loader import SFT_DATA, excel_formula, save_json
from src.formula_executor import FormulaExecutorPool
from src.prompts import build_messages, extract_formula

A1_REF_RE = re.compile(r"\$?[A-Z]{1,2}\$?[1-9]\d*", re.I)


def load_jsonl(path: Path) -> list[dict]:
    with path.open(encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def select_stratified_subset(
    cases: list[dict],
    n_explicit: int = 200,
    n_silent: int = 200,
    seed: int = 20261127,
) -> list[dict]:
    rng = random.Random(seed)
    explicit = [c for c in cases if c["error"].startswith("#")]
    silent = [c for c in cases if c["error"].startswith("silent_")]

    def _strat_pick(pool: list[dict], total: int) -> list[dict]:
        by_err: dict[str, list[dict]] = {}
        for c in pool:
            by_err.setdefault(c["error"], []).append(c)
        for v in by_err.values():
            rng.shuffle(v)
        picked = []
        while len(picked) < total and any(by_err.values()):
            for k in sorted(by_err):
                if by_err[k] and len(picked) < total:
                    picked.append(by_err[k].pop())
        return picked

    chosen = _strat_pick(explicit, n_explicit) + _strat_pick(silent, n_silent)
    chosen.sort(key=lambda c: c["id"])
    return chosen


def run_generate(args) -> None:
    import torch
    from tqdm import tqdm
    from transformers import AutoModelForCausalLM, AutoTokenizer

    cases = load_jsonl(args.cases)
    subset = select_stratified_subset(
        cases,
        n_explicit=args.n_explicit,
        n_silent=args.n_silent,
        seed=args.seed,
    )
    shard_idx, num_shards = (int(x) for x in args.shard.split("/"))
    my_cases = [c for i, c in enumerate(subset) if i % num_shards == shard_idx]

    done_ids = set()
    if args.resume and args.out.exists():
        for r in load_jsonl(args.out):
            done_ids.add(r["id"])
    pending = [c for c in my_cases if c["id"] not in done_ids]
    args.out.parent.mkdir(parents=True, exist_ok=True)
    if not args.resume and args.out.exists():
        args.out.unlink()

    print(
        f"[shard {shard_idx}/{num_shards}] total={len(my_cases)}, pending={len(pending)}, "
        f"device={args.device}, bs={args.batch_size}, max_new_tokens={args.max_new_tokens}"
    )
    if not pending:
        return

    torch.manual_seed(args.seed + shard_idx)
    if torch.cuda.is_available():
        torch.cuda.manual_seed_all(args.seed + shard_idx)

    tokenizer = AutoTokenizer.from_pretrained(args.model, trust_remote_code=True, local_files_only=args.local_only)
    tokenizer.padding_side = "left"
    if tokenizer.pad_token_id is None:
        tokenizer.pad_token = tokenizer.eos_token

    model = AutoModelForCausalLM.from_pretrained(
        args.model,
        dtype=torch.bfloat16,
        trust_remote_code=True,
        local_files_only=args.local_only,
    ).to(args.device)
    model.eval()

    # Sort by prompt length to minimize padding waste during thinking generation!
    prompted = []
    for c in pending:
        msgs = build_messages(c, mode="repair")
        p = tokenizer.apply_chat_template(
            msgs, tokenize=False, add_generation_prompt=True, enable_thinking=True
        )
        prompted.append((len(p), c, p))
    prompted.sort(key=lambda x: x[0])

    gen_kwargs = dict(
        max_new_tokens=args.max_new_tokens,
        pad_token_id=tokenizer.pad_token_id,
        eos_token_id=tokenizer.eos_token_id,
        do_sample=args.temperature > 0,
        temperature=args.temperature if args.temperature > 0 else None,
        top_p=args.top_p if args.temperature > 0 else None,
        top_k=args.top_k if args.temperature > 0 else None,
    )

    t0 = perf_counter()
    extracted = 0
    with args.out.open("a", encoding="utf-8") as f:
        for i in tqdm(range(0, len(prompted), args.batch_size), desc=f"self-distill-{shard_idx}"):
            batch = prompted[i : i + args.batch_size]
            prompts = [x[2] for x in batch]
            enc = tokenizer(
                prompts,
                return_tensors="pt",
                padding=True,
                add_special_tokens=False,
                return_token_type_ids=False,
            ).to(args.device)
            in_len = enc["input_ids"].shape[1]
            with torch.inference_mode():
                out_ids = model.generate(**enc, **gen_kwargs)
            for j, (_, c, _) in enumerate(batch):
                new_ids = out_ids[j, in_len:]
                comp_len = int((new_ids != tokenizer.pad_token_id).sum().item())
                raw = tokenizer.decode(new_ids, skip_special_tokens=True)
                formula = extract_formula(raw, thinking_in_prompt=True)
                extracted += formula is not None
                f.write(
                    json.dumps(
                        dict(
                            id=c["id"],
                            error=c["error"],
                            candidate=formula,
                            completion_tokens=comp_len,
                            truncated="</think>" not in raw,
                        ),
                        ensure_ascii=False,
                    )
                    + "\n"
                )
            f.flush()
    dt = perf_counter() - t0
    print(f"[shard {shard_idx}/{num_shards}] done in {dt:.1f}s, extracted={extracted}/{len(pending)}")


def run_merge(args) -> None:
    cases = load_jsonl(args.cases)
    cand_map: dict[str, dict] = {}
    for p in args.candidates:
        for r in load_jsonl(p):
            cand_map[r["id"]] = r

    stats = Counter()
    accepted_by_error = Counter()
    replaced_by_error = Counter()
    updated_cases = []

    with FormulaExecutorPool(workers=args.workers) as pool:
        for c in cases:
            rec = dict(c)
            cand_row = cand_map.get(c["id"])
            if cand_row is None:
                updated_cases.append(rec)
                continue
            stats["sampled_total"] += 1
            cand_raw = cand_row.get("candidate")
            if not isinstance(cand_raw, str):
                stats["rejected_no_extract"] += 1
                updated_cases.append(rec)
                continue
            try:
                cand = excel_formula(cand_raw)
            except Exception:
                stats["rejected_invalid"] += 1
                updated_cases.append(rec)
                continue

            gold = excel_formula(c["gold"])
            bad = excel_formula(c["bad"])
            # Reject overly verbose / convoluted formulas or unchanged bad formulas.
            if cand.strip().lower() == bad.strip().lower():
                stats["rejected_same_as_bad"] += 1
                updated_cases.append(rec)
                continue
            if not A1_REF_RE.search(cand) or len(cand) > max(len(gold) * 1.45 + 15, 110):
                stats["rejected_too_long_or_const"] += 1
                updated_cases.append(rec)
                continue

            # Exact sandbox equivalence verification across original (+ all variant tables for silent).
            tables = [c["table"], *c.get("variants", [])]
            ok_all = True
            for tbl in tables:
                gr = pool.execute(tbl, c["target"], gold).as_dict()
                cr = pool.execute(tbl, c["target"], cand).as_dict()
                if gr["status"] != "ok" or cr["status"] != "ok" or not same_value(gr["value"], cr["value"]):
                    ok_all = False
                    break
            if not ok_all:
                stats["rejected_sandbox_mismatch"] += 1
                updated_cases.append(rec)
                continue

            stats["accepted_total"] += 1
            accepted_by_error[c["error"]] += 1
            if cand.strip() != gold.strip():
                rec["orig_gold"] = gold
                rec["gold"] = cand
                rec["on_policy_distilled"] = True
                stats["replaced_with_onpolicy"] += 1
                replaced_by_error[c["error"]] += 1
            else:
                rec["on_policy_distilled"] = True
                stats["matched_exact_gold"] += 1
            updated_cases.append(rec)

    args.out_cases.parent.mkdir(parents=True, exist_ok=True)
    args.out_cases.write_text(
        "".join(json.dumps(c, ensure_ascii=False) + "\n" for c in updated_cases),
        encoding="utf-8",
    )
    with args.out_messages.open("w", encoding="utf-8") as mf:
        for c in updated_cases:
            msgs = build_messages(c, mode="repair")
            msgs.append({"role": "assistant", "content": excel_formula(c["gold"])})
            mf.write(
                json.dumps(
                    dict(
                        id=c["id"],
                        split=c["split"],
                        lang=c.get("lang", "en"),
                        error=c["error"],
                        subtype=c["subtype"],
                        source=c["source"],
                        teacher=c.get("teacher"),
                        on_policy_distilled=bool(c.get("on_policy_distilled", False)),
                        source_table_sha256=c["source_table_sha256"],
                        messages=msgs,
                    ),
                    ensure_ascii=False,
                )
                + "\n"
            )
    summary = dict(
        stats=dict(stats),
        accepted_by_error=dict(accepted_by_error),
        replaced_by_error=dict(replaced_by_error),
    )
    if args.summary_out:
        save_json(args.summary_out, summary)
    print(json.dumps(summary, ensure_ascii=False, indent=2))


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    g = sub.add_parser("generate")
    g.add_argument("--model", default="inclusionAI/Ling-3.0-tiny")
    g.add_argument("--local-only", action="store_true")
    g.add_argument("--cases", type=Path, default=SFT_DATA / "v1/sft_train_cases.jsonl")
    g.add_argument("--n-explicit", type=int, default=200)
    g.add_argument("--n-silent", type=int, default=200)
    g.add_argument("--shard", default="0/1", help="Shard spec like 0/2 or 1/2.")
    g.add_argument("--device", default="cuda:0")
    g.add_argument("--batch-size", type=int, default=16)
    g.add_argument("--max-new-tokens", type=int, default=768)
    g.add_argument("--temperature", type=float, default=0.7)
    g.add_argument("--top-p", type=float, default=0.95)
    g.add_argument("--top-k", type=int, default=20)
    g.add_argument("--seed", type=int, default=20261127)
    g.add_argument("--resume", action="store_true")
    g.add_argument("--out", type=Path, required=True)

    m = sub.add_parser("merge")
    m.add_argument("--cases", type=Path, default=SFT_DATA / "v1/sft_train_cases.jsonl")
    m.add_argument("--candidates", type=Path, nargs="+", required=True)
    m.add_argument("--workers", type=int, default=4)
    m.add_argument("--out-cases", type=Path, default=SFT_DATA / "v1/sft_train_cases_distilled.jsonl")
    m.add_argument("--out-messages", type=Path, default=SFT_DATA / "v1/sft_train_messages.jsonl")
    m.add_argument("--summary-out", type=Path, default=SFT_DATA / "v1/sft_self_distill_summary.json")

    args = ap.parse_args()
    if args.cmd == "generate":
        run_generate(args)
    else:
        run_merge(args)


if __name__ == "__main__":
    main()
