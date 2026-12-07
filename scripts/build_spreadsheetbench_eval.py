"""Build leak-free, multi-test OOD evaluation panels from SpreadsheetBench v1 (all_data_912_v0.1).

Produces two complementary, 3-table multi-test JSONL benchmarks in data/processed/benchmarks/:
  1. ssb_v1_repair.jsonl:
     Real-world forum formula repair tasks where input.xlsx already contains the user's faulty
     formula at the target cell and answer.xlsx contains the expert-fixed formula.
  2. ssb_v1_gen_noerror.jsonl:
     Real-world forum formula tasks where input.xlsx has an empty target cell and answer.xlsx
     contains the expert formula (stored in both `gold` and `bad`, with `error="no_error"`).
     - Run with `--mode repair` to measure OOD No-Error Restraint (false-positive over-editing).
     - Run with `--mode regenerate` to measure OOD From-Scratch Formula Synthesis (forgetting check).

Every accepted case satisfies:
  - Strict zero overlap with FoRepBench (618), FoRep seed_data (59), SFT v3 train/valid (1,980),
    and Silent Blind 120.
  - Zero visible gold formula anywhere in the serialized input table(s).
  - Exactly 3 distinct test workbooks (1 original + 2 variants) for true Multi-Test Execution Accuracy.
  - HyperFormula executes `gold` cleanly (`status == "ok"`) on all 3 tables AND matches the official
    real-Excel cached value in `answer.xlsx` on all 3 tables (100% dual-engine faithfulness).
  - For REPAIR: `bad` fails (runtime error or wrong value) on >=1 of the 3 tables.
  - Serialized prompt length <= --max-prompt-chars (default 16,000 chars).
"""

from __future__ import annotations

import argparse
from collections import Counter
from datetime import date, datetime, time, timedelta
import hashlib
import json
from pathlib import Path
import re
import warnings
from zipfile import ZipFile

from defusedxml.ElementTree import fromstring
import openpyxl
from openpyxl.utils import get_column_letter, range_boundaries
from openpyxl.utils.datetime import CALENDAR_WINDOWS_1900, to_excel

from evaluation.metrics import agreement, same_value
from src.dataset_loader import (
    BENCHMARKS,
    MAX_CELLS,
    MAX_RECTANGLE,
    RAW,
    SFT_DATA,
    InputIssue,
    bounded_address,
    excel_formula,
    function_calls,
    load_table,
    read_json,
    save_json,
)
from src.formula_executor import FormulaExecutorPool, portable_spelling
from src.prompts import build_messages

warnings.filterwarnings("ignore")

DEFAULT_V1_ROOT = RAW / "spreadsheetbench/v1_912/all_data_912_v0.1"
DEFAULT_V400_ROOT = RAW / "spreadsheetbench/v1_verified400/spreadsheetbench_verified_400"
RANGE_RE = re.compile(
    r"^\$?([A-Za-z]{1,3})\$?([1-9]\d{0,6})(?::\$?([A-Za-z]{1,3})\$?([1-9]\d{0,6}))?$"
)
EXCEL_ERRORS = {
    "#DIV/0!",
    "#N/A",
    "#NAME?",
    "#NULL!",
    "#NUM!",
    "#REF!",
    "#VALUE!",
    "#CALC!",
    "#SPILL!",
}


def norm_txt(text: str | None) -> str:
    return re.sub(r"\s+", " ", str(text or "").strip().lower())


def parse_target(pos: str, answer_sheet: str | None) -> tuple[str | None, str | None, int, bool]:
    part = str(pos or "").split(",")[0].strip()
    sheet = answer_sheet
    if "!" in part:
        sh, part = part.rsplit("!", 1)
        sheet = sh.strip("'")
    m = RANGE_RE.match(part.strip())
    if not m:
        return sheet, None, 0, False
    c1, r1, c2, r2 = m.group(1).upper(), int(m.group(2)), m.group(3), m.group(4)
    if not c2:
        return sheet, f"{c1}{r1}", 1, True
    min_c, min_r, max_c, max_r = range_boundaries(f"{c1}{r1}:{c2.upper()}{int(r2)}")
    n_cells = (max_c - min_c + 1) * (max_r - min_r + 1)
    return sheet, f"{get_column_letter(min_c)}{min_r}", n_cells, False


def format_target(sheet: str, cell: str) -> str:
    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", sheet):
        return f"{sheet}!{cell}"
    escaped = sheet.replace("'", "''")
    return f"'{escaped}'!{cell}"


