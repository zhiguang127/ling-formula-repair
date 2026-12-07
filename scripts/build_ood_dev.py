"""Build an out-of-distribution (OOD) dev set for checkpoint selection from FoRepBench `seed_data.json`.

Why: v1 selected checkpoints by `eval_loss` on a valid split produced by the same generator as train,
which could not reveal the #DIV/0! / #N/A convention drift that hurt FoRepBench (see
reports/eval/sft_eval_summary.md). The 59 seed rows are manually annotated forum cases released next to
FoRepBench; they are a different distribution from both our synthetic train data and the 568 frozen test
rows. We never train on them; they are only used to pick a checkpoint by execution accuracy.

Safety: rows whose table or (bad, question) pair also appears in FoRepBenchmarks.json are dropped so the
dev set cannot leak test items into model selection.
"""

from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import json

from evaluation.metrics import same_value
from src.dataset_loader import BENCHMARKS, RAW, excel_formula, load_table, read_json, save_json, scratch_cell
from src.formula_executor import FormulaExecutorPool


def _table_digest(table: dict) -> str:
    return hashlib.sha256(json.dumps(load_table(table), sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _norm(s: str | None) -> str:
    return "".join(str(s or "").upper().split())


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out", default=str(BENCHMARKS / "ood_dev_seed.jsonl"))
    ap.add_argument("--workers", type=int, default=4)
    args = ap.parse_args()

    seed = read_json(RAW / "forep/seed_data.json")
    bench = read_json(RAW / "forep/FoRepBenchmarks.json")
    bench_tables = {_table_digest(r["data"]) for r in bench}
    bench_pairs = {(_norm(r["faulty_formula"]), _norm(r["utterance"])) for r in bench}

    stats = Counter()
    seen: set[tuple[str, str, str]] = set()
    out: list[dict] = []
    with FormulaExecutorPool(workers=args.workers) as pool:
        for idx, r in enumerate(seed):
            stats["raw"] += 1
            errs = r.get("runtime_errors") or []
            if not errs or not r.get("utterance") or not r["data"].get("sheets"):
                stats["drop_missing_fields"] += 1
                continue
            try:
                bad = excel_formula(r["faulty_formula"])
                gold = excel_formula(r["correct_formula"])
            except Exception:
                stats["drop_bad_formula_text"] += 1
                continue
            key = (_norm(bad), _norm(gold), _norm(r["utterance"]))
            if key in seen:
                stats["drop_duplicate"] += 1
                continue
            seen.add(key)
            if _table_digest(r["data"]) in bench_tables or (_norm(bad), _norm(r["utterance"])) in bench_pairs:
                stats["drop_overlaps_forep_test"] += 1
                continue
            target = scratch_cell(r["data"])
            gr = pool.execute(r["data"], target, gold).as_dict()
            if gr["status"] != "ok":
                stats["drop_gold_not_executable"] += 1
                continue
            br = pool.execute(r["data"], target, bad).as_dict()
            reproduces = br["status"] == "excel_error" and br.get("error_type") == errs[0]
            if not reproduces:
                # Engine may not reproduce the forum error exactly; keep the row for scoring only if copying
                # `bad` unchanged would still be judged wrong (otherwise it rewards doing nothing).
                if br["status"] == "ok" and same_value(br["value"], gr["value"]):
                    stats["drop_bad_already_matches_gold"] += 1
                    continue
                stats["kept_error_not_reproduced"] += 1
            out.append(
                dict(
                    id=f"ood_seed:{idx}",
                    table=r["data"],
                    question=r["utterance"],
                    bad=bad,
                    gold=gold,
                    error=errs[0],
                    target=target,
                    target_source="scratch_outside_table",
                )
            )
    stats["kept"] = len(out)
    with open(args.out, "w", encoding="utf-8") as f:
        for c in out:
            f.write(json.dumps(c, ensure_ascii=False) + "\n")
    summary = dict(stats=dict(stats), by_error=dict(Counter(c["error"] for c in out)), out=args.out)
    save_json(BENCHMARKS / "ood_dev_seed_manifest.json", summary)
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
