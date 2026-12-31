"""Run batched, resumable Ling-3.0-tiny inference (Base or PEFT LoRA) on FoRepBench or custom JSONL cases."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from time import perf_counter

from src.dataset_loader import BENCHMARKS, forep_records, read_json, save_json
from src.prompts import build_messages, extract_formula


def load_cases(cases_path: Path | None, all_forep: bool, limit: int | None) -> list[dict]:
    if cases_path is not None:
        with cases_path.open(encoding="utf-8") as f:
            cases = [json.loads(line) for line in f if line.strip()]
    else:
        cases = list(forep_records())
        if not all_forep:
            ids = set(
                read_json(BENCHMARKS / "verified_forep.json")[
                    "eligible_without_visible_gold"
                ]
            )
            cases = [c for c in cases if c["id"] in ids]
    if limit is not None:
        cases = cases[:limit]
    return cases


def read_completed_ids(path: Path) -> set[str]:
    if not path.exists():
        return set()
    done = set()
    with path.open(encoding="utf-8") as f:
        for line in f:
            if line.strip():
                done.add(json.loads(line)["id"])
    return done


def completion_len(token_ids: list[int], eos_token_id, pad_token_id) -> int:
    """Count generated tokens up to and including the first EOS token (independent of pad==eos)."""
    if isinstance(eos_token_id, (list, tuple, set)):
        eos_ids = set(eos_token_id)
    elif eos_token_id is not None:
        eos_ids = {eos_token_id}
    else:
        eos_ids = set()
    for idx, tok in enumerate(token_ids):
        if tok in eos_ids:
            return idx + 1
        if pad_token_id is not None and tok == pad_token_id:
            return idx
    return len(token_ids)


def sort_by_prompt_length(items: list[tuple[dict, str]]) -> list[tuple[dict, str]]:
    """Stable-sort (case, rendered_prompt) pairs by prompt length to minimize left-padding waste."""
    return sorted(items, key=lambda pair: len(pair[1]))


def aggregate_run_totals(pred_path: Path, details_path: Path) -> tuple[int, int, int]:
    """Compute (extracted_ok, total_prompt_tokens, total_completion_tokens) over full output files."""
    extracted_ok = 0
    if pred_path.exists():
        with pred_path.open(encoding="utf-8") as f:
            for line in f:
                if line.strip():
                    extracted_ok += json.loads(line).get("formula") is not None
    total_prompt = 0
    total_comp = 0
    if details_path.exists():
        with details_path.open(encoding="utf-8") as f:
            for line in f:
                if line.strip():
                    row = json.loads(line)
                    total_prompt += int(row.get("prompt_tokens") or 0)
                    total_comp += int(row.get("completion_tokens") or 0)
    return extracted_ok, total_prompt, total_comp


def render_prompt(tokenizer, messages: list[dict], enable_thinking: bool) -> str:
    try:
        return tokenizer.apply_chat_template(
            messages,
            tokenize=False,
            add_generation_prompt=True,
            enable_thinking=enable_thinking,
        )
    except TypeError:
        return tokenizer.apply_chat_template(
            messages,
            tokenize=False,
            add_generation_prompt=True,
        )


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--model", default="inclusionAI/Ling-3.0-tiny")
    ap.add_argument("--adapter", type=Path, default=None, help="Optional PEFT LoRA adapter directory.")
    ap.add_argument("--mode", choices=["repair", "repair_explain", "regenerate"], required=True)
    ap.add_argument("--cases", type=Path, default=None, help="Optional custom JSONL cases.")
    ap.add_argument("--all-forep", action="store_true")
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--batch-size", type=int, default=8)
    ap.add_argument("--max-new-tokens", type=int, default=None)
    ap.add_argument("--temperature", type=float, default=0.0)
    ap.add_argument("--top-p", type=float, default=0.95)
    ap.add_argument("--top-k", type=int, default=20)
    ap.add_argument("--seed", type=int, default=20261124)
    ap.add_argument("--enable-thinking", action="store_true")
    ap.add_argument(
        "--attn-implementation",
        default="eager",
        help="Attention backend passed to from_pretrained (default 'eager' for Ling-3.0-tiny stability).",
    )
    ap.add_argument("--device", default="cuda:0")
    ap.add_argument("--resume", action="store_true")
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()

    if args.max_new_tokens is None:
        if args.enable_thinking:
            args.max_new_tokens = 1536
        elif args.mode == "repair_explain":
            args.max_new_tokens = 256
        else:
            args.max_new_tokens = 128

    cases = load_cases(args.cases, args.all_forep, args.limit)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    details_path = args.out.with_suffix(".details.jsonl")
    meta_path = args.out.with_suffix(".meta.json")

    done_ids = read_completed_ids(args.out) if args.resume else set()
    pending = [c for c in cases if c["id"] not in done_ids]
    if not args.resume:
        for p in (args.out, details_path):
            if p.exists():
                p.unlink()

    if args.resume and not pending:
        if meta_path.exists():
            print(meta_path.read_text(encoding="utf-8").strip())
            return
        extracted_ok, total_prompt_tokens, total_completion_tokens = aggregate_run_totals(
            args.out, details_path
        )
        meta = dict(
            model=args.model,
            adapter=str(args.adapter) if args.adapter else None,
            attn_implementation=args.attn_implementation,
            mode=args.mode,
            enable_thinking=args.enable_thinking,
            temperature=args.temperature,
            top_p=args.top_p if args.temperature > 0 else None,
            top_k=args.top_k if args.temperature > 0 else None,
            seed=args.seed,
            max_new_tokens=args.max_new_tokens,
            batch_size=args.batch_size,
            cases_total=len(cases),
            cases_run=0,
            extracted_formula_count=extracted_ok,
            load_seconds=0.0,
            inference_seconds=0.0,
            total_prompt_tokens=total_prompt_tokens,
            total_completion_tokens=total_completion_tokens,
        )
        save_json(meta_path, meta)
        print(json.dumps(meta, ensure_ascii=False, indent=2))
        return

    import torch
    from tqdm import tqdm
    from transformers import AutoModelForCausalLM, AutoTokenizer

    torch.manual_seed(args.seed)
    if torch.cuda.is_available():
        torch.cuda.manual_seed_all(args.seed)

    t_load = perf_counter()
    tokenizer = AutoTokenizer.from_pretrained(args.model, trust_remote_code=True)
    tokenizer.padding_side = "left"
    if tokenizer.pad_token_id is None:
        tokenizer.pad_token = tokenizer.eos_token

    model = AutoModelForCausalLM.from_pretrained(
        args.model,
        dtype=torch.bfloat16,
        attn_implementation=args.attn_implementation,
        trust_remote_code=True,
    ).to(args.device)
    if args.adapter is not None:
        from peft import PeftModel

        model = PeftModel.from_pretrained(model, str(args.adapter)).to(args.device)
    model.eval()
    load_seconds = round(perf_counter() - t_load, 2)

    gen_kwargs = dict(
        max_new_tokens=args.max_new_tokens,
        pad_token_id=tokenizer.pad_token_id,
        eos_token_id=tokenizer.eos_token_id,
    )
    if args.temperature > 0:
        gen_kwargs.update(
            do_sample=True,
            temperature=args.temperature,
            top_p=args.top_p,
            top_k=args.top_k,
        )
    else:
        gen_kwargs.update(do_sample=False, temperature=None, top_p=None, top_k=None)

    prompted_pending = sort_by_prompt_length(
        [
            (c, render_prompt(tokenizer, build_messages(c, mode=args.mode), args.enable_thinking))
            for c in pending
        ]
    )

    t_start = perf_counter()
    extracted_ok = 0
    total_prompt_tokens = 0
    total_completion_tokens = 0

    with (
        args.out.open("a", encoding="utf-8") as pred_f,
        details_path.open("a", encoding="utf-8") as det_f,
    ):
        for i in tqdm(range(0, len(prompted_pending), args.batch_size), desc=f"{args.mode}"):
            batch = prompted_pending[i : i + args.batch_size]
            prompts = [p for _, p in batch]
            enc = tokenizer(
                prompts,
                return_tensors="pt",
                padding=True,
                add_special_tokens=False,
                return_token_type_ids=False,
            ).to(args.device)
            input_len = enc["input_ids"].shape[1]
            t_batch = perf_counter()
            with torch.inference_mode():
                out_ids = model.generate(**enc, **gen_kwargs)
            batch_s = perf_counter() - t_batch
            for j, (c, _) in enumerate(batch):
                new_ids = out_ids[j, input_len:]
                comp_len = completion_len(
                    new_ids.tolist(), tokenizer.eos_token_id, tokenizer.pad_token_id
                )
                prompt_len = int(enc["attention_mask"][j].sum().item())
                raw = tokenizer.decode(new_ids, skip_special_tokens=True)
                formula = extract_formula(raw, thinking_in_prompt=args.enable_thinking)
                extracted_ok += formula is not None
                total_prompt_tokens += prompt_len
                total_completion_tokens += comp_len
                pred_f.write(
                    json.dumps({"id": c["id"], "formula": formula}, ensure_ascii=False) + "\n"
                )
                det_f.write(
                    json.dumps(
                        {
                            "id": c["id"],
                            "mode": args.mode,
                            "error": c.get("error"),
                            "bad": c.get("bad"),
                            "formula": formula,
                            "raw_output": raw,
                            "prompt_tokens": prompt_len,
                            "completion_tokens": comp_len,
                            "batch_seconds_per_item": round(batch_s / len(batch), 3),
                        },
                        ensure_ascii=False,
                    )
                    + "\n"
                )
            pred_f.flush()
            det_f.flush()

    elapsed_s = round(perf_counter() - t_start, 2)
    if args.resume and done_ids:
        extracted_ok, total_prompt_tokens, total_completion_tokens = aggregate_run_totals(
            args.out, details_path
        )
    meta = dict(
        model=args.model,
        adapter=str(args.adapter) if args.adapter else None,
        attn_implementation=args.attn_implementation,
        mode=args.mode,
        enable_thinking=args.enable_thinking,
        temperature=args.temperature,
        top_p=args.top_p if args.temperature > 0 else None,
        top_k=args.top_k if args.temperature > 0 else None,
        seed=args.seed,
        max_new_tokens=args.max_new_tokens,
        batch_size=args.batch_size,
        cases_total=len(cases),
        cases_run=len(pending),
        extracted_formula_count=extracted_ok,
        load_seconds=load_seconds,
        inference_seconds=elapsed_s,
        total_prompt_tokens=total_prompt_tokens,
        total_completion_tokens=total_completion_tokens,
    )
    save_json(meta_path, meta)
    print(json.dumps(meta, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
