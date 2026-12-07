"""Build a leak-free, multi-variant silent-error blind test set from NL2Formula test split.

Every selected case:
1. Comes strictly from NL2Formula `test` with zero table SHA-256 overlap with `train` or `valid`.
2. Uses a unique source table (1 case per table) and passes lexical intent-formula alignment checks.
3. Injects one of four silent errors (`silent_aggregate`, `silent_condition`, `silent_range`, `silent_column`).
4. Includes original table + 2 distinct counterfactual variant tables where:
   - Both `gold` and `bad` execute with `status == "ok"` (truly silent, zero Excel errors) on all 3 tables.
   - `gold` produces at least 2 distinct values across the 3 tables (defeating hardcoded constant answers).
   - At least one variant produces `gold != bad` (executable counterexample, including original-table coincidences).
5. Optionally cross-verifies every (table x formula) execution in local desktop Excel (`--excel`).
"""

from __future__ import annotations

import argparse
from collections import Counter
import copy
import json
import math
import random
import re
from pathlib import Path

from evaluation.metrics import agreement, same_value
from evaluation.score_predictions import measure
from scripts.inspect_dataset import fingerprint
from src.dataset_loader import (
    BENCHMARKS,
    NUMERIC,
    excel_formula,
    function_calls,
    load_table,
    nl_records,
    nl_table,
    save_json,
    scratch_cell,
)
from src.formula_executor import FormulaExecutorPool

SEED = 20261126
ALLOWED_FUNCS = {
    "FILTER",
    "SUM",
    "AVERAGE",
    "MIN",
    "MAX",
    "SUMIFS",
    "MAXIFS",
    "MINIFS",
    "AVERAGEIFS",
}

HIGH_CUES = re.compile(
    r"\b(highest|largest|most|maximum|max|greatest|oldest|longest|biggest|latest)\b", re.I
)
LOW_CUES = re.compile(
    r"\b(lowest|smallest|least|minimum|min|fewest|shortest|youngest|earliest)\b", re.I
)
SUM_CUES = re.compile(r"\b(total|sum|combined|altogether)\b", re.I)
AVG_CUES = re.compile(r"\b(average|mean)\b", re.I)
GT_CUES = re.compile(
    r"\b(more than|greater than|higher than|above|over|after|larger than|exceed|older than|longer than|bigger than|at least)\b",
    re.I,
)
LT_CUES = re.compile(
    r"\b(less than|smaller than|lower than|below|under|before|fewer than|younger than|shorter than|at most)\b",
    re.I,
)
STOPWORDS = {
    "the",
    "of",
    "in",
    "for",
    "to",
    "and",
    "or",
    "a",
    "an",
    "is",
    "are",
    "was",
    "were",
    "with",
    "that",
    "this",
    "what",
    "which",
    "when",
    "where",
    "how",
    "many",
    "much",
    "number",
    "value",
    "by",
    "on",
    "at",
    "from",
    "has",
    "have",
    "had",
    "be",
    "been",
    "it",
    "its",
    "all",
    "total",
    "sum",
    "average",
    "mean",
    "max",
    "min",
    "highest",
    "lowest",
    "most",
    "least",
    "largest",
    "smallest",
}

# Patterns matching single-condition and plain numeric aggregate formulas from NL2Formula.
RE_AGG_FILTER_SINGLE = re.compile(
    r"^=(SUM|AVERAGE|MAX|MIN)\(FILTER\(([A-Z]+)2:([A-Z]+)(\d+),\s*\(?([A-Z]+)2:([A-Z]+)(\d+)\s*(=|<>|>=|<=|>|<)\s*(\"[^\"]+\"|[+-]?\d+(?:\.\d+)?)\)?\)\)$",
    re.I,
)
RE_IFS_SINGLE = re.compile(
    r"^=(SUMIFS|MAXIFS|MINIFS|AVERAGEIFS)\(([A-Z]+)2:([A-Z]+)(\d+),\s*([A-Z]+)2:([A-Z]+)(\d+),\s*\"([^\"]+)\"\)$",
    re.I,
)
RE_AGG_PLAIN = re.compile(r"^=(SUM|AVERAGE|MAX|MIN)\(([A-Z]+)2:([A-Z]+)(\d+)\)$", re.I)
RE_RANGE = re.compile(r"([A-Z]+)2:([A-Z]+)(\d+)")


def _words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", text.lower()) if len(w) >= 2 and w not in STOPWORDS}


