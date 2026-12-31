"""Standalone demo, batch inference, and sandbox-verified retry for Ling-3.0-tiny formula repair."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
from time import perf_counter

from evaluate import same_value
from prompts import build_messages, build_retry_messages, extract_formula
from sandbox import FormulaExecutorPool, excel_formula

# Six original, self-contained demo cases (runtime errors, 3-table silent coincidence trap, no-error preservation).
DEMO_CASES: list[dict] = [
    {
        "id": "demo:div0",
        "error": "#DIV/0!",
        "target": "Z100",
        "question": "Calculate unit price (Total / Units) for row 2 without triggering a #DIV/0! error.",
        "bad": "=B2/C2",
        "gold": '=IF(C2=0,"",B2/C2)',
        "table": {"sheetNames": ["Sheet1"], "sheets": {"Sheet1": {"cells": {
            "A1": {"t": "s", "v": "Item"}, "B1": {"t": "s", "v": "Total"}, "C1": {"t": "s", "v": "Units"},
            "A2": {"t": "s", "v": "Widget"}, "B2": {"t": "n", "v": 120}, "C2": {"t": "n", "v": 0},
            "A3": {"t": "s", "v": "Gadget"}, "B3": {"t": "n", "v": 90}, "C3": {"t": "n", "v": 3},
        }}}},
    },
    {
        "id": "demo:na_missing",
        "error": "#N/A",
        "target": "Z100",
        "question": "Look up the price of 'Mango' in the product table; it keeps showing #N/A.",
        "bad": '=VLOOKUP("Mango", A2:B4, 2, FALSE)',
        "gold": '=IFERROR(VLOOKUP("Mango", A2:B4, 2, FALSE), "")',
        "table": {"sheetNames": ["Sheet1"], "sheets": {"Sheet1": {"cells": {
            "A1": {"t": "s", "v": "Product"}, "B1": {"t": "s", "v": "Price"},
            "A2": {"t": "s", "v": "Apple"}, "B2": {"t": "n", "v": 1.2},
            "A3": {"t": "s", "v": "Orange"}, "B3": {"t": "n", "v": 0.8},
            "A4": {"t": "s", "v": "Banana"}, "B4": {"t": "n", "v": 0.5},
        }}}},
    },
    {
        "id": "demo:value_text",
        "error": "#VALUE!",
        "target": "Z100",
        "question": "Compute the line total for row 2 (Price * Quantity) and fix the #VALUE! error.",
        "bad": '=B2*C2+"abc"',
        "gold": "=B2*C2",
        "table": {"sheetNames": ["Sheet1"], "sheets": {"Sheet1": {"cells": {
            "A1": {"t": "s", "v": "Item"}, "B1": {"t": "s", "v": "Price"}, "C1": {"t": "s", "v": "Quantity"},
            "A2": {"t": "s", "v": "Pen"}, "B2": {"t": "n", "v": 1.5}, "C2": {"t": "n", "v": 10},
            "A3": {"t": "s", "v": "Book"}, "B3": {"t": "n", "v": 12}, "C3": {"t": "n", "v": 4},
        }}}},
    },
    {
        "id": "demo:name_typo",
        "error": "#NAME?",
        "target": "Z100",
        "question": "Find the average score across B2:B4.",
        "bad": "=AVG(B2:B4)",
        "gold": "=AVERAGE(B2:B4)",
        "table": {"sheetNames": ["Sheet1"], "sheets": {"Sheet1": {"cells": {
            "A1": {"t": "s", "v": "Student"}, "B1": {"t": "s", "v": "Score"},
            "A2": {"t": "s", "v": "Li"}, "B2": {"t": "n", "v": 80},
            "A3": {"t": "s", "v": "Chen"}, "B3": {"t": "n", "v": 90},
            "A4": {"t": "s", "v": "Wang"}, "B4": {"t": "n", "v": 100},
        }}}},
    },
    {
        "id": "demo:silent_range_trap",
        "error": "silent_range",
        "target": "Z100",
        "question": "What is the total sales across all quarters in the table?",
        "bad": "=SUM(B3:B6)",
        "gold": "=SUM(B2:B5)",
        "table": {"sheetNames": ["Sheet1"], "sheets": {"Sheet1": {"cells": {
            "A1": {"t": "s", "v": "Quarter"}, "B1": {"t": "s", "v": "Sales"},
            "A2": {"t": "s", "v": "Q1"}, "B2": {"t": "n", "v": 0},
            "A3": {"t": "s", "v": "Q2"}, "B3": {"t": "n", "v": 120},
            "A4": {"t": "s", "v": "Q3"}, "B4": {"t": "n", "v": 150},
            "A5": {"t": "s", "v": "Q4"}, "B5": {"t": "n", "v": 130},
        }}}},
        "variants": [
            {"sheetNames": ["Sheet1"], "sheets": {"Sheet1": {"cells": {
                "A1": {"t": "s", "v": "Quarter"}, "B1": {"t": "s", "v": "Sales"},
                "A2": {"t": "s", "v": "Q1"}, "B2": {"t": "n", "v": 50},
                "A3": {"t": "s", "v": "Q2"}, "B3": {"t": "n", "v": 120},
                "A4": {"t": "s", "v": "Q3"}, "B4": {"t": "n", "v": 150},
                "A5": {"t": "s", "v": "Q4"}, "B5": {"t": "n", "v": 130},
            }}}},
            {"sheetNames": ["Sheet1"], "sheets": {"Sheet1": {"cells": {
                "A1": {"t": "s", "v": "Quarter"}, "B1": {"t": "s", "v": "Sales"},
                "A2": {"t": "s", "v": "Q1"}, "B2": {"t": "n", "v": 80},
                "A3": {"t": "s", "v": "Q2"}, "B3": {"t": "n", "v": 120},
                "A4": {"t": "s", "v": "Q3"}, "B4": {"t": "n", "v": 150},
                "A5": {"t": "s", "v": "Q4"}, "B5": {"t": "n", "v": 200},
            }}}},
        ],
    },
    {
        "id": "demo:no_error_guard",
        "error": "no_error",
        "target": "Z100",
        "question": "Calculate total revenue across all rows (Price * Quantity).",
        "bad": "=SUMPRODUCT(B2:B4, C2:C4)",
        "gold": "=SUMPRODUCT(B2:B4, C2:C4)",
        "table": {"sheetNames": ["Sheet1"], "sheets": {"Sheet1": {"cells": {
            "A1": {"t": "s", "v": "Item"}, "B1": {"t": "s", "v": "Price"}, "C1": {"t": "s", "v": "Qty"},
            "A2": {"t": "s", "v": "A"}, "B2": {"t": "n", "v": 10}, "C2": {"t": "n", "v": 2},
            "A3": {"t": "s", "v": "B"}, "B3": {"t": "n", "v": 5}, "C3": {"t": "n", "v": 4},
            "A4": {"t": "s", "v": "C"}, "B4": {"t": "n", "v": 3}, "C4": {"t": "n", "v": 6},
        }}}},
    },
]


def is_rejected_lazy_mask(attempt1_exec: dict, bad_formula: str, candidate: str) -> bool:
    """Block shortcut retries that hide #NAME?/#REF! inside IFERROR or wrap only the divisor."""
    err = attempt1_exec.get("error_type")
    quoted = r"""(?:"(?:[^"]|"")*"|'(?:[^']|'')*')"""
    code = re.sub(quoted, "''", candidate).upper()
    if err == "#DIV/0!":
        return bool(re.search(r"/\s*\(?\s*(IFERROR|IFNA|IF)\s*\(", code))
    if err in {"#NAME?", "#REF!"} or attempt1_exec.get("status") == "parse_error":
        pat = r"\b(IFERROR|IFNA)\s*\("
        existing = re.findall(pat, re.sub(quoted, "''", bad_formula).upper())
        found = re.findall(pat, code)
        return len(found) > len(existing) or bool(set(found) - set(existing))
    return False


