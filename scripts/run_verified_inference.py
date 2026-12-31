"""Generate formula repairs with sandbox feedback and execution-based candidate selection."""

import argparse
import json
import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from evaluation.metrics import same_value
from scripts.run_inference import completion_len, load_cases, render_prompt, sort_by_prompt_length
from src.dataset_loader import excel_formula, save_json
from src.formula_executor import FormulaExecutorPool
from src.prompts import build_messages, build_retry_messages, extract_formula


def needs_retry(formula: str | None, exec_res: dict) -> bool:
    return formula is None or exec_res["status"] in {
        "excel_error", "parse_error", "invalid_formula", "unsupported", "timeout",
    }


def _norm_formula(formula: str | None) -> str | None:
    if not isinstance(formula, str) or not formula.strip():
        return None
    return "".join(excel_formula(formula).upper().split())


def is_rejected_lazy_mask(attempt1_exec: dict, bad_formula: str, candidate: str) -> bool:
    error = attempt1_exec.get("error_type")
    # Ignore text literals and quoted sheet names when looking for function calls.
    quoted = r"""(?:"(?:[^"]|"")*"|'(?:[^']|'')*')"""
    code = re.sub(quoted, "''", candidate).upper()
    if error == "#DIV/0!":
        return bool(re.search(r"/\s*\(?\s*(IFERROR|IFNA|IF)\s*\(", code))
    if error in {"#NAME?", "#REF!"} or attempt1_exec.get("status") == "parse_error":
        wrapper = r"\b(IFERROR|IFNA)\s*\("
        existing = re.findall(wrapper, re.sub(quoted, "''", bad_formula).upper())
        found = re.findall(wrapper, code)
        return len(found) > len(existing) or bool(set(found).difference(existing))
    return False


def select_best_candidate(
    bad_formula: str, attempt1_formula: str | None, attempt1_exec: dict,
    candidates: list[tuple[str | None, dict]],
) -> tuple[str | None, dict, int]:
    original = _norm_formula(attempt1_formula)
    passing = [
        (formula, result, i) for i, (formula, result) in enumerate(candidates)
        if isinstance(formula, str) and result["status"] == "ok"
        and _norm_formula(formula) != original
        and not is_rejected_lazy_mask(attempt1_exec, bad_formula, formula)
    ]
    if not passing:
        return attempt1_formula, attempt1_exec, -1
    tier = [item for item in passing if item[1]["value"] not in ("", None)] or passing

    def votes(item):
        return sum(same_value(item[1]["value"], res["value"]) for _, res, _ in tier)

    return max(tier, key=votes)


def read_rows(path):
    with path.open(encoding="utf-8") as source:
        return [json.loads(line) for line in source if line.strip()]