def clean_formula(text: str) -> str:
    f = excel_formula(text)
    try:
        return portable_spelling(f)
    except InputIssue:
        return f


def extract_json_table(path: Path) -> tuple[dict, list[str]]:
    """Extract FoRep-style typed JSON table from an .xlsx workbook, normalizing _xlfn prefixes."""
    notes: list[str] = []
    with ZipFile(path) as archive:
        infos = archive.infolist()
        if len(infos) > 2000 or sum(i.file_size for i in infos) > 32 * 1024 * 1024:
            raise InputIssue("resource_limit", "Workbook exceeds zip size/entry limits")
        for entry in infos:
            name = entry.filename.lower()
            if any(
                term in name
                for term in (
                    "vbaproject",
                    "macrosheet",
                    "connections.xml",
                    "querytables/",
                    "embeddings/",
                    "activex/",
                )
            ):
                raise InputIssue("unsupported_workbook", f"Active feature: {name}")
            if "externallink" in name:
                notes.append("externallink")
            if "xl/tables/" in name:
                notes.append("table")
            if "pivot" in name:
                notes.append("pivot")
        root = fromstring(archive.read("xl/workbook.xml"))
        if any(n.tag.rsplit("}", 1)[-1] == "definedName" for n in root.iter()):
            notes.append("definedName")
        total = 0
        for entry in infos:
            if not re.fullmatch(r"xl/worksheets/[^/]+\.xml", entry.filename, re.I):
                continue
            rows, cols = 0, 0
            for el in fromstring(archive.read(entry)).iter():
                local = el.tag.rsplit("}", 1)[-1]
                if local == "mergeCell":
                    notes.append("mergeCell")
                elif local == "c":
                    row, col = bounded_address(el.get("r"))
                    rows, cols = max(rows, row), max(cols, col)
                    total += 1
            if rows * cols > MAX_RECTANGLE or total > MAX_CELLS:
                raise InputIssue("resource_limit", "Workbook grid exceeds bounds")

    book = openpyxl.load_workbook(path, read_only=True, data_only=False, keep_links=False)
    try:
        if book.epoch != CALENDAR_WINDOWS_1900:
            raise InputIssue("unsupported_workbook", "1904-date workbook")
        data = {"sheets": {}, "sheetNames": book.sheetnames}
        for sheet in book.worksheets:
            sheet.reset_dimensions()
            cells = {}
            for row in sheet.iter_rows():
                for c in row:
                    v = c.value
                    if v is None:
                        continue
                    t = c.data_type
                    if t == "f":
                        if not isinstance(v, str):
                            if hasattr(v, "text") and isinstance(v.text, str):
                                v = v.text
                                notes.append("arrayFormula")
                            else:
                                raise InputIssue(
                                    "unsupported_workbook",
                                    "Unsupported array/data-table formula metadata",
                                )
                        v = clean_formula(v)
                    elif isinstance(v, (date, datetime, time, timedelta)):
                        t, v = "n", to_excel(v, book.epoch)
                    cells[c.coordinate.upper()] = {"t": t, "v": v}
            data["sheets"][sheet.title] = {"cells": cells}
        load_table(data)
        return data, sorted(set(notes))
    finally:
        book.close()


def read_cached_cell(path: Path, sheet_name: str, cell_ref: str):
    wb = openpyxl.load_workbook(path, data_only=True)
    try:
        ws = wb[sheet_name] if sheet_name in wb.sheetnames else wb.active
        v = ws[cell_ref].value
        if isinstance(v, (date, datetime, time, timedelta)):
            v = to_excel(v, wb.epoch)
        return v
    finally:
        wb.close()


def visible_gold_in_table(table: dict, gold: str) -> bool:
    g_norm = "".join(excel_formula(gold).upper().split())
    for sh in table["sheets"].values():
        for cell in sh["cells"].values():
            if cell.get("t") == "f" and isinstance(cell.get("v"), str):
                if "".join(excel_formula(cell["v"]).upper().split()) == g_norm:
                    return True
    return False


