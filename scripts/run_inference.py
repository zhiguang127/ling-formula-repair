"""Run batched, resumable Ling-3.0-tiny inference (Base or PEFT LoRA) on FoRepBench or custom JSONL cases."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from time import perf_counter

import torch
from tqdm import tqdm
from transformers import AutoModelForCausalLM, AutoTokenizer

from src.dataset_loader import PROCESSED, forep_records, read_json, save_json
from src.prompts import build_messages, extract_formula


def load_cases(cases_path: Path | None, all_forep: bool, limit: int | None) -> list[dict]:
    if cases_path is not None:
        with cases_path.open(encoding="utf-8") as f:
            cases = [json.loads(line) for line in f if line.strip()]
    else:
        cases = list(forep_records())
        if not all_forep:
            ids = set(
                read_json(PROCESSED / "verified_forep.json")[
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
    ap.add_argument("--mode", choices=["repair", "regenerate"], required=True)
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
    ap.add_argument("--device", default="cuda:0")
    ap.add_argument("--resume", action="store_true")
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()

    if args.max_new_tokens is None:
        args.max_new_tokens = 1536 if args.enable_thinking else 128

    torch.manual_seed(args.seed)
    if torch.cuda.is_available():
        torch.cuda.manual_seed_all(args.seed)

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

    t_load = perf_counter()
    tokenizer = AutoTokenizer.from_pretrained(args.model, trust_remote_code=True)
    tokenizer.padding_side = "left"
    if tokenizer.pad_token_id is None:
        tokenizer.pad_token = tokenizer.eos_token

    model = AutoModelForCausalLM.from_pretrained(
        args.model,
        dtype=torch.bfloat16,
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

    t_start = perf_counter()
    extracted_ok = 0
    total_prompt_tokens = 0
    total_completion_tokens = 0

    with (
        args.out.open("a", encoding="utf-8") as pred_f,
        details_path.open("a", encoding="utf-8") as det_f,
    ):
        for i in tqdm(range(0, len(pending), args.batch_size), desc=f"{args.mode}"):
            batch = pending[i : i + args.batch_size]
            prompts = [
                render_prompt(tokenizer, build_messages(c, mode=args.mode), args.enable_thinking)
                for c in batch
            ]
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
            for j, c in enumerate(batch):
                new_ids = out_ids[j, input_len:]
                # Count tokens up to first eos/pad.
                comp_len = int((new_ids != tokenizer.pad_token_id).sum().item())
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
    meta = dict(
        model=args.model,
        adapter=str(args.adapter) if args.adapter else None,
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
