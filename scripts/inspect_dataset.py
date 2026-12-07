"""Rebuild the field/function census and ten complete examples from pinned JSON."""

import hashlib
import json
import sys
from collections import Counter
from itertools import combinations
from pathlib import Path

if __package__ in ("", None):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.dataset_loader import (
    ROOT,
    RAW,
    FEASIBILITY,
    function_calls,
    nl_records,
    read_json,
    save_json,
)

EXTENDED = {
    "SUMMARIZE",
    "SUMX",
    "DCOUNTX",
    "COUNTX",
    "AVERAGEX",
    "MINX",
    "MAXX",
    "MEDIANX",
}


def frequencies(texts):
    doc, calls = Counter(), Counter()
    for text in texts:
        tokens = function_calls(text)
        calls.update(tokens)
        doc.update(set(tokens))
    return {
        "formula_count": dict(sorted(doc.items())),
        "call_count": dict(sorted(calls.items())),
    }


def census(rows):
    keys = sorted({k for r in rows for k in r})
    return {
        k: dict(
            present=sum(k in r for r in rows),
            nonempty=sum(r.get(k) not in (None, "", [], {}) for r in rows),
        )
        for k in keys
    }


def fingerprint(table):
    return hashlib.sha256(
        json.dumps(
            table, sort_keys=True, ensure_ascii=False, separators=(",", ":")
        ).encode()
    ).hexdigest()


def inspect():
    generated = read_json(RAW / "forep/FoRepBenchmarks.json")
    seed = read_json(RAW / "forep/seed_data.json")
    fstats = {}
    for name, rows in [("release", generated), ("seed", seed)]:
        cells = [
            v
            for r in rows
            for s in r["data"]["sheets"].values()
            for v in s["cells"].values()
        ]
        fstats[name] = dict(
            n=len(rows),
            fields=census(rows),
            data_fields=census([r["data"] for r in rows]),
            errors=dict(Counter(x for r in rows for x in r["runtime_errors"])),
            cell_types=dict(Counter(v["t"] for v in cells)),
            num_nan=sum(
                c["t"] == "n" and str(c.get("v")).lower() == "nan" for c in cells
            ),
            sheet_counts=dict(Counter(len(r["data"]["sheets"]) for r in rows)),
            faulty_functions=frequencies(r["faulty_formula"] for r in rows),
            correct_functions=frequencies(r["correct_formula"] for r in rows),
            formula_without_equals={
                k: sum(not r[k].startswith("=") for r in rows)
                for k in ("faulty_formula", "correct_formula")
            },
        )
    fstats["release"]["unique_tables"] = len(
        {fingerprint(r["data"]) for r in generated}
    )
    fstats["release"]["is_valid"] = dict(Counter(r["is_valid"] for r in generated))
    nstats, identifiers, hashes, samples = {}, {}, {}, {}
    strata = {
        ("train", "easy"),
        ("train", "hard"),
        ("valid", "medium"),
        ("test", "easy"),
        ("test", "Calculation"),
    }
    for split in ("train", "valid", "test"):
        groups = nl_records(split)
        questions = [q for g in groups for q in g["t5Formulas"]]
        funcs = frequencies(q["Formula2"] for q in questions)
        incompatible = sum(
            bool(set(function_calls(q["Formula2"])) & EXTENDED) for q in questions
        )
        identifiers[split] = {g["TableName"] for g in groups}
        hashes[split] = {fingerprint(g["Table"]) for g in groups}
        nstats[split] = dict(
            tables=len(groups),
            unique_names=len(identifiers[split]),
            pairs=len(questions),
            group_fields=census(groups),
            question_fields=census(questions),
            functions=funcs,
            level=dict(Counter(q["Level"] for q in questions)),
            custom_family=incompatible,
            without_equals=sum(not q["Formula2"].startswith("=") for q in questions),
            cell_types=dict(
                Counter(
                    type(x).__name__ for g in groups for row in g["Table"] for x in row
                )
            ),
        )
        for i, g in enumerate(groups):
            if len(g["t5Formulas"]) != 1:
                continue
            key = split, g["t5Formulas"][0]["Level"]
            if key in strata:
                size = len(json.dumps(g, ensure_ascii=False))
                if key not in samples or size < samples[key][0]:
                    samples[key] = (size, split, i, g)
    overlap = {
        a + "-" + b: {
            "TableName": len(identifiers[a] & identifiers[b]),
            "Table_sha256": len(hashes[a] & hashes[b]),
        }
        for a, b in combinations(identifiers, 2)
    }
    stats = {
        "forep": fstats,
        "nl2formula": nstats,
        "split_overlap": overlap,
        "nl_unique_names": len(set.union(*identifiers.values())),
    }
    save_json(FEASIBILITY / "dataset_stats.json", stats)
    examples = {
        f"forep:{i}": r
        for label in sorted(fstats["release"]["errors"])
        for i, r in [
            next(
                (i, r)
                for i, r in enumerate(generated)
                if r["runtime_errors"] == [label]
            )
        ]
    }
    for _, split, i, g in samples.values():
        examples[f"nl:{split}:{i}"] = g
    save_json(FEASIBILITY / "complete_examples.json", examples)
    extra = [
        "# 十条完整真实样本",
        "",
        "编号为固定提交中文件的零基下标。FoRepBench 每种错误取首条，NL2Formula 在五个 split/难度组合中选取 JSON 长度最短的完整单问句表记录。下文保留所有字段、公式及表格内容。",
    ]
    for key, row in examples.items():
        extra += [
            "",
            f"## {key}",
            "",
            "~~~json",
            json.dumps(row, ensure_ascii=False, indent=2),
            "~~~",
        ]
    out_md = ROOT / "reports/feasibility/complete_examples.md"
    out_md.parent.mkdir(parents=True, exist_ok=True)
    out_md.write_text(
        "\n".join(extra) + "\n", encoding="utf-8"
    )
    return stats


if __name__ == "__main__":
    inspect()
