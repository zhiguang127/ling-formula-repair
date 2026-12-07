"""Three development-only counterexamples from NL2Formula validation; no model calls."""

import argparse
import copy
import json

from evaluation.score_predictions import measure
from src.dataset_loader import (
    FEASIBILITY,
    excel_formula,
    nl_records,
    nl_table,
    save_json,
    scratch_cell,
)
from scripts.inspect_dataset import fingerprint

# Frozen cases. Each mistake changes one range, one criterion, or one aggregator.
SPECS = [
    (132, 0, "silent_range", "E2:E11", "E3:E12", [{"E8": 41}, {"E8": 35, "E9": 18}]),
    (53, 4, "silent_condition", "=94.9", "=92.3", [{"D6": 75}, {"D6": 85, "D4": 120}]),
    (384, 2, "silent_aggregate", "MAX(", "MIN(", [{"E2": 23}, {"E8": 23}]),
]


def cases():
    valid = nl_records("valid")
    train_hashes = {fingerprint(t["Table"]) for t in nl_records("train")}
    panel = []
    for i, j, label, before, after, edits in SPECS:
        group = valid[i]
        if fingerprint(group["Table"]) in train_hashes:
            raise ValueError("Whole source table overlaps training")
        question = group["t5Formulas"][j]
        ctx = nl_table(group)
        gold = excel_formula(question["Formula2"])
        if gold.count(before) != 1:
            raise ValueError("Unexpected source formula")
        variants = []
        for edit in edits:
            variant = copy.deepcopy(ctx)
            for a, v in edit.items():
                cell = variant["sheets"]["Sheet1"]["cells"][a]
                if cell["t"] != "n":
                    raise ValueError("Expected numeric source cell")
                cell["v"] = v
            variants.append(variant)
        panel.append(
            dict(
                id=f"silent:valid:{i}:{j}",
                question=question["Question"],
                error=label,
                target=scratch_cell(ctx),
                target_source="scratch_outside_table",
                table=ctx,
                gold=gold,
                bad=gold.replace(before, after),
                variants=variants,
                variant_edits=edits,
                source_table=group["TableName"],
                source_table_sha256=fingerprint(group["Table"]),
            )
        )
    return panel


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--excel",
        action="store_true",
        help="Also audit the 18 outputs in desktop Excel",
    )
    args = parser.parse_args()
    panel = cases()
    for name, rows in [
        ("silent_cases", panel),
        (
            "silent_faulty_predictions",
            [dict(id=c["id"], formula=c["bad"]) for c in panel],
        ),
    ]:
        FEASIBILITY.mkdir(parents=True, exist_ok=True)
        (FEASIBILITY / f"{name}.jsonl").write_text(
            "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows),
            encoding="utf-8",
        )
    out = measure(panel, [dict(id=c["id"], formula=c["bad"]) for c in panel])
    save_json(FEASIBILITY / "silent_pilot.json", out)
    if args.excel:
        from evaluation.compare_engines import excel_replay
        from evaluation.metrics import agreement

        jobs = [
            dict(
                id=f"{c['id']}:{ix}:{role}",
                target=c["target"],
                table=t,
                formula=c[role],
            )
            for c in panel
            for ix, t in enumerate([c["table"], *c["variants"]])
            for role in ("gold", "bad")
        ]
        version, ref = excel_replay(jobs)
        checks = []
        for row in out["rows"]:
            for i, t in enumerate(row["runs"]):
                for k, role in [("gold", "gold"), ("pred", "bad")]:
                    ident = f"{row['id']}:{i}:{role}"
                    checks.append(
                        dict(
                            id=ident,
                            excel=ref[ident],
                            agrees=agreement(ref[ident], t[k]),
                        )
                    )
        save_json(FEASIBILITY / "silent_excel.json", {"engine": version, "rows": checks})
    print(json.dumps(out["metrics"]))
