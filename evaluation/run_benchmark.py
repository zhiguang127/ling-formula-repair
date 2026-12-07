"""Run a fixed error-balanced pilot or the entire 618-record release."""

import argparse
import json
import platform
import statistics
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path

if __package__ in ("", None):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from evaluation.metrics import fraction
from src.dataset_loader import FEASIBILITY, forep_records, save_json, strata
from src.formula_executor import execute_formula

SEED = 20261124
OBSERVED = {"ok", "excel_error"}


def run_pair(case, timeout):
    row = {
        k: case[k] for k in ("id", "error", "target", "target_source", "bad", "gold")
    }
    for key in ("bad", "gold"):
        row[key + "_result"] = execute_formula(
            case["table"], case["target"], case[key], timeout=timeout
        ).as_dict()
    return row


def summarize(rows):
    n = len(rows)
    results = [r[k] for r in rows for k in ("bad_result", "gold_result")]
    elapsed = [v["elapsed_ms"] for v in results]
    compute = [v["engine_ms"] for v in results if v["engine_ms"] is not None]
    loaded = sum(
        r["bad_result"]["table_loaded"] and r["gold_result"]["table_loaded"]
        for r in rows
    )
    observed = sum(v["status"] in OBSERVED for v in results)
    replay = sum(
        r["bad_result"]["status"] == "excel_error"
        and r["bad_result"]["error_type"] == r["error"]
        for r in rows
    )
    gold_ok = sum(r["gold_result"]["status"] == "ok" for r in rows)
    usable = sum(
        r["bad_result"]["status"] == "excel_error"
        and r["bad_result"]["error_type"] == r["error"]
        and r["gold_result"]["status"] == "ok"
        for r in rows
    )
    return dict(
        cases=n,
        table_load=fraction(loaded, n),
        coverage=fraction(observed, 2 * n),
        faulty_error_reproduced=fraction(replay, n),
        gold_success=fraction(gold_ok, n),
        paired_usable=fraction(usable, n),
        standard_result_match=fraction(0, 0),
        statuses=dict(Counter(v["status"] for v in results)),
        unsupported_functions=dict(
            Counter(f for v in results for f in v["unsupported"])
        ),
        nonexecution_reasons=dict(
            Counter(v["detail"] for v in results if v["status"] not in OBSERVED)
        ),
        elapsed_ms_mean=statistics.mean(elapsed),
        compute_ms_mean=statistics.mean(compute) if compute else None,
    )


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--split", choices=["pilot", "full"], default="pilot")
    ap.add_argument("--seed", type=int, default=SEED)
    ap.add_argument("--workers", type=int, default=3)
    ap.add_argument("--timeout", type=float, default=8)
    args = ap.parse_args()
    records = list(forep_records())
    if args.split == "pilot":
        records = strata(records, 50, args.seed)
    with ThreadPoolExecutor(args.workers) as pool:
        rows = list(pool.map(partial(run_pair, timeout=args.timeout), records))
    summary = summarize(rows)
    summary["by_error"] = {
        label: summarize([r for r in rows if r["error"] == label])
        for label in sorted({r["error"] for r in rows})
    }
    summary.update(
        seed=args.seed,
        workers=args.workers,
        timeout_seconds=args.timeout,
        system=platform.platform(),
        python=platform.python_version(),
    )
    # Operational gate only: imperfect upstream labels remain visible in both runs.
    summary["operational_pass"] = (
        summary["table_load"]["rate"] >= 0.95
        and summary["coverage"]["rate"] >= 0.90
        and summary["gold_success"]["rate"] >= 0.85
    )
    save_json(FEASIBILITY / (args.split + "_rows.json"), rows)
    save_json(FEASIBILITY / (args.split + "_summary.json"), summary)
    print(
        json.dumps(
            {k: v for k, v in summary.items() if k != "by_error"}, ensure_ascii=True
        )
    )


if __name__ == "__main__":
    main()
