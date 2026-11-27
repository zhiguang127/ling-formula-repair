"""Score JSONL predictions against fixed cases and independently prepared input variants."""

import argparse
import hashlib
import json
from pathlib import Path
from evaluation.metrics import score
from src.dataset_loader import (
    PROCESSED,
    excel_formula,
    forep_records,
    load_table,
    read_json,
    save_json,
)
from src.formula_executor import execute_formula


def jsonl(path):
    with path.open(encoding="utf-8") as f:
        return [json.loads(s) for s in f if s.strip()]


def unique_map(rows):
    mapping = {r["id"]: r for r in rows}
    if len(mapping) != len(rows):
        raise ValueError("Duplicate sample id")
    return mapping


def measure(cases, predictions):
    cases = unique_map(cases)
    predictions = unique_map(predictions)
    if predictions.keys() - cases.keys():
        raise ValueError("Prediction id outside the evaluation manifest")
    rows = []
    for ident, c in cases.items():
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
            gold = execute_formula(ctx, c["target"], ref).as_dict()
            candidate = (
                execute_formula(ctx, c["target"], pred).as_dict()
                if isinstance(pred, str)
                else {"status": "missing_prediction", "value": None}
            )
            runs.append({"table_sha256": digest, "gold": gold, "pred": candidate})
        rows.append(
            dict(id=ident, error=c["error"], prediction=pred, reference=ref, runs=runs)
        )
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
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    if args.cases and args.all_forep:
        parser.error("--cases and --all-forep are mutually exclusive")
    cases = jsonl(args.cases) if args.cases else list(forep_records())
    if not args.cases and not args.all_forep:
        ids = set(
            read_json(PROCESSED / "verified_forep.json")[
                "eligible_without_visible_gold"
            ]
        )
        cases = [c for c in cases if c["id"] in ids]
    save_json(args.out, measure(cases, jsonl(args.predictions)))
