"""Dataset readers and loss-aware conversion to the small, typed worksheet interface."""

import json
import math
import re
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zipfile import ZipFile

from openpyxl import load_workbook
from openpyxl.formula.tokenizer import Tokenizer, TokenizerError
from openpyxl.utils.cell import coordinate_to_tuple, get_column_letter
from openpyxl.utils.datetime import CALENDAR_WINDOWS_1900, to_excel
from defusedxml.ElementTree import fromstring

ROOT = Path(__file__).resolve().parents[1]
RAW = ROOT / "data/raw"
CACHE = ROOT / "data/cache"
PROCESSED = ROOT / "data/processed"
BENCHMARKS = PROCESSED / "benchmarks"
FEASIBILITY = PROCESSED / "feasibility"
SFT_DATA = PROCESSED / "sft"
MAX_ROWS, MAX_COLS, MAX_CELLS = 10000, 512, 100000
MAX_RECTANGLE = 400000
NUMERIC = re.compile(r"[+-]?(?:0|[1-9]\d*)(?:\.\d+)?(?:[Ee][+-]?\d+)?\Z")
A1 = re.compile(r"[A-Za-z]{1,3}[1-9]\d{0,6}\Z")


class InputIssue(ValueError):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def read_json(path):
    return json.loads(path.read_bytes())


def save_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False) + "\n",
        encoding="utf-8",
    )


def excel_formula(text):
    if not isinstance(text, str) or not text.strip():
        raise InputIssue("invalid_formula", "Empty or non-text formula")
    text = text.strip()
    return text if text.startswith("=") else "=" + text


def function_calls(text):
    """Inventory only. The spreadsheet library supplies Excel tokenization."""
    try:
        tokens = Tokenizer(excel_formula(text)).items
        return [
            t.value[:-1].upper().removeprefix("_XLFN.").removeprefix("_XLWS.")
            for t in tokens
            if t.type == "FUNC" and t.subtype == "OPEN"
        ]
    except (TokenizerError, IndexError, ValueError):
        # Some intentionally broken formulas and newer syntax cannot be tokenized.
        # Scan names only, avoiding all double-quoted literals. Never used to evaluate.
        masked = re.sub(r'"(?:[^"]|"")*"', '""', str(text))
        return [
            name.upper()
            for name in re.findall(r"(?i)\b([a-z_][a-z0-9_.]*)\s*\(", masked)
        ]


def bounded_address(addr):
    if not isinstance(addr, str) or not A1.fullmatch(addr):
        raise InputIssue("load_error", f"Invalid A1 cell address: {addr!r}")
    row, col = coordinate_to_tuple(addr.upper())
    if row > MAX_ROWS or col > MAX_COLS:
        raise InputIssue("resource_limit", f"Address exceeds configured bounds: {addr}")
    return row, col


def scratch_cell(data):
    cells = next(iter(data["sheets"].values()))["cells"]
    coords = [bounded_address(a) for a in cells]
    row = max(100, max((r for r, _ in coords), default=0) + 2)
    col = max(26, max((c for _, c in coords), default=0) + 2)
    return get_column_letter(col) + str(row)


def forep_records():
    raw = read_json(RAW / "forep/FoRepBenchmarks.json")
    for index, r in enumerate(raw):
        yield dict(
            id=f"forep:{index}",
            index=index,
            table=r["data"],
            question=r["utterance"],
            bad=r["faulty_formula"],
            gold=r["correct_formula"],
            error=r["runtime_errors"][0],
            target=scratch_cell(r["data"]),
            target_source="scratch_outside_table",
        )


def nl_records(split):
    if split not in {"train", "valid", "test"}:
        raise ValueError(split)
    return read_json(RAW / f"nl2formula/dataset/{split}.json")


def nl_table(group):
    """Discard the coordinate gutter. Preserve case, headers and leading zero identifiers."""
    rows = group["Table"]
    names = rows[0][1:]
    if len(set(names)) != len(names) or any(
        n != get_column_letter(i) for i, n in enumerate(names, 1)
    ):
        raise InputIssue("load_error", "Invalid NL2Formula column coordinates")
    cells = {}
    for i, row in enumerate(rows[1:], 1):
        if row[0] != str(i) or len(row) != len(names) + 1:
            raise InputIssue(
                "load_error",
                "Non-rectangular NL2Formula table or invalid row coordinate",
            )
        for col, v in zip(names, row[1:]):
            if not isinstance(v, str):
                raise InputIssue("load_error", "Unexpected NL2Formula value type")
            if not v:
                continue
            is_number = (
                i != 1 and NUMERIC.fullmatch(v) and len(re.sub(r"[^0-9]", "", v)) <= 15
            )
            cells[f"{col}{i}"] = {"t": "n" if is_number else "s", "v": v}
    return {"sheets": {"Sheet1": {"cells": cells}}, "sheetNames": ["Sheet1"]}