def _header_matches_question(header: str, question: str) -> bool:
    hw = _words(header)
    if not hw:
        return False
    qw = _words(question)
    if hw & qw:
        return True
    # Allow simple singular/plural stem overlap (e.g. point/points, goal/goals).
    q_stems = {w.rstrip("s") for w in qw}
    h_stems = {w.rstrip("s") for w in hw}
    return bool(h_stems & q_stems)


def _is_scalar_number(res: dict) -> bool:
    return (
        res.get("status") == "ok"
        and isinstance(res.get("value"), (int, float))
        and not isinstance(res.get("value"), bool)
        and math.isfinite(res["value"])
    )


def _parse_num(raw) -> float | None:
    s = str(raw).strip()
    if not NUMERIC.fullmatch(s):
        return None
    v = float(s)
    return v if math.isfinite(v) else None


def _perturb_number(raw, step_idx: int) -> int | float:
    s = str(raw).strip()
    v = float(s)
    is_int = "." not in s and "e" not in s.lower()
    if is_int:
        iv = int(round(v))
        delta = max(1, int(round(abs(iv) * (0.12 if step_idx == 1 else 0.25))))
        if delta == 0:
            delta = step_idx
        return iv + delta if step_idx == 1 else iv + delta + 3
    # Float perturbation preserving modest precision.
    dec = len(s.split(".")[1]) if "." in s else 2
    delta = round(max(0.5, abs(v) * (0.15 if step_idx == 1 else 0.3)), min(dec, 4))
    return round(v + delta, min(dec, 4))


def _col_info(ctx: dict) -> tuple[list[str], int, dict[str, str], dict[str, list[int]]]:
    cells = ctx["sheets"]["Sheet1"]["cells"]
    cols_set = set()
    max_row = 1
    for addr in cells:
        m = re.fullmatch(r"([A-Z]+)(\d+)", addr)
        if m:
            cols_set.add(m.group(1))
            max_row = max(max_row, int(m.group(2)))
    cols = sorted(cols_set, key=lambda c: (len(c), c))
    headers = {c: str(cells.get(f"{c}1", {}).get("v", "")) for c in cols}
    numeric_rows: dict[str, list[int]] = {}
    for c in cols:
        rows = [
            r
            for r in range(2, max_row + 1)
            if f"{c}{r}" in cells and cells[f"{c}{r}"]["t"] == "n" and _parse_num(cells[f"{c}{r}"]["v"]) is not None
        ]
        numeric_rows[c] = rows
    return cols, max_row, headers, numeric_rows


def _apply_edits(ctx: dict, edits: dict[str, tuple[str, object]]) -> dict:
    out = copy.deepcopy(ctx)
    cells = out["sheets"]["Sheet1"]["cells"]
    for addr, (kind, val) in edits.items():
        cells[addr] = {"t": kind, "v": val}
    return out


def _matches_cond(cell: dict | None, op: str, lit_raw: str) -> bool:
    if not cell:
        return False
    is_str_lit = lit_raw.startswith('"') and lit_raw.endswith('"')
    if is_str_lit:
        target = lit_raw[1:-1].casefold()
        actual = str(cell["v"]).casefold()
        if op == "=":
            return actual == target
        if op == "<>":
            return actual != target
        return False
    tnum = _parse_num(lit_raw)
    cnum = _parse_num(cell["v"]) if cell["t"] == "n" else None
    if tnum is None or cnum is None:
        return False
    if op == "=":
        return math.isclose(cnum, tnum, rel_tol=1e-9, abs_tol=1e-9)
    if op == "<>":
        return not math.isclose(cnum, tnum, rel_tol=1e-9, abs_tol=1e-9)
    if op == ">":
        return cnum > tnum
    if op == "<":
        return cnum < tnum
    if op == ">=":
        return cnum >= tnum
    if op == "<=":
        return cnum <= tnum
    return False


def _intent_matches_agg(agg: str, question: str) -> bool:
    a = agg.upper().replace("IFS", "")
    if a == "MAX":
        return bool(HIGH_CUES.search(question)) and not bool(LOW_CUES.search(question))
    if a == "MIN":
        return bool(LOW_CUES.search(question)) and not bool(HIGH_CUES.search(question))
    if a == "SUM":
        return bool(SUM_CUES.search(question)) and not bool(
            AVG_CUES.search(question) or HIGH_CUES.search(question) or LOW_CUES.search(question)
        )
    if a == "AVERAGE":
        return bool(AVG_CUES.search(question)) and not bool(
            SUM_CUES.search(question) or HIGH_CUES.search(question) or LOW_CUES.search(question)
        )
    return False