def load_existing_fingerprints() -> tuple[set[str], set[str]]:
    qs: set[str] = set()
    table_hashes: set[str] = set()
    for p in [RAW / "forep/FoRepBenchmarks.json", RAW / "forep/seed_data.json"]:
        if p.exists():
            for r in read_json(p):
                if r.get("utterance"):
                    qs.add(norm_txt(r["utterance"])[:120])
                if r.get("data", {}).get("sheets"):
                    try:
                        h = hashlib.sha256(
                            json.dumps(load_table(r["data"]), sort_keys=True, ensure_ascii=False).encode()
                        ).hexdigest()
                        table_hashes.add(h)
                    except Exception:
                        pass
    for p in [
        SFT_DATA / "v3/sft_train_cases_v3.jsonl",
        SFT_DATA / "v3/sft_valid_cases_v3.jsonl",
        BENCHMARKS / "silent_blind_test.jsonl",
        BENCHMARKS / "ood_dev_seed.jsonl",
    ]:
        if p.exists():
            for line in p.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                r = json.loads(line)
                if r.get("question"):
                    qs.add(norm_txt(r["question"])[:120])
                if r.get("table"):
                    try:
                        h = hashlib.sha256(
                            json.dumps(load_table(r["table"]), sort_keys=True, ensure_ascii=False).encode()
                        ).hexdigest()
                        table_hashes.add(h)
                    except Exception:
                        pass
    return qs, table_hashes


def excel_cross_verify(cases: list[dict]) -> dict:
    """Cross-verify every (table x gold/bad) on Windows Desktop Excel via COM."""
    import win32com.client
    import pywintypes

    errors_map = {
        2000: "#NULL!",
        2007: "#DIV/0!",
        2015: "#VALUE!",
        2023: "#REF!",
        2029: "#NAME?",
        2036: "#NUM!",
        2042: "#N/A",
        2043: "#GETTING_DATA",
        2045: "#SPILL!",
        2049: "#CALC!",
    }

    def run_in_excel(app, xlsx_path: Path, sheet_name: str, cell_ref: str, formula: str) -> dict:
        book = None
        try:
            book = app.Workbooks.Open(str(xlsx_path.resolve()), UpdateLinks=0, ReadOnly=True)
            ws = book.Worksheets(sheet_name)
            target = ws.Range(cell_ref)
            try:
                target.Formula2 = excel_formula(formula)
            except pywintypes.com_error as exc:
                return {"status": "parse_error", "value": None, "error_type": None, "detail": str(exc)[:200]}
            app.CalculateFull()

            def read_c(c):
                val = c.Value2
                if isinstance(val, int) and not isinstance(val, bool) and val < 0:
                    if ws.Evaluate(f"ISERROR({c.Address})"):
                        return {"error": errors_map.get(val & 0xFFFF, str(c.Text))}
                if val is None:
                    return ""
                return val

            region = target.SpillingToRange if target.HasSpill else target
            if region.CountLarge > 10000:
                return {"status": "resource_limit", "value": None, "error_type": None}
            if region.CountLarge == 1:
                v = read_c(target)
            else:
                v = [
                    [read_c(region.Cells(i, j)) for j in range(1, region.Columns.Count + 1)]
                    for i in range(1, region.Rows.Count + 1)
                ]
            bad_err = (
                v
                if isinstance(v, dict)
                else (next((x for row in v for x in row if isinstance(x, dict)), None) if isinstance(v, list) else None)
            )
            if bad_err:
                return {"status": "excel_error", "value": None, "error_type": bad_err["error"]}
            return {"status": "ok", "value": v, "error_type": None}
        except Exception as exc:
            return {"status": "engine_error", "value": None, "error_type": None, "detail": str(exc)[:200]}
        finally:
            if book is not None:
                book.Close(False)

    app = win32com.client.DispatchEx("Excel.Application")
    audit_rows = []
    try:
        app.Visible = False
        app.DisplayAlerts = False
        app.AutomationSecurity = 3
        app.EnableEvents = False
        app.AskToUpdateLinks = False
        app.ScreenUpdating = False
        version = f"Excel {app.Version} build {app.Build}"
        for item in cases:
            sheet_name = item["sheet_name"]
            cell_ref = item["cell_ref"]
            gold_ok_all = True
            bad_agree_all = True
            per_table = []
            for p_str, hf_g, hf_b in zip(item["input_paths"], item["hf_gold"], item["hf_bad"]):
                ex_g = run_in_excel(app, Path(p_str), sheet_name, cell_ref, item["case"]["gold"])
                g_match = agreement(hf_g, ex_g)
                if not g_match:
                    gold_ok_all = False
                if hf_b is not None:
                    ex_b = run_in_excel(app, Path(p_str), sheet_name, cell_ref, item["case"]["bad"])
                    b_match = agreement(hf_b, ex_b)
                    # For non-ok parse/engine errors on bad, accept if Excel also fails or differs from gold
                    if not b_match and hf_b["status"] not in ("ok", "excel_error"):
                        b_match = (ex_b["status"] != "ok") or (not same_value(ex_b["value"], ex_g["value"]))
                    if not b_match:
                        bad_agree_all = False
                else:
                    ex_b = None
                    b_match = True
                per_table.append(
                    {"xlsx": Path(p_str).name, "gold_match": g_match, "bad_match": b_match, "excel_gold": ex_g, "excel_bad": ex_b}
                )
            audit_rows.append(
                {
                    "id": item["case"]["id"],
                    "gold_excel_agree_all": gold_ok_all,
                    "bad_excel_agree_all": bad_agree_all,
                    "tables": per_table,
                }
            )
    finally:
        app.Quit()
    return {"excel_version": version, "rows": audit_rows}


