"""Execute 100 random candidate training pairs after a deterministic function-family screen."""

import argparse
import json
import random
import subprocess
from concurrent.futures import ThreadPoolExecutor

from evaluation.compare_engines import excel_replay
from evaluation.metrics import agreement
from evaluation.run_benchmark import SEED
from scripts.inspect_dataset import EXTENDED, fingerprint
from src.dataset_loader import (
    ROOT,
    FEASIBILITY,
    nl_records,
    nl_table,
    scratch_cell,
    excel_formula,
    function_calls,
    save_json,
)
from src.formula_executor import execute_formula


def panel():
    db = json.loads((ROOT / "src/excel_functions.json").read_bytes())
    # Registry only, no formula or user data is sent to this helper.
    command = (
        "const {HyperFormula:H}=require('hyperformula'); const h=H.buildEmpty({licenseKey:'gpl-v3'});"
        " console.log(JSON.stringify(h.getRegisteredFunctionNames())); h.destroy();"
    )
    native = set(json.loads(subprocess.check_output(["node", "-e", command], cwd=ROOT)))
    allowed = set(db) & native
    heldout = set()
    for split in ("valid", "test"):
        heldout.update(fingerprint(g["Table"]) for g in nl_records(split))
    training = nl_records("train")
    screened, eligible = [], []
    for i, g in enumerate(training):
        overlap = fingerprint(g["Table"]) in heldout
        for j, q in enumerate(g["t5Formulas"]):
            calls = set(function_calls(q["Formula2"]))
            if not calls & EXTENDED and calls <= allowed:
                screened.append((i, j))
                if not overlap:
                    eligible.append((i, j))
    jobs = []
    for i, j in random.Random(SEED).sample(eligible, 100):
        g = training[i]
        q = g["t5Formulas"][j]
        ctx = nl_table(g)
        jobs.append(
            dict(
                id=f"nl:train:{i}:{j}",
                target=scratch_cell(ctx),
                table=ctx,
                formula=excel_formula(q["Formula2"]),
                group=q["Level"],
            )
        )
    return jobs, len(screened), len(eligible)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--excel", action="store_true")
    args = ap.parse_args()
    jobs, screened, eligible = panel()
    with ThreadPoolExecutor(3) as pool:
        hx = list(
            pool.map(
                lambda j: execute_formula(
                    j["table"], j["target"], j["formula"]
                ).as_dict(),
                jobs,
            )
        )
    native = excel_replay(jobs)[1] if args.excel else {}
    rows = []
    for j, h in zip(jobs, hx):
        row = {k: v for k, v in j.items() if k != "table"}
        row.update(hf=h)
        if args.excel:
            row.update(excel=native[j["id"]], agrees=agreement(h, native[j["id"]]))
        rows.append(row)
    summary = dict(
        training_pairs=52203,
        static_candidates=screened,
        after_table_dedup_against_heldout=eligible,
        sample=len(jobs),
        hf_ok=sum(r["hf"]["status"] == "ok" for r in rows),
        excel_ok=sum(r.get("excel", {}).get("status") == "ok" for r in rows)
        if args.excel
        else None,
        matched_normal=sum(
            r["hf"]["status"] == "ok" and r.get("agrees", False) for r in rows
        )
        if args.excel
        else None,
    )
    print(summary)
    save_json(
        FEASIBILITY / "nl_train_pilot.json",
        {"summary": summary, "seed": SEED, "rows": rows},
    )


if __name__ == "__main__":
    main()