def _intent_matches_cond(op: str, lit_raw: str, question: str) -> bool:
    ql = question.lower()
    if op in (">", ">="):
        if not GT_CUES.search(question) or LT_CUES.search(question):
            return False
    elif op in ("<", "<="):
        if not LT_CUES.search(question) or GT_CUES.search(question):
            return False
    # Check literal appears in question.
    token = lit_raw[1:-1].strip() if lit_raw.startswith('"') else lit_raw.strip()
    if not token:
        return False
    if token.lower() in ql:
        return True
    # Also accept integer spelling if float literal ends with .0
    if token.endswith(".0") and token[:-2] in ql:
        return True
    return False


def _parse_formula(formula: str) -> dict | None:
    m = RE_AGG_FILTER_SINGLE.fullmatch(formula)
    if m:
        agg, tc1, tc2, tr, cc1, cc2, cr, op, lit = m.groups()
        if tc1 != tc2 or cc1 != cc2 or tr != cr:
            return None
        return dict(
            kind="agg_filter",
            agg=agg.upper(),
            target_col=tc1.upper(),
            cond_col=cc1.upper(),
            end_row=int(tr),
            op=op,
            lit=lit,
        )
    m = RE_IFS_SINGLE.fullmatch(formula)
    if m:
        agg, tc1, tc2, tr, cc1, cc2, cr, crit = m.groups()
        if tc1 != tc2 or cc1 != cc2 or tr != cr:
            return None
        # Parse operator prefix in *IFS criterion like ">10" or exact match "Richmond".
        cm = re.match(r"^(<>|>=|<=|>|<|=)(.+)$", crit)
        if cm:
            op, rest = cm.groups()
            lit = rest if _parse_num(rest) is not None else f'"{rest}"'
        else:
            op = "="
            lit = crit if _parse_num(crit) is not None else f'"{crit}"'
        return dict(
            kind="ifs",
            agg=agg.upper(),
            target_col=tc1.upper(),
            cond_col=cc1.upper(),
            end_row=int(tr),
            op=op,
            lit=lit,
            raw_crit=crit,
        )
    m = RE_AGG_PLAIN.fullmatch(formula)
    if m:
        agg, tc1, tc2, tr = m.groups()
        if tc1 != tc2:
            return None
        return dict(
            kind="agg_plain",
            agg=agg.upper(),
            target_col=tc1.upper(),
            cond_col=None,
            end_row=int(tr),
            op=None,
            lit=None,
        )
    return None


def _verify_candidate(pool: FormulaExecutorPool, ctx: dict, target: str, gold: str, bad: str, variants: list[dict]):
    tables = [ctx, *variants]
    digests = set()
    gold_vals = []
    bad_vals = []
    for tbl in tables:
        d = fingerprint(load_table(tbl))
        if d in digests:
            return None
        digests.add(d)
        gr = pool.execute(tbl, target, gold).as_dict()
        br = pool.execute(tbl, target, bad).as_dict()
        if not (_is_scalar_number(gr) and _is_scalar_number(br)):
            return None
        gold_vals.append(gr["value"])
        bad_vals.append(br["value"])
    # Anti-hardcoding: gold value must change on at least one variant.
    if all(same_value(gold_vals[0], v) for v in gold_vals[1:]):
        return None
    # Executable counterexample: at least one variant must separate gold and bad.
    variant_diverges = any(
        not same_value(gold_vals[i], bad_vals[i]) for i in range(1, len(tables))
    )
    if not variant_diverges:
        return None
    orig_coincides = same_value(gold_vals[0], bad_vals[0])
    return dict(
        orig_coincides=orig_coincides,
        gold_values=gold_vals,
        bad_values=bad_vals,
    )