def write_rows(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as output:
        for row in rows:
            output.write(json.dumps(row, ensure_ascii=False) + "\n")


def gpu_generator(args):
    import torch
    from tqdm import tqdm
    from transformers import AutoModelForCausalLM, AutoTokenizer

    torch.manual_seed(args.seed)
    if torch.cuda.is_available():
        torch.cuda.manual_seed_all(args.seed)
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
    if args.adapter:
        from peft import PeftModel

        model = PeftModel.from_pretrained(model, str(args.adapter)).to(args.device)
    model.eval()

    @torch.inference_mode()
    def generate(cases, *, retry):
        strategy = args.retry_strategy if retry else "feedback"
        thinking = strategy == "feedback_think"
        count = 1
        if strategy == "sample":
            count = args.num_candidates if args.num_candidates >= 2 else 4
        prompts = []
        for case in cases:
            if retry:
                messages = build_retry_messages(case, case["attempt1_formula"], case["attempt1_exec"])
            else:
                messages = build_messages(case, mode="repair")
            prompts.append((case, render_prompt(tokenizer, messages, thinking)))
        prompts = sort_by_prompt_length(prompts)
        outputs = []
        for start in tqdm(range(0, len(prompts), args.batch_size), desc="retry" if retry else "pass1"):
            batch = prompts[start:start + args.batch_size]
            encoded = tokenizer(
                [prompt for _, prompt in batch], return_tensors="pt", padding=True,
                add_special_tokens=False, return_token_type_ids=False,
            ).to(args.device)
            rows = [dict(id=case["id"], retry_strategy=strategy, candidates=[], raw_outputs=[],
                         completion_tokens=[]) for case, _ in batch]
            for i in range(count):
                generated = model.generate(
                    **encoded, do_sample=i > 0, temperature=args.retry_temperature if i else None,
                    top_p=args.top_p if i else None, top_k=args.top_k if i else None,
                    max_new_tokens=args.max_new_tokens or (1024 if thinking else 128),
                    eos_token_id=tokenizer.eos_token_id, pad_token_id=tokenizer.pad_token_id,
                )
                for row, tokens in zip(rows, generated[:, encoded["input_ids"].shape[1]:].tolist()):
                    raw = tokenizer.decode(tokens, skip_special_tokens=True)
                    row["raw_outputs"].append(raw)
                    row["candidates"].append(extract_formula(raw, thinking_in_prompt=thinking))
                    row["completion_tokens"].append(completion_len(tokens, tokenizer.eos_token_id, tokenizer.pad_token_id))
            outputs.extend(rows)
        return outputs

    return generate


def evaluate_pass1(cases, predictions, pool, threads):
    by_id = {row["id"]: row["formula"] for row in predictions}

    def evaluate(case):
        formula = by_id.get(case["id"])
        result = pool.execute(case["table"], case["target"], formula).as_dict()
        return dict(case, attempt1_formula=formula, attempt1_exec=result)

    return list(threads.map(evaluate, cases))


def finalize(cases, retries, pool, threads, out):
    by_id = {row["id"]: row["candidates"] for row in retries}

    def select(case):
        case_id, first, result = case["id"], case["attempt1_formula"], case["attempt1_exec"]
        retried = case_id in by_id and needs_retry(first, result)
        evaluated = [(cand, pool.execute(case["table"], case["target"], cand).as_dict())
                     for cand in (by_id[case_id] if retried else [])]
        formula, execution, index = select_best_candidate(case["bad"], first, result, evaluated)
        rejected = sum(is_rejected_lazy_mask(result, case["bad"], cand)
                       for cand, res in evaluated if isinstance(cand, str) and res["status"] == "ok")
        return dict(id=case_id, formula=formula, execution=execution, attempt1_formula=first,
                    attempt1_exec=result, retried=retried, candidates=evaluated,
                    winning_index=index, rejected_lazy_mask_count=rejected)

    details = list(threads.map(select, cases))
    write_rows(out, ({"id": row["id"], "formula": row["formula"]} for row in details))
    write_rows(out.with_suffix(".details.jsonl"), details)
    meta = dict(
        cases_total=len(details),
        pass1_ok=sum(row["attempt1_exec"]["status"] == "ok" for row in details),
        retried_count=sum(row["retried"] for row in details),
        repaired_to_ok_count=sum(row["winning_index"] >= 0 for row in details),
        kept_attempt1_count=sum(row["retried"] and row["winning_index"] == -1 for row in details),
        rejected_lazy_mask_count=sum(row["rejected_lazy_mask_count"] for row in details),
    )
    save_json(out.with_suffix(".meta.json"), meta)
    print(json.dumps(meta))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    prepare = commands.add_parser("prepare-retries")
    run = commands.add_parser("run-retries")
    finish = commands.add_parser("finalize")
    online = commands.add_parser("online")
    for cmd in (prepare, run, finish, online):
        cmd.add_argument("--out", type=Path, required=True)
    for cmd in (prepare, finish, online):
        cmd.add_argument("--cases", type=Path)
        cmd.add_argument("--all-forep", action="store_true")
        cmd.add_argument("--limit", type=int)
        cmd.add_argument("--pass1-preds", type=Path, required=cmd is not online)
        cmd.add_argument("--workers", type=int, default=4)
    run.add_argument("--retry-cases", type=Path, required=True)
    finish.add_argument("--retry-candidates", type=Path, required=True)
    for cmd in (run, online):
        cmd.add_argument("--model", default="inclusionAI/Ling-3.0-tiny")
        cmd.add_argument("--adapter", type=Path)
        cmd.add_argument("--retry-strategy", choices=("feedback", "feedback_think", "sample"), default="feedback")
        cmd.add_argument("--num-candidates", type=int, default=1)
        cmd.add_argument("--retry-temperature", type=float, default=0.6)
        cmd.add_argument("--top-p", type=float, default=0.95)
        cmd.add_argument("--top-k", type=int, default=20)
        cmd.add_argument("--max-new-tokens", type=int)
        cmd.add_argument("--batch-size", type=int, default=8)
        cmd.add_argument("--device", default="cuda:0")
        cmd.add_argument("--attn-implementation", default="eager")
        cmd.add_argument("--seed", type=int, default=20261124)
    args = parser.parse_args(argv)
    if args.command == "run-retries":
        cases = read_rows(args.retry_cases)
        write_rows(args.out, gpu_generator(args)(cases, retry=True) if cases else [])
        return

    cases = load_cases(args.cases, args.all_forep, args.limit)
    generate = None
    if args.pass1_preds:
        predictions = read_rows(args.pass1_preds)
    elif cases:
        generate = gpu_generator(args)
        predictions = [dict(id=row["id"], formula=row["candidates"][0]) for row in generate(cases, retry=False)]
    else:
        predictions = []
    with FormulaExecutorPool(args.workers) as pool, ThreadPoolExecutor(args.workers) as threads:
        evaluated = evaluate_pass1(cases, predictions, pool, threads)
        failing = [case for case in evaluated if needs_retry(case["attempt1_formula"], case["attempt1_exec"])]
        if args.command == "prepare-retries":
            write_rows(args.out, failing)
            print(json.dumps(dict(total=len(cases), retry_count=len(failing))))
            return
        if args.command == "finalize":
            retries = read_rows(args.retry_candidates)
        elif failing:
            generate = generate or gpu_generator(args)
            retries = generate(failing, retry=True)
        else:
            retries = []
        finalize(evaluated, retries, pool, threads, args.out)


if __name__ == "__main__":
    main()
