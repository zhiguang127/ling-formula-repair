"""Replay a fixed, audited comparison panel in four real engines. No external I/O in formulas."""

import argparse
import contextlib
import io
import os
import random
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from time import perf_counter

from evaluation.metrics import agreement
from evaluation.run_benchmark import SEED
from src.dataset_loader import (
    FEASIBILITY,
    bounded_address,
    excel_formula,
    forep_records,
    function_calls,
    load_table,
    nl_records,
    nl_table,
    save_json,
    scratch_cell,
    strata,
)
from src.formula_executor import execute_formula, inspect_formula

# The Office comparison is restricted to this release and these reviewed call names.
NATIVE_CALLS = set(
    """ABS ADD AVE AVERAG AVERAGE AVERAGEI AVERAGEIF AVERAGEIFS AVERAGEX AVEREAGE AVEREG AVERG
AVERGAE AVERGAGE AVERGE AVG AVGERAGE AVRAGE BUNOS CHOOSE CHOOSECOLS COLUMN COMISSION COUNTIF COUNTX
DATE DCOUNTX FAC FACT FALSE FILTER HSTACK IF IFERROR IFNA INDEX ISBLANK ISNA ISNUMBER LEFT LEN LET
MATCH MAX MAXIFS MAXIMUM MAXX MEDIAN MEDIANX MIN MINIFS MINX MULTIPLY NA NOT PI PRCE PRD PRDCT PRDUCT
PRICE PRICEMULTIPLY PRICES PROD PRODUCT PRODYCT QUANITY ROW ROWS SEARCH SEQUENCE SM SMM SOM SORT SORTBY
SQRT SUM SUMA SUMAB SUMAPRODUCT SUME SUMIF SUMIFS SUMIFT SUMM SUMMA SUMMARIZE SUMPRICESC SUMPROD
SUMPRODUCT SUMQ SUMQUOTE SUMS SUMX SUMZ SUM_PRODUCT TAKE TEMPERATURE TRUE UNIQUE UNKOWN_FUNC
UNRECOGNIZEDFUNCTION VALUE VAT VLOOKUP XLOOKUP YEAR""".split()
)
ERRORS = {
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
CONTROL_TABLE = {
    "sheets": {
        "Sheet1": {
            "cells": {
                "A1": {"t": "s", "v": "Item"},
                "B1": {"t": "s", "v": "Price"},
                "C1": {"t": "s", "v": "Units"},
                "A2": {"t": "s", "v": "Apple"},
                "B2": {"t": "n", "v": 2},
                "C2": {"t": "n", "v": 3},
                "A3": {"t": "s", "v": "Pear"},
                "B3": {"t": "n", "v": 4},
                "C3": {"t": "n", "v": 0},
                "A4": {"t": "s", "v": "Apple"},
                "B4": {"t": "n", "v": 5},
                "C4": {"t": "n", "v": 2},
            }
        }
    }
}
# Hand-verifiable expected results, independent of each spreadsheet engine.
PROBES = [
    ("product", "=B2*C2", 6),
    ("sum", "=SUM(B2:B4)", 11),
    ("if", "=IF(C3=0,0,B3/C3)", 0),
    ("iferror", '=IFERROR(B3/C3,"")', ""),
    ("exact-lookup", '=VLOOKUP("Pear",A2:C4,2,FALSE)', 4),
    ("lookup-miss", '=VLOOKUP("Kiwi",A2:C4,2,FALSE)', {"error": "#N/A"}),
    ("lookup-column", '=VLOOKUP("Pear",A2:C4,5,FALSE)', {"error": "#REF!"}),
    ("name", "=SUMM(B2:B4)", {"error": "#NAME?"}),
    ("div0", "=B3/C3", {"error": "#DIV/0!"}),
    ("coercion", '=B2+"abc"', {"error": "#VALUE!"}),
    ("numeric-text", '=VALUE("3")+B2', 5),
    ("sumif", '=SUMIF(A2:A4,"Apple",B2:B4)', 7),
    ("sumproduct", "=SUMPRODUCT(B2:B4,C2:C4)", 16),
    ("index-match", '=INDEX(B2:B4,MATCH("Pear",A2:A4,0))', 4),
    ("average", "=AVERAGE(C2:C4)", 5 / 3),
    ("filter-reduce", '=SUM(FILTER(B2:B4,A2:A4="Apple"))', 7),
    ("filter-spill", '=FILTER(B2:B4,A2:A4="Apple")', [[2], [5]]),
    ("unique", "=UNIQUE(A2:A4)", [["Apple"], ["Pear"]]),
    ("choosecols", "=CHOOSECOLS(B2:C4,2)", [[3], [0], [2]]),
    ("let", "=LET(q,B2*C2,q+1)", 7),
    ("hstack", "=HSTACK(B2,C2)", [[2, 3]]),
    ("take", "=TAKE(B2:B4,2)", [[2], [4]]),
    ("xlookup", '=XLOOKUP("Pear",A2:A4,B2:B4)', 4),
    ("logic", "=ISNUMBER(B2)", True),
    ("literal-error", '="#N/A"', "#N/A"),
    ("empty-reference", "=H1", 0),
    ("date", "=DATE(2024,1,1)", 45292),
    ("custom", "=SUMX(B2:B4)", {"error": "#NAME?"}),
    ("empty-filter", '=FILTER(B2:B4,A2:A4="Kiwi")', {"error": "#CALC!"}),
]


def jobs(full=False):
    out = []
    if not full:
        out.extend(
            dict(
                id="control:" + name,
                table=CONTROL_TABLE,
                target="Z100",
                formula=f,
                expected=y,
                group="control",
            )
            for name, f, y in PROBES
        )
    records = list(forep_records())
    for r in records if full else strata(records, 50, SEED):
        for mode in ("bad", "gold"):
            out.append(
                dict(
                    id=r["id"] + ":" + mode,
                    table=r["table"],
                    target=r["target"],
                    formula=excel_formula(r[mode]),
                    group="forep_" + mode,
                )
            )
    if not full:
        groups = nl_records("train")
        choices = {}
        for i, g in enumerate(groups):
            for j, q in enumerate(g["t5Formulas"]):
                choices.setdefault(q["Level"], []).append((i, j))
        rng = random.Random(SEED)
        for level in sorted(choices):
            for i, j in rng.sample(choices[level], 20):
                group = groups[i]
                ctx = nl_table(group)
                q = group["t5Formulas"][j]
                out.append(
                    dict(
                        id=f"nl:train:{i}:{j}",
                        table=ctx,
                        target=scratch_cell(ctx),
                        formula=excel_formula(q["Formula2"]),
                        group="nl_" + level,
                    )
                )
    return out


def safe_table(job):
    table = load_table(job["table"])
    formulas = [job["formula"]] + [
        v for cells in table.values() for k, v in cells.values() if k == "f"
    ]
    for formula in formulas:
        names = inspect_formula(formula)
        if names - NATIVE_CALLS:
            raise ValueError(
                "Outside native comparison allowlist: "
                + str(sorted(names - NATIVE_CALLS))
            )
    return table


def result(value):
    return {"status": "ok", "value": value, "error_type": None}


def err(value):
    return {"status": "excel_error", "value": None, "error_type": value}


def exception(e):
    return {
        "status": "engine_error",
        "value": None,
        "error_type": None,
        "detail": str(e)[:320],
    }


def excel_replay(panel):
    import win32com.client
    import pywintypes

    app = win32com.client.DispatchEx("Excel.Application")
    rows = {}
    try:
        app.Visible = False
        app.DisplayAlerts = False
        app.AutomationSecurity = 3
        app.EnableEvents = False
        app.AskToUpdateLinks = False
        app.ScreenUpdating = False
        version = f"Excel {app.Version} build {app.Build}"
        for job in panel:
            book = None
            try:
                table = safe_table(job)
                book = app.Workbooks.Add(-4167)
                sheet = book.Worksheets(1)
                sheet.Name = "Sheet1"
                for a, (kind, v) in table["Sheet1"].items():
                    c = sheet.Range(a)
                    if kind in {"f", "e"}:
                        c.Formula2 = excel_formula(v)
                    elif kind == "s":
                        c.Value2 = "'" + v
                    else:
                        c.Value2 = v
                target = sheet.Range(job["target"])
                try:
                    target.Formula2 = job["formula"]
                except pywintypes.com_error as e:
                    rows[job["id"]] = {
                        "status": "formula_rejected",
                        "value": None,
                        "error_type": None,
                        "detail": str(e)[:320],
                    }
                    continue
                sheet.Calculate()

                def read_cell(c):
                    value = c.Value2
                    if (
                        isinstance(value, int)
                        and not isinstance(value, bool)
                        and value < 0
                    ):
                        # Ordinary negative numbers remain numbers; Excel tests the cell's value type.
                        if sheet.Evaluate(f"ISERROR({c.Address})"):
                            return {"error": ERRORS.get(value & 0xFFFF, str(c.Text))}
                    return value

                region = target.SpillingToRange if target.HasSpill else target
                if region.CountLarge > 100000:
                    raise ValueError("Spill exceeds limit")
                if region.CountLarge == 1:
                    value = read_cell(target)
                else:
                    value = [
                        [
                            read_cell(region.Cells(i, j))
                            for j in range(1, region.Columns.Count + 1)
                        ]
                        for i in range(1, region.Rows.Count + 1)
                    ]
                bad = (
                    next((x for row in value for x in row if isinstance(x, dict)), None)
                    if isinstance(value, list)
                    else None
                )
                if isinstance(value, dict):
                    bad = value
                rows[job["id"]] = err(bad["error"]) if bad else result(value)
            except Exception as e:
                rows[job["id"]] = exception(e)
            finally:
                if book is not None:
                    book.Close(False)
    finally:
        app.Quit()
    return version, rows


ARRAY_CALLS = {
    "FILTER",
    "UNIQUE",
    "CHOOSECOLS",
    "HSTACK",
    "TAKE",
    "SORT",
    "SORTBY",
    "SEQUENCE",
    "LET",
    "XLOOKUP",
}


def needs_shape(formula):
    # These aggregators reduce *all* operands to one worksheet value.
    if re.match(
        r"^=(?:SUM|AVERAGE|MIN|MAX|ROWS|COLUMNS|COUNT|MEDIAN)\(", formula, re.I
    ):
        return False
    return bool(ARRAY_CALLS.intersection(function_calls(formula)))


def shape_cells(job):
    # Two diagnostic cells above the scratch anchor, outside the source table.
    from openpyxl.utils import get_column_letter

    row, col = bounded_address(job["target"])
    return get_column_letter(col) + str(row - 2), get_column_letter(col) + str(row - 1)


def valid_shape(h, w):
    return (
        type(h) in (int, float)
        and type(w) in (int, float)
        and 1 <= h <= 10000
        and 1 <= w <= 512
        and int(h) == h
        and int(w) == w
        and h * w <= 100000
    )


def fixture(path, job, shape=None):
    import xlsxwriter

    with xlsxwriter.Workbook(
        path, {"use_future_functions": True, "strings_to_urls": False}
    ) as book:
        sheet = book.add_worksheet("Sheet1")
        for a, (kind, v) in safe_table(job)["Sheet1"].items():
            if kind in {"f", "e"}:
                sheet.write_formula(a, excel_formula(v), None, -987654321.125)
            elif kind == "s":
                sheet.write_string(a, v)
            elif kind == "b":
                sheet.write_boolean(a, v)
            else:
                sheet.write_number(a, v)
        if shape:
            row, col = bounded_address(job["target"])
            h, w = shape
            sheet.write_dynamic_array_formula(
                row - 1,
                col - 1,
                row + h - 2,
                col + w - 2,
                job["formula"],
                None,
                -987654321.125,
            )
        else:
            sheet.write_formula(job["target"], job["formula"], None, -987654321.125)
            if needs_shape(job["formula"]):
                for addr, fn in zip(shape_cells(job), ("ROWS", "COLUMNS")):
                    sheet.write_formula(
                        addr,
                        "=" + fn + "(" + job["formula"][1:] + ")",
                        None,
                        -987654321.125,
                    )


def cached_result(path, target):
    from openpyxl import load_workbook
    from openpyxl.utils.cell import range_boundaries

    fb = load_workbook(path, data_only=False)
    vb = load_workbook(path, data_only=True)
    try:
        form = fb.active[target].value
        region = getattr(form, "ref", target)
        a, b, c, d = range_boundaries(region)
        matrix = []
        for row in vb.active.iter_rows(min_row=b, max_row=d, min_col=a, max_col=c):
            values = []
            for cell in row:
                if cell.data_type == "e":
                    return err(cell.value)
                v = cell.value
                if v == -987654321.125:
                    return {
                        "status": "not_recalculated",
                        "value": None,
                        "error_type": None,
                    }
                if v is None and cell.data_type in ("str", "s", "inlineStr"):
                    v = ""
                from datetime import date, datetime
                from openpyxl.utils.datetime import to_excel

                if isinstance(v, (date, datetime)):
                    v = to_excel(v)
                values.append(v)
            matrix.append(values)
        return result(matrix[0][0] if a == c and b == d else matrix)
    finally:
        fb.close()
        vb.close()


def libre_replay(panel, inputs, tmp):
    soffice = os.environ.get("SOFFICE") or shutil.which("soffice")
    if not soffice:
        raise RuntimeError("Set SOFFICE to a LibreOffice headless binary")
    dest = tmp / "converted"
    dest.mkdir()
    profile = tmp / "profile"
    (profile / "user").mkdir(parents=True)
    # Read only generated, macro-free fixtures. External relationships and all network formulas are excluded.
    (profile / "user/registrymodifications.xcu").write_text(
        '<?xml version="1.0"?><oor:items xmlns:oor="http://openoffice.org/2001/registry">'
        '<item oor:path="/org.openoffice.Office.Common/Security/Scripting">'
        '<prop oor:name="MacroSecurityLevel" oor:op="fuse"><value>3</value></prop>'
        '<prop oor:name="DisableMacrosExecution" oor:op="fuse"><value>true</value></prop></item>'
        '<item oor:path="/org.openoffice.Office.Calc/Formula/Load">'
        '<prop oor:name="OOXMLRecalcMode" oor:op="fuse"><value>0</value></prop></item>'
        '<item oor:path="/org.openoffice.Office.Calc/Content/Update">'
        '<prop oor:name="Link" oor:op="fuse"><value>1</value></prop></item></oor:items>',
        encoding="utf-8",
    )
    flags = [
        soffice,
        "-env:UserInstallation=" + profile.resolve().as_uri(),
        "--headless",
        "--nologo",
        "--norestore",
        "--nodefault",
        "--convert-to",
        "xlsx:Calc MS Excel 2007 XML",
        "--outdir",
        str(dest),
    ]
    rows = {}

    def convert(batch, paths):
        for start in range(0, len(batch), 45):
            chunk = batch[start : start + 45]
            try:
                subprocess.run(
                    flags + [str(paths[j["id"]]) for j in chunk],
                    capture_output=True,
                    timeout=120,
                    check=True,
                )
                for j in chunk:
                    try:
                        rows[j["id"]] = cached_result(
                            dest / paths[j["id"]].name, j["target"]
                        )
                    except Exception as e:
                        rows[j["id"]] = exception(e)
            except (subprocess.SubprocessError, OSError) as e:
                for j in chunk:
                    rows[j["id"]] = exception(e)

    convert(panel, inputs)
    expanded = {}
    replay = []
    for j in panel:
        if not needs_shape(j["formula"]) or rows[j["id"]]["status"] != "ok":
            continue
        path = dest / inputs[j["id"]].name
        h, w = [cached_result(path, a).get("value") for a in shape_cells(j)]
        if not valid_shape(h, w):
            rows[j["id"]] = {
                "status": "unsupported",
                "value": None,
                "error_type": None,
                "detail": "Spill dimensions unavailable",
            }
        elif h * w > 1:
            fresh = tmp / ("array-" + path.name)
            fixture(fresh, j, (int(h), int(w)))
            expanded[j["id"]] = fresh
            replay.append(j)
    convert(replay, expanded)
    ver = (
        subprocess.run(
            [
                soffice,
                "-env:UserInstallation=" + profile.resolve().as_uri(),
                "--version",
            ],
            capture_output=True,
            timeout=15,
        )
        .stdout.decode(errors="replace")
        .strip()
    )
    return ver, rows


def python_replay(panel, inputs):
    import formulas
    import numpy as np
    import schedula
    from openpyxl.utils.cell import get_column_letter, range_boundaries
    from formulas.tokens.operand import XlError

    rows = {}
    for job in panel:
        ident = job["id"]
        # This library can eagerly allocate a whole Excel axis in memory.
        if re.search(r"\b[A-Z]{1,3}:[A-Z]{1,3}\b", job["formula"], re.I):
            rows[ident] = {
                "status": "resource_limit",
                "detail": "Whole-axis expansion excluded for formulas",
                "value": None,
                "error_type": None,
            }
            continue
        try:
            with contextlib.redirect_stderr(io.StringIO()):

                def calculate(path):
                    return formulas.ExcelModel().loads(str(path)).finish().calculate()

                def at(solution, address):
                    for k in solution:
                        if str(k).upper().endswith("'!" + address.upper()):
                            return solution[k].value
                    for k in solution:
                        if (
                            str(k).upper().split("'!")[-1].split(":")[0]
                            == address.upper()
                        ):
                            return solution[k].value
                    raise ValueError("Missing calculated cell " + address)

                calculated = calculate(inputs[ident])
                matrix = at(calculated, job["target"])
                if needs_shape(job["formula"]) and not isinstance(
                    matrix.flat[0], XlError
                ):
                    # The library clips an imported legacy array to its declared rectangle.
                    # Its own compiled parser exposes the natural result shape, using the
                    # same workbook's calculated cells as inputs. The anchor must agree.
                    fun = formulas.Parser().ast(job["formula"])[1].compile()
                    cells = {
                        str(k).upper().split("'!")[-1]: v.value.flat[0]
                        for k, v in calculated.items()
                        if re.fullmatch(
                            r"[A-Z]{1,3}[1-9]\d*", str(k).upper().split("'!")[-1]
                        )
                    }
                    args = []
                    for ref in fun.inputs:
                        a, b, c, d = range_boundaries(str(ref).replace("$", ""))
                        if None in (a, b, c, d) or (c - a + 1) * (d - b + 1) > 100000:
                            raise ValueError("Unbounded compiled operand")
                        args.append(
                            np.array(
                                [
                                    [
                                        cells.get(
                                            get_column_letter(x) + str(y),
                                            schedula.EMPTY,
                                        )
                                        for x in range(a, c + 1)
                                    ]
                                    for y in range(b, d + 1)
                                ],
                                dtype=object,
                            )
                        )
                    natural = np.atleast_2d(np.asarray(fun(*args), dtype=object))
                    if not natural.size or matrix.flat[0] != natural.flat[0]:
                        raise ValueError("Compiled result differs from the target cell")
                    matrix = natural
            errors = [v for v in matrix.flat if isinstance(v, XlError)]
            if errors:
                rows[ident] = err(str(errors[0]))
            else:
                value = (
                    [
                        [v.item() if isinstance(v, np.generic) else v for v in row]
                        for row in matrix
                    ]
                    if matrix.size != 1
                    else matrix.flat[0]
                )
                if isinstance(value, np.generic):
                    value = value.item()
                if value == -987654321.125:
                    raise ValueError("Unchanged fixture cache")
                rows[ident] = result(value)
        except Exception as e:
            rows[ident] = exception(e)
    return formulas.__version__, rows


def run(engine, full):
    panel = jobs(full)
    start = perf_counter()
    if engine == "excel":
        version, rows = excel_replay(panel)
    elif engine == "hf":
        version = "HyperFormula 3.5.0"
        rows = {
            j["id"]: execute_formula(j["table"], j["target"], j["formula"]).as_dict()
            for j in panel
        }
    else:
        with tempfile.TemporaryDirectory(
            prefix="lf-", ignore_cleanup_errors=True
        ) as tmp:
            tmp = Path(tmp)
            inputs = {}
            for i, j in enumerate(panel):
                path = tmp / f"book{i:04}.xlsx"
                fixture(path, j)
                inputs[j["id"]] = path
            if engine == "libreoffice":
                version, rows = libre_replay(panel, inputs, tmp)
            else:
                version, rows = python_replay(panel, inputs)
    records = []
    for j in panel:
        row = {k: v for k, v in j.items() if k != "table"}
        row["result"] = rows[j["id"]]
        if "expected" in j:
            exp = j["expected"]
            expected = err(exp["error"]) if isinstance(exp, dict) else result(exp)
            row["matches_control"] = agreement(row["result"], expected)
        records.append(row)
    save_json(
        FEASIBILITY / f"compare_{'full_' if full else ''}{engine}.json",
        dict(version=version, seconds=perf_counter() - start, rows=records),
    )
    print(
        engine,
        version,
        len(records),
        "controls",
        sum(r.get("matches_control", False) for r in records),
        flush=True,
    )


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "--engine", choices=["hf", "excel", "libreoffice", "formulas"], required=True
    )
    ap.add_argument(
        "--full", action="store_true", help="All 1236 FoRep formulas in release order"
    )
    args = ap.parse_args()
    run(args.engine, args.full)