def _try_silent_aggregate(pool, ctx, target, question, gold, info, rng):
    agg = info["agg"]
    if not _intent_matches_agg(agg, question):
        return None
    swaps = {
        "MAX": "MIN",
        "MIN": "MAX",
        "MAXIFS": "MINIFS",
        "MINIFS": "MAXIFS",
        "SUM": "AVERAGE",
        "AVERAGE": "SUM",
        "SUMIFS": "AVERAGEIFS",
        "AVERAGEIFS": "SUMIFS",
    }
    if agg not in swaps:
        return None
    bad = "=" + swaps[agg] + gold[1 + len(agg) :]
    cells = ctx["sheets"]["Sheet1"]["cells"]
    tc, end_row = info["target_col"], info["end_row"]

    if info["cond_col"] is not None:
        cc, op, lit = info["cond_col"], info["op"], info["lit"]
        matched = [
            r
            for r in range(2, end_row + 1)
            if _matches_cond(cells.get(f"{cc}{r}"), op, lit)
            and f"{tc}{r}" in cells
            and cells[f"{tc}{r}"]["t"] == "n"
        ]
        unmatched = [
            r
            for r in range(2, end_row + 1)
            if not _matches_cond(cells.get(f"{cc}{r}"), op, lit)
            and f"{tc}{r}" in cells
            and cells[f"{tc}{r}"]["t"] == "n"
        ]
        if not matched:
            return None
        if len(matched) == 1 and op == "=" and len(unmatched) >= 2:
            # Coincidence trap: make another row match in Variant 1 & Variant 2 with distinct values!
            m_row = matched[0]
            m_val = _parse_num(cells[f"{tc}{m_row}"]["v"])
            is_str_lit = lit.startswith('"')
            cond_kind = "s" if is_str_lit else "n"
            cond_val = lit[1:-1] if is_str_lit else (_parse_num(lit) if "." in lit else int(float(lit)))
            cand_u = [r for r in unmatched if _parse_num(cells[f"{tc}{r}"]["v"]) != m_val]
            if len(cand_u) < 2:
                return None
            r1, r2 = cand_u[0], cand_u[1]
            # Ensure gold actually changes on Variant 1 vs original (e.g., if MAX, ensure r1's target > m_val).
            v1_target = _perturb_number(cells[f"{tc}{m_row}"]["v"], 1)
            v2_target = _perturb_number(cells[f"{tc}{m_row}"]["v"], 2)
            # If MIN, make variant 1's added row smaller than m_val if positive allows; otherwise perturb m_row too.
            edits1 = {f"{cc}{r1}": (cond_kind, cond_val), f"{tc}{r1}": ("n", v1_target)}
            edits2 = {f"{cc}{r2}": (cond_kind, cond_val), f"{tc}{m_row}": ("n", v2_target)}
            variants = [_apply_edits(ctx, edits1), _apply_edits(ctx, edits2)]
            ver = _verify_candidate(pool, ctx, target, gold, bad, variants)
            if ver:
                return bad, variants, [edits1, edits2], ver
        # Multi-match or inequality case: perturb matched target values cleanly.
        r1 = matched[0]
        r2 = matched[-1]
        edits1 = {f"{tc}{r1}": ("n", _perturb_number(cells[f"{tc}{r1}"]["v"], 1))}
        edits2 = {f"{tc}{r2}": ("n", _perturb_number(cells[f"{tc}{r2}"]["v"], 2))}
        variants = [_apply_edits(ctx, edits1), _apply_edits(ctx, edits2)]
        ver = _verify_candidate(pool, ctx, target, gold, bad, variants)
        if ver:
            return bad, variants, [edits1, edits2], ver
    else:
        num_rows = [
            r for r in range(2, end_row + 1) if f"{tc}{r}" in cells and cells[f"{tc}{r}"]["t"] == "n"
        ]
        if len(num_rows) < 2:
            return None
        r1, r2 = num_rows[0], num_rows[-1]
        edits1 = {f"{tc}{r1}": ("n", _perturb_number(cells[f"{tc}{r1}"]["v"], 1))}
        edits2 = {f"{tc}{r2}": ("n", _perturb_number(cells[f"{tc}{r2}"]["v"], 2))}
        variants = [_apply_edits(ctx, edits1), _apply_edits(ctx, edits2)]
        ver = _verify_candidate(pool, ctx, target, gold, bad, variants)
        if ver:
            return bad, variants, [edits1, edits2], ver
    return None