def render_prompt(tokenizer, messages: list[dict[str, str]]) -> str:
    try:
        return tokenizer.apply_chat_template(
            messages, tokenize=False, add_generation_prompt=True, enable_thinking=False
        )
    except TypeError:
        return tokenizer.apply_chat_template(messages, tokenize=False, add_generation_prompt=True)


def generate_batch(model, tokenizer, message_list: list[list[dict]], *, device: str, batch_size: int, max_new_tokens: int) -> list[str | None]:
    import torch

    indexed = sorted(
        ((i, render_prompt(tokenizer, msgs)) for i, msgs in enumerate(message_list)),
        key=lambda x: len(x[1]),
    )
    out: list[str | None] = [None] * len(message_list)
    for start in range(0, len(indexed), batch_size):
        chunk = indexed[start : start + batch_size]
        enc = tokenizer(
            [p for _, p in chunk],
            return_tensors="pt",
            padding=True,
            add_special_tokens=False,
            return_token_type_ids=False,
        ).to(device)
        in_len = enc["input_ids"].shape[1]
        with torch.inference_mode():
            gen = model.generate(
                **enc,
                do_sample=False,
                temperature=None,
                top_p=None,
                top_k=None,
                max_new_tokens=max_new_tokens,
                pad_token_id=tokenizer.pad_token_id,
                eos_token_id=tokenizer.eos_token_id,
            )
        for row_idx, (orig_i, _) in enumerate(chunk):
            raw = tokenizer.decode(gen[row_idx, in_len:], skip_special_tokens=True)
            out[orig_i] = extract_formula(raw)
    return out


