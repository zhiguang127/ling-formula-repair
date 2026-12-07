"""Score JSONL predictions against fixed cases and independently prepared input variants."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import threading

from evaluation.metrics import score
from src.dataset_loader import (
    BENCHMARKS,
    excel_formula,
    forep_records,
    load_table,
    read_json,
    save_json,
)
from src.formula_executor import FormulaExecutorPool, execute_formula


def jsonl(path):
    with path.open(encoding="utf-8") as f:
        return [json.loads(s) for s in f if s.strip()]


def unique_map(rows):
    mapping = {r["id"]: r for r in rows}
    if len(mapping) != len(rows):
        raise ValueError("Duplicate sample id")
    return mapping


def measure(cases, predictions, *, workers: int = 4, gold_cache: dict | None = None):
    cases = unique_map(cases)
    predictions = unique_map(predictions)
    if predictions.keys() - cases.keys():
        raise ValueError("Prediction id outside the evaluation manifest")
    cache = {} if gold_cache is None else gold_cache
    cache_lock = threading.Lock()

    def _eval_case(item, runner):
        ident, c = item
        ref = excel_formula(c["gold"])
        pred = predictions.get(ident, {}).get("formula")
        contexts = [c["table"], *c.get("variants", [])]
        seen, runs = set(), []
        for ctx in contexts:
            digest = hashlib.sha256(
                json.dumps(load_table(ctx), sort_keys=True, ensure_ascii=False).encode()
            ).hexdigest()
            if digest in seen:
                raise ValueError(f"Repeated workbook for {ident}")
            seen.add(digest)
            cache_key = (digest, c["target"], ref)
            with cache_lock:
                gold = cache.get(cache_key)
            if gold is None:
                gold = runner(ctx, c["target"], ref).as_dict()
                with cache_lock:
                    cache[cache_key] = gold
            candidate = (
                runner(ctx, c["target"], pred).as_dict()
                if isinstance(pred, str)
                else {"status": "missing_prediction", "value": None}
            )
            runs.append({"table_sha256": digest, "gold": gold, "pred": candidate})
        return dict(id=ident, error=c["error"], prediction=pred, reference=ref, runs=runs)

    items = list(cases.items())
    if workers <= 0:
        rows = [_eval_case(item, execute_formula) for item in items]
    else:
        with FormulaExecutorPool(workers=workers) as pool:
            if workers == 1:
                rows = [_eval_case(item, pool.execute) for item in items]
            else:
                with ThreadPoolExecutor(max_workers=workers) as ex:
                    rows = list(ex.map(lambda it: _eval_case(it, pool.execute), items))
    return {"metrics": score(rows), "rows": rows}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--predictions", required=True, type=Path)
    parser.add_argument(
        "--cases",
        type=Path,
        help="Custom case JSONL. By default select fixed Excel/HF-verified FoRep IDs.",
    )
    parser.add_argument(
        "--all-forep",
        action="store_true",
        help="Score all 618 rows, including rejected references.",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=4,
        help="Parallel sandboxed Node daemon workers (0 = single-shot subprocess mode).",
    )
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    if args.cases and args.all_forep:
        parser.error("--cases and --all-forep are mutually exclusive")
    cases = jsonl(args.cases) if args.cases else list(forep_records())
    if not args.cases and not args.all_forep:
        ids = set(
            read_json(BENCHMARKS / "verified_forep.json")[
                "eligible_without_visible_gold"
            ]
        )
        cases = [c for c in cases if c["id"] in ids]
    result = measure(cases, jsonl(args.predictions), workers=args.workers)
    save_json(args.out, result)
    print(json.dumps(result["metrics"], ensure_ascii=False, indent=2))