def _try_silent_condition(pool, ctx, target, question, gold, info, rng):
    if info["cond_col"] is None:
        return None
    if not _intent_matches_agg(info["agg"], question):
        return None
    op, lit, cc, tc, end_row = info["op"], info["lit"], info["cond_col"], info["target_col"], info["end_row"]
    if not _intent_matches_cond(op, lit, question):
        return None
    cells = ctx["sheets"]["Sheet1"]["cells"]
    bad = None
    if op in (">", "<", ">=", "<="):
        flip = {">": "<", "<": ">", ">=": "<=", "<=": ">="}[op]
        if info["kind"] == "agg_filter":
            bad = re.sub(
                rf"({cc}2:{cc}{end_row}\s*){re.escape(op)}(\s*{re.escape(lit)})",
                rf"\g<1>{flip}\g<2>",
                gold,
                count=1,
            )
        elif info["kind"] == "ifs":
            old_crit = f'"{info["raw_crit"]}"'
            new_crit = f'"{flip}{info["raw_crit"][len(op):]}"'
            if gold.count(old_crit) == 1:
                bad = gold.replace(old_crit, new_crit, 1)
    elif op == "=":
        # Swap equality literal to another distinct real value from the same condition column.
        is_str_lit = lit.startswith('"')
        orig_val = lit[1:-1] if is_str_lit else lit
        others = []
        for r in range(2, end_row + 1):
            c = cells.get(f"{cc}{r}")
            if not c:
                continue
            if is_str_lit and c["t"] == "s":
                cand = str(c["v"])
                if cand.casefold() != orig_val.casefold() and '"' not in cand and cand.strip():
                    others.append(cand)
            elif (not is_str_lit) and c["t"] == "n" and _parse_num(c["v"]) is not None:
                if not math.isclose(_parse_num(c["v"]), _parse_num(orig_val), rel_tol=1e-9, abs_tol=1e-9):
                    others.append(str(c["v"]).strip())
        if not others:
            return None
        alt = rng.choice(sorted(set(others)))
        if info["kind"] == "agg_filter":
            alt_lit = f'"{alt}"' if is_str_lit else alt
            old_piece = f"{op}{lit}"
            # Handle optional whitespace around '='
            m = re.search(rf"{cc}2:{cc}{end_row}\s*=\s*{re.escape(lit)}", gold)
            if m:
                bad = gold[: m.start()] + f"{cc}2:{cc}{end_row}={alt_lit}" + gold[m.end() :]
        elif info["kind"] == "ifs":
            old_crit = f'"{info["raw_crit"]}"'
            new_crit = f'"{alt}"'
            if gold.count(old_crit) == 1:
                bad = gold.replace(old_crit, new_crit, 1)
    if not bad or bad == gold:
        return None

    matched = [
        r
        for r in range(2, end_row + 1)
        if _matches_cond(cells.get(f"{cc}{r}"), op, lit)
        and f"{tc}{r}" in cells
        and cells[f"{tc}{r}"]["t"] == "n"
    ]
    if not matched:
        return None
    r1 = matched[0]
    r2 = matched[-1]
    edits1 = {f"{tc}{r1}": ("n", _perturb_number(cells[f"{tc}{r1}"]["v"], 1))}
    edits2 = {f"{tc}{r2}": ("n", _perturb_number(cells[f"{tc}{r2}"]["v"], 2))}
    variants = [_apply_edits(ctx, edits1), _apply_edits(ctx, edits2)]
    ver = _verify_candidate(pool, ctx, target, gold, bad, variants)
    if ver:
        return bad, variants, [edits1, edits2], ver
    return None