def verify_case_tables(pool: FormulaExecutorPool, case: dict, pred: str | None) -> tuple[bool, str]:
    tables = [case["table"], *case.get("variants", [])]
    if not pred:
        return False, "no_formula"
    statuses = []
    all_ok = True
    for t in tables:
        g = pool.execute(t, case["target"], case["gold"]).as_dict()
        p = pool.execute(t, case["target"], pred).as_dict()
        ok = g["status"] == "ok" and p["status"] == "ok" and same_value(g["value"], p["value"])
        all_ok = all_ok and ok
        statuses.append(f"{p['value']!r}" if p["status"] == "ok" else f"{p['error_type'] or p['status']}")
    return all_ok, " / ".join(statuses)


def run_dry_run(cases: list[dict], workers: int) -> None:
    print(f"Dry-run verifying {len(cases)} demo cases (prompt anti-leakage + HyperFormula sandbox)...")
    with FormulaExecutorPool(workers=workers) as pool:
        for c in cases:
            msgs = build_messages(c, mode="repair")
            assert "silent_" not in msgs[1]["content"], "Silent category leaked into prompt!"
            bad_ok, bad_vals = verify_case_tables(pool, c, c["bad"])
            gold_ok, gold_vals = verify_case_tables(pool, c, c["gold"])
            assert gold_ok, f"Gold failed on {c['id']}: {gold_vals}"
            if c["error"] != "no_error":
                assert not bad_ok, f"Bad formula unexpectedly passed all tables on {c['id']}: {bad_vals}"
            print(f"  [OK] {c['id']:20s} | bad -> {bad_vals:26s} | gold -> {gold_vals}")
    print("All dry-run checks passed.")


