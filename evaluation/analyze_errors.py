"""Compare two scored prediction runs (e.g. Base Regenerate vs Base Direct Repair) and inspect bad cases."""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path

from evaluation.metrics import same_value
from src.dataset_loader import read_json, save_json


def _is_correct(row: dict) -> bool:
    t0 = row["runs"][0]
    g, p = t0["gold"], t0["pred"]
    return g["status"] == "ok" and p["status"] == "ok" and same_value(g["value"], p["value"])


def analyze(repair_path: Path, regen_path: Path | None, out_path: Path | None):
    rep = read_json(repair_path)
    rep_rows = {r["id"]: r for r in rep["rows"]}
    reg = read_json(regen_path) if regen_path else None
    reg_rows = {r["id"]: r for r in reg["rows"]} if reg else None

    fail_statuses = Counter()
    fail_by_error = defaultdict(list)
    for ident, r in rep_rows.items():
        if not _is_correct(r):
            t0 = r["runs"][0]
            p = t0["pred"]
            tag = f"{p['status']}:{p.get('error_type')}" if p["status"] == "excel_error" else p["status"]
            fail_statuses[tag] += 1
            fail_by_error[r["error"]].append(
                {
                    "id": ident,
                    "error": r["error"],
                    "prediction": r["prediction"],
                    "reference": r["reference"],
                    "pred_status": p["status"],
                    "pred_error": p.get("error_type"),
                    "pred_value": p.get("value"),
                    "gold_value": t0["gold"].get("value"),
                    "detail": p.get("detail", ""),
                }
            )

    summary = {
        "repair_metrics": rep["metrics"],
        "repair_failure_statuses": dict(fail_statuses.most_common()),
        "sample_failures_by_error": {
            k: v[:5] for k, v in sorted(fail_by_error.items())
        },
    }

    if reg_rows is not None:
        both_ok = only_rep = only_reg = both_bad = 0
        paired_by_error = defaultdict(lambda: Counter())
        anchored_examples = []
        for ident, rr in rep_rows.items():
            gr = reg_rows[ident]
            ok_rep = _is_correct(rr)
            ok_reg = _is_correct(gr)
            err = rr["error"]
            if ok_rep and ok_reg:
                both_ok += 1
                paired_by_error[err]["both_ok"] += 1
            elif ok_rep and not ok_reg:
                only_rep += 1
                paired_by_error[err]["only_repair_ok"] += 1
            elif not ok_rep and ok_reg:
                only_reg += 1
                paired_by_error[err]["only_regen_ok"] += 1
                anchored_examples.append(
                    {
                        "id": ident,
                        "error": err,
                        "repair_pred": rr["prediction"],
                        "regen_pred": gr["prediction"],
                        "reference": rr["reference"],
                    }
                )
            else:
                both_bad += 1
                paired_by_error[err]["both_wrong"] += 1
        summary["regenerate_metrics"] = reg["metrics"]
        summary["paired_matrix"] = {
            "both_ok": both_ok,
            "only_repair_ok": only_rep,
            "only_regen_ok": only_reg,
            "both_wrong": both_bad,
        }
        summary["paired_by_error"] = {
            k: dict(v) for k, v in sorted(paired_by_error.items())
        }
        summary["sample_anchored_failures"] = anchored_examples[:10]

    if out_path:
        save_json(out_path, summary)
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--repair", required=True, type=Path)
    ap.add_argument("--regenerate", type=Path, default=None)
    ap.add_argument("--out", type=Path, default=None)
    args = ap.parse_args()
    analyze(args.repair, args.regenerate, args.out)