def _try_silent_range(pool, ctx, target, question, gold, info, rng):
    end_row = info["end_row"]
    if end_row < 5:
        return None
    if not _intent_matches_agg(info["agg"], question):
        return None
    tc = info["target_col"]
    cells = ctx["sheets"]["Sheet1"]["cells"]
    if info["cond_col"] is not None:
        cc, op, lit = info["cond_col"], info["op"], info["lit"]
        if not _intent_matches_cond(op, lit, question):
            return None
        # Mode A (Coincidence boundary truncation): drop row 2 or last row from BOTH target and cond ranges!
        bounds = [(2, 3, end_row), (end_row, 2, end_row - 1)]
        rng.shuffle(bounds)
        for drop_row, new_start, new_end in bounds:
            # Replace every X2:X<end_row> with X<new_start>:X<new_end>
            bad = RE_RANGE.sub(lambda m: f"{m.group(1)}{new_start}:{m.group(2)}{new_end}", gold)
            if bad == gold:
                continue
            if f"{tc}{drop_row}" not in cells or cells[f"{tc}{drop_row}"]["t"] != "n":
                continue
            if op == "=":
                is_str_lit = lit.startswith('"')
                cond_kind = "s" if is_str_lit else "n"
                cond_val = lit[1:-1] if is_str_lit else (_parse_num(lit) if "." in lit else int(float(lit)))
                # Make the dropped boundary row match in Variant 1 & Variant 2 with distinct values!
                v1_t = _perturb_number(cells[f"{tc}{drop_row}"]["v"], 1)
                v2_t = _perturb_number(cells[f"{tc}{drop_row}"]["v"], 2)
                edits1 = {f"{cc}{drop_row}": (cond_kind, cond_val), f"{tc}{drop_row}": ("n", v1_t)}
                edits2 = {f"{cc}{drop_row}": (cond_kind, cond_val), f"{tc}{drop_row}": ("n", v2_t)}
                variants = [_apply_edits(ctx, edits1), _apply_edits(ctx, edits2)]
                ver = _verify_candidate(pool, ctx, target, gold, bad, variants)
                if ver:
                    return bad, variants, [edits1, edits2], ver
        # Mode B: off-by-one shift on target range only in FILTER (same height: 3:(N+1))
        if info["kind"] == "agg_filter":
            old_t = f"{tc}2:{tc}{end_row}"
            new_t = f"{tc}3:{tc}{end_row + 1}"
            bad = gold.replace(old_t, new_t, 1)
            matched = [
                r
                for r in range(2, end_row + 1)
                if _matches_cond(cells.get(f"{cc}{r}"), op, lit)
                and f"{tc}{r}" in cells
                and cells[f"{tc}{r}"]["t"] == "n"
            ]
            if matched and bad != gold:
                r1 = matched[0]
                edits1 = {f"{tc}{r1}": ("n", _perturb_number(cells[f"{tc}{r1}"]["v"], 1))}
                edits2 = {f"{tc}{r1}": ("n", _perturb_number(cells[f"{tc}{r1}"]["v"], 2))}
                variants = [_apply_edits(ctx, edits1), _apply_edits(ctx, edits2)]
                ver = _verify_candidate(pool, ctx, target, gold, bad, variants)
                if ver:
                    return bad, variants, [edits1, edits2], ver
    else:
        # Plain aggregate: truncate row 2 or last row.
        if not _intent_matches_agg(info["agg"], question):
            return None
        for drop_row, new_start, new_end in [(2, 3, end_row), (end_row, 2, end_row - 1)]:
            bad = f"={info['agg']}({tc}{new_start}:{tc}{new_end})"
            if f"{tc}{drop_row}" not in cells or cells[f"{tc}{drop_row}"]["t"] != "n":
                continue
            edits1 = {f"{tc}{drop_row}": ("n", _perturb_number(cells[f"{tc}{drop_row}"]["v"], 1))}
            edits2 = {f"{tc}{drop_row}": ("n", _perturb_number(cells[f"{tc}{drop_row}"]["v"], 2))}
            variants = [_apply_edits(ctx, edits1), _apply_edits(ctx, edits2)]
            ver = _verify_candidate(pool, ctx, target, gold, bad, variants)
            if ver:
                return bad, variants, [edits1, edits2], ver
    return None