def run_with_model(args, cases: list[dict]) -> None:
    import torch
    from transformers import AutoModelForCausalLM, AutoTokenizer

    torch.manual_seed(args.seed)
    t0 = perf_counter()
    tokenizer = AutoTokenizer.from_pretrained(args.model, trust_remote_code=True)
    tokenizer.padding_side = "left"
    if tokenizer.pad_token_id is None:
        tokenizer.pad_token = tokenizer.eos_token

    model = AutoModelForCausalLM.from_pretrained(
        args.model, dtype=torch.bfloat16, attn_implementation=args.attn_implementation, trust_remote_code=True
    ).to(args.device)
    model.eval()
    print(f"Loaded {args.model} ({args.attn_implementation}, bf16) in {perf_counter() - t0:.1f}s")

    msgs = [build_messages(c, mode=args.mode) for c in cases]
    base_preds = None
    if args.compare_base or args.adapter is None:
        base_preds = generate_batch(model, tokenizer, msgs, device=args.device, batch_size=args.batch_size, max_new_tokens=args.max_new_tokens)

    sft_preds = base_preds
    if args.adapter is not None:
        from peft import PeftModel

        model = PeftModel.from_pretrained(model, str(args.adapter)).to(args.device)
        model.eval()
        sft_preds = generate_batch(model, tokenizer, msgs, device=args.device, batch_size=args.batch_size, max_new_tokens=args.max_new_tokens)
        if args.check_batch_consistency and len(cases) >= 2:
            single_preds = generate_batch(model, tokenizer, msgs[:4], device=args.device, batch_size=1, max_new_tokens=args.max_new_tokens)
            mismatches = sum(a != b for a, b in zip(single_preds, sft_preds[:4]))
            print(f"Batch vs single-item consistency (first {len(single_preds)}): {len(single_preds) - mismatches}/{len(single_preds)} exact match")

    with FormulaExecutorPool(workers=args.workers) as pool:
        if args.verified_feedback and args.mode == "repair":
            retry_idx, retry_msgs, retry_execs = [], [], []
            for i, (c, pred) in enumerate(zip(cases, sft_preds)):
                res = pool.execute(c["table"], c["target"], pred or "").as_dict() if pred else {"status": "missing_prediction"}
                if pred is None or res["status"] in {"excel_error", "parse_error", "invalid_formula", "unsupported", "timeout"}:
                    retry_idx.append(i)
                    retry_msgs.append(build_retry_messages(c, pred, res))
                    retry_execs.append(res)
            if retry_msgs:
                retries = generate_batch(model, tokenizer, retry_msgs, device=args.device, batch_size=args.batch_size, max_new_tokens=args.max_new_tokens)
                for idx, cand, prev_exec in zip(retry_idx, retries, retry_execs):
                    if cand and not is_rejected_lazy_mask(prev_exec, cases[idx]["bad"], cand):
                        r2 = pool.execute(cases[idx]["table"], cases[idx]["target"], cand).as_dict()
                        if r2["status"] == "ok" and excel_formula(cand).upper() != excel_formula(sft_preds[idx] or "=").upper():
                            sft_preds[idx] = cand

        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            with args.out.open("w", encoding="utf-8") as f:
                for c, p in zip(cases, sft_preds):
                    f.write(json.dumps({"id": c["id"], "formula": p}, ensure_ascii=False) + "\n")
            print(f"Wrote {len(cases)} predictions to {args.out}")
            return

        print("\n| Case | Base Formula | Base Check | SFT Formula | SFT Check |")
        print("|---|---|---|---|---|")
        b_pass = s_pass = 0
        for i, c in enumerate(cases):
            b_ok, b_val = verify_case_tables(pool, c, base_preds[i]) if base_preds else (False, "-")
            s_ok, s_val = verify_case_tables(pool, c, sft_preds[i])
            b_pass += int(b_ok)
            s_pass += int(s_ok)
            print(f"| {c['id']} | `{base_preds[i] if base_preds else '-'}` | {'PASS' if b_ok else 'FAIL'} ({b_val}) | `{sft_preds[i]}` | {'PASS' if s_ok else 'FAIL'} ({s_val}) |")
        print(f"\nDemo pass rate: Base {b_pass}/{len(cases)} -> SFT {s_pass}/{len(cases)}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--model", default="inclusionAI/Ling-3.0-tiny")
    ap.add_argument("--adapter", type=Path, default=None)
    ap.add_argument("--cases", type=Path, default=None, help="Optional JSONL benchmark; defaults to 6 built-in demo cases.")
    ap.add_argument("--mode", choices=["repair", "regenerate"], default="repair")
    ap.add_argument("--compare-base", action="store_true")
    ap.add_argument("--verified-feedback", action="store_true", help="Enable 2nd-turn sandbox feedback retry on runtime errors.")
    ap.add_argument("--check-batch-consistency", action="store_true", help="Verify batch_size=1 matches batched greedy output.")
    ap.add_argument("--dry-run", action="store_true", help="Run zero-GPU prompt + HyperFormula sandbox self-check.")
    ap.add_argument("--attn-implementation", default="eager")
    ap.add_argument("--batch-size", type=int, default=4)
    ap.add_argument("--max-new-tokens", type=int, default=128)
    ap.add_argument("--workers", type=int, default=2)
    ap.add_argument("--device", default="cuda:0")
    ap.add_argument("--seed", type=int, default=20261124)
    ap.add_argument("--out", type=Path, default=None)
    args = ap.parse_args()

    cases = (
        [json.loads(ln) for ln in args.cases.read_text(encoding="utf-8").splitlines() if ln.strip()]
        if args.cases
        else DEMO_CASES
    )
    if args.dry_run:
        run_dry_run(cases, workers=args.workers)
    else:
        run_with_model(args, cases)


if __name__ == "__main__":
    main()
