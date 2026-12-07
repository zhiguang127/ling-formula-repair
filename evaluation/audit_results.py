"""Join native Excel and primary engine results without treating disagreements as model errors."""

from collections import Counter
from src.dataset_loader import (
    BENCHMARKS,
    FEASIBILITY,
    read_json,
    save_json,
    forep_records,
    excel_formula,
    function_calls,
)
from evaluation.metrics import agreement, fraction


def compare():
    data = {
        k: read_json(FEASIBILITY / f"compare_{k}.json")
        for k in ("hf", "excel", "libreoffice", "formulas")
    }
    native = {r["id"]: r["result"] for r in data["excel"]["rows"]}
    summary = {}
    for engine, d in data.items():
        groups = {}
        for group in sorted(set(r["group"] for r in d["rows"])):
            rs = [r for r in d["rows"] if r["group"] == group]
            groups[group] = dict(
                size=len(rs),
                statuses=dict(Counter(r["result"]["status"] for r in rs)),
                normal=sum(r["result"]["status"] == "ok" for r in rs),
                same_normal=sum(
                    r["result"]["status"] == "ok"
                    and agreement(r["result"], native[r["id"]])
                    for r in rs
                ),
                agreed=sum(agreement(r["result"], native[r["id"]]) for r in rs),
            )
        summary[engine] = dict(
            version=d["version"],
            seconds=d["seconds"],
            groups=groups,
            controls=fraction(
                sum(r.get("matches_control", False) for r in d["rows"]),
                sum(r["group"] == "control" for r in d["rows"]),
            ),
        )
    save_json(FEASIBILITY / "engine_comparison.json", summary)
    stats = read_json(FEASIBILITY / "dataset_stats.json")
    forep = stats["forep"]["release"]["correct_functions"]["formula_count"]
    nl = Counter()
    for split in stats["nl2formula"].values():
        nl.update(split["functions"]["formula_count"])
    names = {r["id"]: set(function_calls(r["formula"])) for r in data["excel"]["rows"]}
    matrix = {}
    for name in sorted(set(forep) | set(nl)):
        ids = [key for key, observed in names.items() if name in observed]
        row = {
            "forep_reference_count": forep.get(name, 0),
            "nl_reference_count": nl[name],
            "tested_ids": ids,
        }
        for engine, d in data.items():
            tested = [r for r in d["rows"] if r["id"] in ids]
            row[engine] = {
                "agreed_with_excel": fraction(
                    sum(agreement(r["result"], native[r["id"]]) for r in tested),
                    len(tested),
                ),
                "statuses": dict(Counter(r["result"]["status"] for r in tested)),
            }
        matrix[name] = row
    save_json(FEASIBILITY / "function_coverage.json", matrix)


def audit():
    rows = read_json(FEASIBILITY / "full_rows.json")
    native = {
        r["id"]: r["result"]
        for r in read_json(FEASIBILITY / "compare_full_excel.json")["rows"]
    }
    eligible, disagreements = [], []
    gold_ok = native_replay = native_pair = 0
    typed = matched = 0
    for r in rows:
        ok = {}
        for role in ("bad", "gold"):
            key = r["id"] + ":" + role
            h, e = r[role + "_result"], native[key]
            ok[role] = agreement(h, e)
            matched += ok[role]
            typed += h["status"] in ("ok", "excel_error") and e["status"] in (
                "ok",
                "excel_error",
            )
            if not ok[role]:
                disagreements.append(dict(id=key, formula=r[role], hf=h, excel=e))
        b, g = native[r["id"] + ":bad"], native[r["id"] + ":gold"]
        replay = b["status"] == "excel_error" and b["error_type"] == r["error"]
        gold_ok += g["status"] == "ok"
        native_replay += replay
        native_pair += replay and g["status"] == "ok"
        if all(ok.values()) and replay and g["status"] == "ok":
            eligible.append(r["id"])
    s = set(eligible)
    visible_gold = []
    for item in forep_records():
        visible = {
            excel_formula(cell["v"])
            for sheet in item["table"]["sheets"].values()
            for cell in sheet["cells"].values()
            if cell["t"] == "f"
        }
        if excel_formula(item["gold"]) in visible:
            visible_gold.append(item["id"])
    save_json(
        BENCHMARKS / "verified_forep.json",
        dict(
            target_rule="same-sheet scratch cell",
            eligible_ids=eligible,
            excluded_ids=[r["id"] for r in rows if r["id"] not in s],
            per_error=dict(Counter(r["error"] for r in rows if r["id"] in s)),
            gold_visible_in_table=visible_gold,
            eligible_without_visible_gold=[
                i for i in eligible if i not in visible_gold
            ],
            native_gold_success=fraction(gold_ok, len(rows)),
            native_reproduction=fraction(native_replay, len(rows)),
            native_paired=fraction(native_pair, len(rows)),
            agreement_on_all=fraction(matched, 2 * len(rows)),
            agreement_when_both_typed=fraction(matched, typed),
            disagreements=disagreements,
        ),
    )


if __name__ == "__main__":
    compare()
    audit()