def _xlsx_table(path):
    if path.suffix.lower() != ".xlsx":
        raise InputIssue(
            "unsupported_workbook", "Only non-macro OOXML .xlsx is supported"
        )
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
                    "externallink",
                    "connections.xml",
                    "querytables/",
                    "embeddings/",
                    "pivot",
                    "activex/",
                    "xl/tables/",
                )
            ):
                raise InputIssue(
                    "unsupported_workbook",
                    f"Active or non-cell workbook feature: {name}",
                )
            if name.endswith(".rels"):
                rels = fromstring(archive.read(entry))
                if any(e.get("TargetMode", "").lower() == "external" for e in rels):
                    raise InputIssue("blocked", "External workbook relationship")
        root = fromstring(archive.read("xl/workbook.xml"))
        if any(n.tag.rsplit("}", 1)[-1] == "definedName" for n in root.iter()):
            raise InputIssue(
                "unsupported_workbook", "Defined names require workbook semantics"
            )
        # Check real cell addresses as well as declared dimensions *before* materializing
        # cells. A false sheet dimension must not conceal data or inflate a dense grid.
        total = 0
        for entry in infos:
            if not re.fullmatch(r"xl/worksheets/[^/]+\.xml", entry.filename, re.I):
                continue
            rows, cols = 0, 0
            for el in fromstring(archive.read(entry)).iter():
                local = el.tag.rsplit("}", 1)[-1]
                if local == "mergeCell":
                    raise InputIssue("unsupported_workbook", "Merged cell layout")
                if local == "c":
                    row, col = bounded_address(el.get("r"))
                    rows, cols = max(rows, row), max(cols, col)
                    total += 1
            if rows * cols > MAX_RECTANGLE or total > MAX_CELLS:
                raise InputIssue(
                    "resource_limit", "Workbook grid exceeds evaluation bounds"
                )
    book = load_workbook(path, read_only=True, data_only=False, keep_links=False)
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
                    if t == "f" and not isinstance(v, str):
                        raise InputIssue(
                            "unsupported_workbook",
                            "Existing array/data-table formula metadata",
                        )
                    if isinstance(v, (date, datetime, time, timedelta)):
                        t, v = "n", to_excel(v, book.epoch)
                    cells[c.coordinate] = {"t": t, "v": v}
            data["sheets"][sheet.title] = {"cells": cells}
        return data
    finally:
        book.close()


def load_table(context):
    """Return fresh cell maps. Text and intentional error cells retain their types."""
    if isinstance(context, (Path, str)):
        context = _xlsx_table(Path(context))
    if not isinstance(context, dict) or not isinstance(context.get("sheets"), dict):
        raise InputIssue(
            "load_error", "Expected an .xlsx path or a FoRep-style sheets object"
        )
    sheets = context["sheets"]
    names = context.get("sheetNames", list(sheets))
    if (
        not names
        or len(names) > 32
        or len(names) != len(sheets)
        or set(names) != set(sheets)
    ):
        raise InputIssue("load_error", "Invalid sheet manifest")
    out = {}
    count = 0
    for name in names:
        if (
            not isinstance(name, str)
            or not name
            or len(name) > 31
            or any(c in name for c in r"[]:*?/\\")
        ):
            raise InputIssue("load_error", "Invalid worksheet name")
        if name.casefold() in {s.casefold() for s in out}:
            raise InputIssue("load_error", "Duplicate worksheet name")
        cells = sheets[name]["cells"]
        count += len(cells)
        if count > MAX_CELLS:
            raise InputIssue("resource_limit", "Too many cells")
        out[name] = {}
        high_row = high_col = 0
        for address, cell in cells.items():
            row, col = bounded_address(address)
            high_row, high_col = max(row, high_row), max(col, high_col)
            t, v = cell["t"], cell.get("v")
            if "f" in cell:
                t, v = "f", cell["f"]
            if t in ("z", "nan") or v is None:
                continue
            if t == "n":
                if str(v).lower() == "nan":
                    continue
                v = float(v)
                if not math.isfinite(v):
                    raise InputIssue("load_error", "Non-finite numeric cell")
            elif t == "d":
                v = to_excel(datetime.fromisoformat(str(v)))
                t = "n"
            elif t == "f":
                v = excel_formula(v)
            elif t == "b":
                if v not in (
                    True,
                    False,
                    1,
                    0,
                    "1",
                    "0",
                    "true",
                    "false",
                    "TRUE",
                    "FALSE",
                ):
                    raise InputIssue("load_error", "Unrecognized boolean")
                v = str(v).lower() in {"1", "true"}
            elif t in ("s", "str", "inlineStr", "e"):
                t = "e" if t == "e" else "s"
                v = str(v)
            else:
                raise InputIssue("unsupported_workbook", f"Unknown cell type {t}")
            out[name][address.upper()] = [t, v]
        if high_row * high_col > MAX_RECTANGLE:
            raise InputIssue("resource_limit", "Worksheet bounding box too large")
    return out


def strata(records, size, seed):
    """Equal allocation by label; leftover slots go in lexical label order."""
    import random

    groups = {}
    for r in records:
        groups.setdefault(r["error"], []).append(r)
    rng = random.Random(seed)
    for key in sorted(groups):
        rng.shuffle(groups[key])
    chosen = []
    while len(chosen) < size and any(groups.values()):
        for key in sorted(groups):
            if groups[key] and len(chosen) < size:
                chosen.append(groups[key].pop())
    return chosen