def _try_silent_column(pool, ctx, target, question, gold, info, rng):
    cols, max_row, headers, numeric_rows = _col_info(ctx)
    tc, end_row = info["target_col"], info["end_row"]
    if not _intent_matches_agg(info["agg"], question):
        return None
    if not _header_matches_question(headers.get(tc, ""), question):
        return None
    if info["cond_col"] is not None and not _intent_matches_cond(info["op"], info["lit"], question):
        return None
    # Pick a distinct adjacent numeric column with a clearly different header.
    idx = cols.index(tc)
    candidates = []
    for offset in (-1, 1, -2, 2):
        ni = idx + offset
        if 0 <= ni < len(cols):
            nc = cols[ni]
            if nc == info["cond_col"]:
                continue
            if len(numeric_rows.get(nc, [])) >= max(3, (end_row - 1) // 2):
                if headers.get(nc, "").casefold() != headers.get(tc, "").casefold():
                    candidates.append(nc)
    if not candidates:
        return None
    alt_col = candidates[0]
    old_t = f"{tc}2:{tc}{end_row}"
    new_t = f"{alt_col}2:{alt_col}{end_row}"
    if gold.count(old_t) != 1:
        return None
    bad = gold.replace(old_t, new_t, 1)
    cells = ctx["sheets"]["Sheet1"]["cells"]
    if info["cond_col"] is not None:
        cc, op, lit = info["cond_col"], info["op"], info["lit"]
        matched = [
            r
            for r in range(2, end_row + 1)
            if _matches_cond(cells.get(f"{cc}{r}"), op, lit)
            and f"{tc}{r}" in cells
            and cells[f"{tc}{r}"]["t"] == "n"
        ]
    else:
        matched = numeric_rows[tc]
    if not matched:
        return None
    r1, r2 = matched[0], matched[-1]
    edits1 = {f"{tc}{r1}": ("n", _perturb_number(cells[f"{tc}{r1}"]["v"], 1))}
    edits2 = {f"{tc}{r2}": ("n", _perturb_number(cells[f"{tc}{r2}"]["v"], 2))}
    variants = [_apply_edits(ctx, edits1), _apply_edits(ctx, edits2)]
    ver = _verify_candidate(pool, ctx, target, gold, bad, variants)
    if ver:
        return bad, variants, [edits1, edits2], ver
    return None


def build_benchmark(per_class: int = 30, seed: int = SEED, use_excel: bool = False):
    rng = random.Random(seed)
    excluded_hashes = {fingerprint(g["Table"]) for g in nl_records("train")} | {
        fingerprint(g["Table"]) for g in nl_records("valid")
    }
    test_groups = nl_records("test")

    # Collect eligible (table_idx, q_idx) candidates from unseen test tables with compact dimensions.
    pool_candidates = []
    for i, g in enumerate(test_groups):
        thash = fingerprint(g["Table"])
        if thash in excluded_hashes:
            continue
        rows = len(g["Table"]) - 1  # excl coordinate row
        cols = len(g["Table"][0]) - 1
        if not (4 <= rows <= 22 and 3 <= cols <= 10):
            continue
        for j, q in enumerate(g["t5Formulas"]):
            gold = excel_formula(q["Formula2"])
            calls = set(function_calls(gold))
            if not calls or not (calls <= ALLOWED_FUNCS):
                continue
            info = _parse_formula(gold)
            if info is None or info["end_row"] != rows:
                continue
            pool_candidates.append((i, j, thash, gold, q["Question"], info))

    rng.shuffle(pool_candidates)
    print(f"Eligible compact unseen test candidates: {len(pool_candidates)}")

    builders = [
        ("silent_aggregate", _try_silent_aggregate),
        ("silent_condition", _try_silent_condition),
        ("silent_range", _try_silent_range),
        ("silent_column", _try_silent_column),
    ]

    selected_by_class: dict[str, list[dict]] = {name: [] for name, _ in builders}
    used_tables: set[str] = set()

    # Over-collect slightly if Excel audit is requested so we can trim cleanly to exact per_class.
    target_collect = per_class + (5 if use_excel else 0)

    with FormulaExecutorPool(workers=4) as pool:
        # First pass: prioritize coincidence traps for silent_aggregate and silent_range!
        for pass_idx in (0, 1):
            for i, j, thash, gold, question, info in pool_candidates:
                if thash in used_tables:
                    continue
                if all(len(v) >= target_collect for v in selected_by_class.values()):
                    break
                # Pick class order preferring least-filled buckets.
                order = sorted(
                    builders, key=lambda b: len(selected_by_class[b[0]])
                )
                ctx = None
                for label, fn in order:
                    if len(selected_by_class[label]) >= target_collect:
                        continue
                    if pass_idx == 0 and label not in ("silent_aggregate", "silent_range"):
                        continue
                    if ctx is None:
                        try:
                            ctx = nl_table(test_groups[i])
                            target = scratch_cell(ctx)
                        except Exception:
                            break
                    res = fn(pool, ctx, target, question, gold, info, rng)
                    if res is None:
                        continue
                    bad, variants, raw_edits, ver = res
                    if pass_idx == 0 and not ver["orig_coincides"]:
                        continue
                    # Store JSON-serializable edit summaries.
                    edit_records = [
                        {addr: val for addr, (_, val) in ed.items()} for ed in raw_edits
                    ]
                    case = dict(
                        id=f"silent:test:{i}:{j}",
                        question=question,
                        error=label,
                        target=target,
                        target_source="scratch_outside_table",
                        table=ctx,
                        gold=gold,
                        bad=bad,
                        variants=variants,
                        variant_edits=edit_records,
                        orig_coincides=ver["orig_coincides"],
                        gold_values=ver["gold_values"],
                        bad_values=ver["bad_values"],
                        source_split="test",
                        source_table=test_groups[i]["TableName"],
                        source_table_sha256=thash,
                    )
                    selected_by_class[label].append(case)
                    used_tables.add(thash)
                    break

    for label, rows in selected_by_class.items():
        coinc = sum(r["orig_coincides"] for r in rows)
        print(f"  collected {label}: {len(rows)} (orig_coincides={coinc})")

    all_candidates = [c for label, _ in builders for c in selected_by_class[label]]
    excel_audit = None

    if use_excel:
        from evaluation.compare_engines import excel_replay

        jobs = [
            dict(
                id=f"{c['id']}:{ix}:{role}",
                target=c["target"],
                table=tbl,
                formula=c[role],
            )
            for c in all_candidates
            for ix, tbl in enumerate([c["table"], *c["variants"]])
            for role in ("gold", "bad")
        ]
        print(f"Running Desktop Excel cross-check on {len(jobs)} executions...")
        version, excel_res = excel_replay(jobs)
        verified_by_class = {name: [] for name, _ in builders}
        audit_rows = []
        disagreements = 0
        for c in all_candidates:
            ok_all = True
            for ix in range(3):
                for role, vals_key in [("gold", "gold_values"), ("bad", "bad_values")]:
                    jid = f"{c['id']}:{ix}:{role}"
                    er = excel_res[jid]
                    hr = {"status": "ok", "value": c[vals_key][ix], "error_type": None}
                    ag = agreement(er, hr)
                    if not ag:
                        ok_all = False
                        disagreements += 1
                    audit_rows.append(
                        dict(id=jid, hf_value=c[vals_key][ix], excel=er, agrees=ag)
                    )
            if ok_all and len(verified_by_class[c["error"]]) < per_class:
                verified_by_class[c["error"]].append(c)
        final_cases = [c for label, _ in builders for c in verified_by_class[label]]
        kept_ids = {c["id"] for c in final_cases}
        kept_audit = [r for r in audit_rows if r["id"].rsplit(":", 2)[0] in kept_ids]
        excel_audit = {
            "engine": version,
            "total_checked_executions": len(audit_rows),
            "candidate_disagreements": disagreements,
            "final_cases": len(final_cases),
            "final_executions": len(kept_audit),
            "final_agreed": sum(r["agrees"] for r in kept_audit),
            "rows": kept_audit,
        }
        print(
            f"Desktop Excel audit ({version}): final {excel_audit['final_agreed']}/{excel_audit['final_executions']} agreed"
        )
    else:
        final_cases = [
            c for label, _ in builders for c in selected_by_class[label][:per_class]
        ]

    # Verify with the official scorer that faulty formulas get 0% multi-test accuracy!
    faulty_preds = [dict(id=c["id"], formula=c["bad"]) for c in final_cases]
    faulty_scores = measure(final_cases, faulty_preds, workers=4)
    print("Faulty-formula self-check metrics:")
    print(json.dumps(faulty_scores["metrics"], indent=2))
    assert faulty_scores["metrics"]["execution_success_rate"]["rate"] == 1.0
    assert faulty_scores["metrics"]["multi_test_execution_accuracy"]["n"] == 0

    out_jsonl = BENCHMARKS / "silent_blind_test.jsonl"
    out_jsonl.parent.mkdir(parents=True, exist_ok=True)
    out_jsonl.write_text(
        "".join(json.dumps(c, ensure_ascii=False) + "\n" for c in final_cases),
        encoding="utf-8",
    )
    manifest = {
        "seed": seed,
        "source_split": "test",
        "zero_overlap_with": ["train", "valid"],
        "total_cases": len(final_cases),
        "per_error": dict(Counter(c["error"] for c in final_cases)),
        "orig_coincides_total": sum(c["orig_coincides"] for c in final_cases),
        "orig_coincides_by_error": {
            label: sum(c["orig_coincides"] for c in final_cases if c["error"] == label)
            for label, _ in builders
        },
        "faulty_baseline_metrics": faulty_scores["metrics"],
        "excel_verified": bool(use_excel),
        "cases": [
            {
                k: c[k]
                for k in (
                    "id",
                    "error",
                    "question",
                    "target",
                    "gold",
                    "bad",
                    "variant_edits",
                    "orig_coincides",
                    "gold_values",
                    "bad_values",
                    "source_table",
                    "source_table_sha256",
                )
            }
            for c in final_cases
        ],
    }
    save_json(BENCHMARKS / "silent_blind_manifest.json", manifest)
    if excel_audit is not None:
        save_json(BENCHMARKS / "silent_blind_excel_audit.json", excel_audit)
    print(f"Saved {len(final_cases)} cases to {out_jsonl}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--per-class", type=int, default=30)
    ap.add_argument("--seed", type=int, default=SEED)
    ap.add_argument("--excel", action="store_true", help="Cross-verify all executions in local desktop Excel.")
    args = ap.parse_args()
    build_benchmark(per_class=args.per_class, seed=args.seed, use_excel=args.excel)