def write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--v1-root", type=Path, default=DEFAULT_V1_ROOT)
    ap.add_argument("--v400-root", type=Path, default=DEFAULT_V400_ROOT)
    ap.add_argument("--max-prompt-chars", type=int, default=16000)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--excel", action="store_true", help="Cross-verify REPAIR panel in local Windows Desktop Excel.")
    ap.add_argument("--out-repair", type=Path, default=BENCHMARKS / "ssb_v1_repair.jsonl")
    ap.add_argument("--out-gen", type=Path, default=BENCHMARKS / "ssb_v1_gen_noerror.jsonl")
    ap.add_argument("--out-manifest", type=Path, default=BENCHMARKS / "ssb_v1_eval_manifest.json")
    args = ap.parse_args()

    ds = read_json(args.v1_root / "dataset.json")
    v400_ids = {
        str(r["id"])
        for r in read_json(args.v400_root / "dataset.json")
        if not r.get("exclude")
    }
    existing_qs, existing_hashes = load_existing_fingerprints()

    raw_repair = []
    raw_gen = []
    scan_stats = Counter()

    for r in ds:
        scan_stats["total_v1_rows"] += 1
        if r.get("instruction_type") != "Cell-Level Manipulation":
            scan_stats["skip_sheet_level"] += 1
            continue
        sp = args.v1_root / r["spreadsheet_path"]
        inputs = sorted(sp.glob("*_input.xlsx"))
        answers = sorted(sp.glob("*_answer.xlsx"))
        if not inputs or len(inputs) != len(answers):
            scan_stats["skip_missing_workbooks"] += 1
            continue
        sheet_hint, cell, n_cells, is_single = parse_target(r.get("answer_position"), r.get("answer_sheet"))
        if not cell:
            scan_stats["skip_unparsed_pos"] += 1
            continue
        if norm_txt(r.get("instruction"))[:120] in existing_qs:
            scan_stats["drop_question_leakage"] += 1
            continue
        try:
            wb_in = openpyxl.load_workbook(inputs[0], data_only=False)
            wb_an = openpyxl.load_workbook(answers[0], data_only=False)
            ws_in = wb_in[sheet_hint] if sheet_hint in wb_in.sheetnames else wb_in.active
            ws_an = wb_an[sheet_hint] if sheet_hint in wb_an.sheetnames else wb_an.active
            sheet_name = ws_in.title
            in_f = ws_in[cell].value
            an_f = ws_an[cell].value
            if hasattr(in_f, "text"):
                in_f = in_f.text
            if hasattr(an_f, "text"):
                an_f = an_f.text
            wb_in.close()
            wb_an.close()
        except Exception:
            scan_stats["skip_openpyxl_read_error"] += 1
            continue

        in_is_f = isinstance(in_f, str) and in_f.startswith("=")
        an_is_f = isinstance(an_f, str) and an_f.startswith("=")
        if not an_is_f:
            scan_stats["skip_non_formula_answer"] += 1
            continue

        gold = clean_formula(an_f)
        bad = clean_formula(in_f) if in_is_f else None
        item = dict(
            raw_id=str(r["id"]),
            in_verified400=str(r["id"]) in v400_ids,
            is_single_cell=is_single,
            answer_position=str(r.get("answer_position")),
            n_answer_cells=n_cells,
            sheet_name=sheet_name,
            cell_ref=cell,
            target=format_target(sheet_name, cell),
            question=str(r["instruction"]).strip(),
            bad=bad,
            gold=gold,
            inputs=inputs,
            answers=answers,
        )
        if bad is not None and "".join(bad.upper().split()) != "".join(gold.upper().split()):
            raw_repair.append(item)
        elif bad is None:
            raw_gen.append(item)
        else:
            scan_stats["skip_same_formula_in_input_and_answer"] += 1

    print(f"Candidates: raw_repair={len(raw_repair)}, raw_gen={len(raw_gen)}", flush=True)

    panel_stats: dict[str, Counter] = {"repair": Counter(), "gen_noerror": Counter()}
    built_repair_meta: list[dict] = []
    built_gen_meta: list[dict] = []

    with FormulaExecutorPool(workers=args.workers) as pool:
        for panel_name, cands, sink in [
            ("repair", raw_repair, built_repair_meta),
            ("gen_noerror", raw_gen, built_gen_meta),
        ]:
            st = panel_stats[panel_name]
            for item in cands:
                extracted = []
                all_notes: set[str] = set()
                failed = None
                for inp, ans in zip(item["inputs"], item["answers"]):
                    try:
                        tbl, notes = extract_json_table(inp)
                        all_notes.update(notes)
                        # Remove target cell from table so neither bad nor gold is pre-filled inside the Markdown table.
                        sh_cells = tbl["sheets"][item["sheet_name"]]["cells"]
                        sh_cells.pop(item["cell_ref"], None)
                        extracted.append((tbl, inp, ans))
                    except InputIssue as exc:
                        failed = f"extract:{exc.status}"
                        break
                    except Exception as exc:
                        failed = f"extract:{type(exc).__name__}"
                        break
                if failed:
                    st[failed] += 1
                    continue

                # Deduplicate distinct test workbooks and check zero table overlap with existing datasets.
                uniq = []
                seen_h = set()
                leaked_table = False
                for tbl, inp, ans in extracted:
                    h = hashlib.sha256(
                        json.dumps(load_table(tbl), sort_keys=True, ensure_ascii=False).encode()
                    ).hexdigest()
                    if h in existing_hashes:
                        leaked_table = True
                        break
                    if h not in seen_h:
                        seen_h.add(h)
                        uniq.append((tbl, inp, ans))
                if leaked_table:
                    st["drop_table_leakage"] += 1
                    continue
                if len(uniq) < 3:
                    st["drop_lt3_distinct_tables"] += 1
                    continue

                # Ensure gold is never visible verbatim in table[0].
                if visible_gold_in_table(uniq[0][0], item["gold"]):
                    st["drop_visible_gold"] += 1
                    continue

                # Execute gold across all 3 distinct tables in HyperFormula.
                hf_gold = [pool.execute(tbl, item["target"], item["gold"]).as_dict() for tbl, _, _ in uniq]
                if not all(g["status"] == "ok" for g in hf_gold):
                    b = next(g for g in hf_gold if g["status"] != "ok")
                    st[f"drop_gold_hf:{b['status']}"] += 1
                    continue

                # Match HyperFormula gold outputs against official answer.xlsx cached values on all 3 tables.
                cached_ans = [read_cached_cell(ans, item["sheet_name"], item["cell_ref"]) for _, _, ans in uniq]
                match_ok = True
                for g, cv in zip(hf_gold, cached_ans):
                    if cv is None:
                        if g["value"] != "":
                            match_ok = False
                            break
                    elif isinstance(cv, str) and cv.startswith("#"):
                        match_ok = False
                        break
                    elif not same_value(g["value"], cv):
                        match_ok = False
                        break
                if not match_ok:
                    st["drop_hf_vs_answer_cached_mismatch"] += 1
                    continue

                if panel_name == "repair":
                    hf_bad = [pool.execute(tbl, item["target"], item["bad"]).as_dict() for tbl, _, _ in uniq]
                    any_diff = any(
                        (b["status"] != "ok") or (not same_value(b["value"], g["value"]))
                        for b, g in zip(hf_bad, hf_gold)
                    )
                    if not any_diff:
                        st["drop_bad_matches_gold_all_tables"] += 1
                        continue
                    # Determine observable error strictly from input[0].xlsx cached value or HF execution.
                    cached_bad0 = read_cached_cell(uniq[0][1], item["sheet_name"], item["cell_ref"])
                    if isinstance(cached_bad0, str) and cached_bad0.upper() in EXCEL_ERRORS:
                        err_label = cached_bad0.upper()
                    elif hf_bad[0]["status"] == "excel_error" and hf_bad[0].get("error_type") in EXCEL_ERRORS:
                        err_label = hf_bad[0]["error_type"]
                    elif hf_bad[0]["status"] == "ok":
                        err_label = "silent_logic"
                    else:
                        # Parse/circular/unsupported bad formula -> hide internal tag, treat as silent/unclassified
                        err_label = "silent_or_syntax"
                else:
                    hf_bad = [None] * len(uniq)
                    err_label = "no_error"

                case_obj = dict(
                    id=f"ssb_v1_{panel_name}:{item['raw_id']}",
                    source="SpreadsheetBench_v1",
                    source_id=item["raw_id"],
                    in_verified400=item["in_verified400"],
                    is_single_cell=item["is_single_cell"],
                    answer_position=item["answer_position"],
                    n_answer_cells=item["n_answer_cells"],
                    workbook_notes=sorted(all_notes),
                    table=uniq[0][0],
                    variants=[t for t, _, _ in uniq[1:]],
                    question=item["question"],
                    target=item["target"],
                    target_source="official_answer_position",
                    bad=item["bad"] if panel_name == "repair" else item["gold"],
                    gold=item["gold"],
                    error=err_label,
                )

                msgs = build_messages(case_obj, mode="repair")
                plen = sum(len(m["content"]) for m in msgs)
                if plen > args.max_prompt_chars:
                    st["drop_prompt_too_long"] += 1
                    continue
                case_obj["prompt_chars"] = plen
                st["accepted_hf_and_cached"] += 1
                sink.append(
                    dict(
                        case=case_obj,
                        sheet_name=item["sheet_name"],
                        cell_ref=item["cell_ref"],
                        input_paths=[str(inp) for _, inp, _ in uniq],
                        hf_gold=hf_gold,
                        hf_bad=hf_bad,
                    )
                )

    excel_audit = None
    if args.excel and built_repair_meta:
        print(f"Running Windows Desktop Excel live cross-verification on {len(built_repair_meta)} REPAIR cases...", flush=True)
        excel_audit = excel_cross_verify(built_repair_meta)
        audit_by_id = {r["id"]: r for r in excel_audit["rows"]}
        kept_repair = []
        for m in built_repair_meta:
            ar = audit_by_id[m["case"]["id"]]
            if ar["gold_excel_agree_all"] and ar["bad_excel_agree_all"]:
                kept_repair.append(m)
                panel_stats["repair"]["excel_live_verified"] += 1
            else:
                panel_stats["repair"]["drop_excel_live_mismatch"] += 1
        built_repair_meta = kept_repair
        save_json(BENCHMARKS / "ssb_v1_repair_excel_audit.json", excel_audit)

    repair_cases = [m["case"] for m in built_repair_meta]
    gen_cases = [m["case"] for m in built_gen_meta]
    write_jsonl(args.out_repair, repair_cases)
    write_jsonl(args.out_gen, gen_cases)

    def summarize(cases: list[dict]) -> dict:
        lens = sorted(c["prompt_chars"] for c in cases)
        funcs = Counter(fn for c in cases for fn in set(function_calls(c["gold"])))
        return dict(
            count=len(cases),
            in_verified400=sum(c["in_verified400"] for c in cases),
            single_cell=sum(c["is_single_cell"] for c in cases),
            multi_sheet=sum(len(c["table"]["sheets"]) > 1 for c in cases),
            strict_clean_workbooks=sum(not c["workbook_notes"] for c in cases),
            by_error=dict(Counter(c["error"] for c in cases)),
            sheet_counts=dict(Counter(len(c["table"]["sheets"]) for c in cases)),
            prompt_chars=(
                dict(min=lens[0], median=lens[len(lens) // 2], p90=lens[int(len(lens) * 0.9)], max=lens[-1])
                if lens
                else {}
            ),
            top_gold_functions=funcs.most_common(20),
        )

    manifest = dict(
        source="KAKA22/SpreadsheetBench (spreadsheetbench_912_v0.1 + spreadsheetbench_verified_400)",
        max_prompt_chars=args.max_prompt_chars,
        excel_live_cross_verified=bool(args.excel),
        scan_stats=dict(scan_stats),
        repair_filter_stats=dict(panel_stats["repair"]),
        gen_noerror_filter_stats=dict(panel_stats["gen_noerror"]),
        repair_summary=summarize(repair_cases),
        gen_noerror_summary=summarize(gen_cases),
        outputs=dict(repair=str(args.out_repair), gen_noerror=str(args.out_gen)),
    )
    save_json(args.out_manifest, manifest)
    print(json.dumps(manifest, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
