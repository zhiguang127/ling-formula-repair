"""Build leak-free, 100%-HyperFormula-verified SFT train & valid datasets (50/50 Symmetric Plan B).

Zero-leakage partitioning:
  - Train (1,800 cases, 1 unique source table per case): NL2Formula `train` unseen compact tables.
  - Valid (180 cases, exact 1/10 mirror, 1 unique source table per case): NL2Formula `valid` unseen compact tables.
  - Strictly zero SHA-256 overlap across train, valid, NL2Formula test, silent_blind_test, and FoRepBench.

50% / 50% Symmetric Composition:
  1. 50% Three-Teacher Ensemble (`qwen4-max`, `qwen3.7-plus`, `deepseek-flash`, exact 1/3 each):
     - Train: 900 cases (300 per teacher) = 810 explicit runtime errors (#N/A 250, #VALUE! 200,
       #DIV/0! 200, #NAME? 100, #REF! 60) + 90 general no-error negatives.
     - Valid: 90 cases (30 per teacher) = 81 explicit runtime errors (#N/A 25, #VALUE! 20,
       #DIV/0! 20, #NAME? 10, #REF! 6) + 9 general no-error negatives.
     - 100% verified by `FormulaExecutorPool`. Programmatic explicit generators are retained
       ONLY as emergency fallback if a hard bucket remains short after all teacher retry rounds.
  2. 50% NL2Formula Real-Question Exact Counterfactuals:
     - Train: 900 cases = 810 silent logic errors (silent_range 280, silent_column 220,
       silent_condition 180, silent_aggregate 130) + 90 native no-error negatives.
     - Valid: 90 cases = 81 silent logic errors (28, 22, 18, 13) + 9 native no-error negatives.
     - 100% verified on original table + 2 semantic variant tables (`FormulaExecutorPool`).
"""

from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
import copy
import json
import math
from pathlib import Path
import random
import re
import threading
import time

from openpyxl.utils.cell import coordinate_to_tuple

from evaluation.metrics import same_value
from scripts.build_silent_benchmark import (
    ALLOWED_FUNCS,
    RE_RANGE,
    _apply_edits,
    _col_info,
    _intent_matches_agg,
    _intent_matches_cond,
    _is_scalar_number,
    _matches_cond,
    _parse_formula,
    _parse_num,
    _perturb_number,
    _try_silent_aggregate,
    _try_silent_column,
    _try_silent_condition,
    _verify_candidate,
)
from scripts.inspect_dataset import fingerprint
from src.dataset_loader import (
    BENCHMARKS,
    CACHE,
    SFT_DATA,
    excel_formula,
    forep_records,
    function_calls,
    load_table,
    nl_records,
    nl_table,
    save_json,
    scratch_cell,
)
from src.formula_executor import FormulaExecutorPool
from src.prompts import build_messages, serialize_table
from src.teacher_client import TeacherSpec, chat_json, load_default_teachers

SEED = 20261127
A1_REF_RE = re.compile(r"\$?[A-Z]{1,2}\$?[1-9]\d*", re.I)
FALLBACK_TEXT_RE = re.compile(r"\b(not\s*found|no\s*match|missing|unknown|error|invalid|n/a|none)\b|未找到|无匹配|不存在|缺失", re.I)
BLANK_CUE_RE = re.compile(r"\b(blank|empty|nothing)\b|\"\"|留空|空字符串|空白|空值|显示空|返回空", re.I)
# v2: explicit "return 0" cue. `div0_zero` must carry it; "unspecified" subtypes must carry neither cue.
ZERO_CUE_RE = re.compile(
    r"\b(return|returns|show|display|output|give|put|use|treat\s+it\s+as|default\s+to)\s+(a\s+)?(0|zero)\b"
    r"|\b(as|with)\s+(0|zero)\s+(instead|if|when)\b|\b(0|zero)\s+instead\b"
    r"|返回\s*0|显示\s*0|显示为\s*0|记为\s*0|填\s*0|用\s*0\s*代替|返回零|显示零|结果为\s*0|结果是\s*0",
    re.I,
)
# v2: guard wrapped around the divisor only (e.g. =B2/IFERROR(B3,0), =A2/IF(B3=0,1,B3)) — always rejected.
GUARD_ON_DENOM_RE = re.compile(r"/\s*\(?\s*(IFERROR|IFNA|IF)\s*\(", re.I)
GUARD_RE_ANY = re.compile(r"\b(IFERROR|IFNA|IF)\s*\(", re.I)
GUARD_FUNCS = {"IF", "IFERROR", "IFNA"}
# v3: reject verbose v2 boilerplate in na_missing_key_unspecified so questions stay short & direct.
NA_VERBOSE_BOILERPLATE_RE = re.compile(
    r"breaks\s+(my|the|everything|all|downstream)|cope(\s+gracefully)?\s+with"
    r"|aren['’]t\s+in\s+the\s+(list|table|schedule|data)"
    r"|not\s+in\s+the\s+(list|table|schedule|data)",
    re.I,
)
LOOKUP_FUNC_RE = re.compile(r"\b(VLOOKUP|HLOOKUP|XLOOKUP|INDEX|MATCH)\s*\(", re.I)
CJK_RE = re.compile(r"[\u4e00-\u9fff]")


def _divisions_guarded(formula: str) -> bool:
    """True iff the formula has >=1 '/' and every '/' sits inside an IF/IFERROR/IFNA call.

    Rejects divisor-only guards such as `=B2/IFERROR(B3,0)` where the division itself is unprotected.
    """
    stack: list[str] = []
    in_str = False
    saw_div = False
    i, n = 0, len(formula)
    while i < n:
        ch = formula[i]
        if ch == '"':
            in_str = not in_str
        elif not in_str:
            if ch == "(":
                j = i
                while j > 0 and (formula[j - 1].isalnum() or formula[j - 1] in "._"):
                    j -= 1
                stack.append(formula[j:i].upper())
            elif ch == ")":
                if stack:
                    stack.pop()
            elif ch == "/":
                saw_div = True
                if not any(name in GUARD_FUNCS for name in stack):
                    return False
        i += 1
    return saw_div


def _lookup_key_near_miss(bad: str, ctx: dict, threshold: float = 0.8) -> bool:
    """True if the VLOOKUP/MATCH key in `bad` is a near-miss of an existing table string (typo case)."""
    import difflib

    m = re.search(r"(?:VLOOKUP|XLOOKUP|MATCH)\(\s*\"([^\"]+)\"", bad, re.I)
    key = None
    cells = next(iter(ctx["sheets"].values()))["cells"]
    if m:
        key = m.group(1)
    else:
        m = re.search(r"(?:VLOOKUP|XLOOKUP|MATCH)\(\s*\$?([A-Z]{1,2})\$?(\d+)", bad, re.I)
        if m:
            cell = cells.get(f"{m.group(1).upper()}{m.group(2)}")
            key = str(cell.get("v")) if cell else None
    if not key:
        return False
    k = key.strip().casefold()
    for c in cells.values():
        if c.get("t") != "s":
            continue
        v = str(c.get("v", "")).strip().casefold()
        if v and v != k and difflib.SequenceMatcher(None, k, v).ratio() >= threshold:
            return True
        if v and (k in v or v in k) and min(len(k), len(v)) >= 3 and v != k:
            return True
    return False

TEACHER_ORDER = ("qwen4-max", "qwen3.7-plus", "deepseek-flash")
TEACHER_CATEGORIES = ("#N/A", "#VALUE!", "#DIV/0!", "#NAME?", "#REF!", "no_error")

# Exact per-(teacher, category) matrices guaranteeing 300/300/300 (train) and 30/30/30 (valid).
TRAIN_TEACHER_MATRIX: dict[str, dict[str, int]] = {
    "qwen4-max": {"#N/A": 84, "#VALUE!": 66, "#DIV/0!": 67, "#NAME?": 33, "#REF!": 20, "no_error": 30},
    "qwen3.7-plus": {"#N/A": 83, "#VALUE!": 67, "#DIV/0!": 67, "#NAME?": 33, "#REF!": 20, "no_error": 30},
    "deepseek-flash": {"#N/A": 83, "#VALUE!": 67, "#DIV/0!": 66, "#NAME?": 34, "#REF!": 20, "no_error": 30},
}

# Option 1 bilingual slice: exact 20% Chinese (60 per teacher = 180 train; 6 per teacher = 18 valid).
TRAIN_TEACHER_ZH_MATRIX: dict[str, dict[str, int]] = {
    "qwen4-max": {"#N/A": 17, "#VALUE!": 13, "#DIV/0!": 14, "#NAME?": 6, "#REF!": 4, "no_error": 6},
    "qwen3.7-plus": {"#N/A": 17, "#VALUE!": 13, "#DIV/0!": 13, "#NAME?": 7, "#REF!": 4, "no_error": 6},
    "deepseek-flash": {"#N/A": 16, "#VALUE!": 14, "#DIV/0!": 13, "#NAME?": 7, "#REF!": 4, "no_error": 6},
}

VALID_TEACHER_MATRIX: dict[str, dict[str, int]] = {
    "qwen4-max": {"#N/A": 9, "#VALUE!": 6, "#DIV/0!": 7, "#NAME?": 3, "#REF!": 2, "no_error": 3},
    "qwen3.7-plus": {"#N/A": 8, "#VALUE!": 7, "#DIV/0!": 7, "#NAME?": 3, "#REF!": 2, "no_error": 3},
    "deepseek-flash": {"#N/A": 8, "#VALUE!": 7, "#DIV/0!": 6, "#NAME?": 4, "#REF!": 2, "no_error": 3},
}

VALID_TEACHER_ZH_MATRIX: dict[str, dict[str, int]] = {
    "qwen4-max": {"#N/A": 2, "#VALUE!": 1, "#DIV/0!": 1, "#NAME?": 1, "#REF!": 0, "no_error": 1},
    "qwen3.7-plus": {"#N/A": 1, "#VALUE!": 2, "#DIV/0!": 1, "#NAME?": 0, "#REF!": 1, "no_error": 1},
    "deepseek-flash": {"#N/A": 1, "#VALUE!": 1, "#DIV/0!": 2, "#NAME?": 1, "#REF!": 0, "no_error": 1},
}

DRY_RUN_TEACHER_MATRIX: dict[str, dict[str, int]] = {
    "qwen4-max": {"#N/A": 1, "#VALUE!": 1, "#DIV/0!": 1, "#NAME?": 1, "#REF!": 1, "no_error": 1},
    "qwen3.7-plus": {"#N/A": 1, "#VALUE!": 1, "#DIV/0!": 1, "#NAME?": 1, "#REF!": 1, "no_error": 1},
    "deepseek-flash": {"#N/A": 1, "#VALUE!": 1, "#DIV/0!": 1, "#NAME?": 1, "#REF!": 1, "no_error": 1},
}

DRY_RUN_ZH_TEACHER_MATRIX: dict[str, dict[str, int]] = {
    "qwen4-max": {"#N/A": 1, "#VALUE!": 1, "#DIV/0!": 0, "#NAME?": 0, "#REF!": 0, "no_error": 0},
    "qwen3.7-plus": {"#N/A": 0, "#VALUE!": 0, "#DIV/0!": 1, "#NAME?": 1, "#REF!": 0, "no_error": 0},
    "deepseek-flash": {"#N/A": 0, "#VALUE!": 0, "#DIV/0!": 0, "#NAME?": 0, "#REF!": 1, "no_error": 1},
}

# Option 1 bilingual slice on NL2Formula Track 2: 15% translated to natural Chinese (135 train / 14 valid).
TRAIN_NL_ZH_QUOTAS = {
    "silent_range": 42,
    "silent_column": 33,
    "silent_condition": 27,
    "silent_aggregate": 19,
    "no_error": 14,
}

VALID_NL_ZH_QUOTAS = {
    "silent_range": 4,
    "silent_column": 4,
    "silent_condition": 3,
    "silent_aggregate": 2,
    "no_error": 1,
}

DRY_RUN_NL_ZH_QUOTAS = {
    "silent_range": 1,
    "silent_column": 1,
    "silent_condition": 1,
    "silent_aggregate": 1,
    "no_error": 0,
}

TRAIN_NL_QUOTAS = {
    "silent_range": 280,
    "silent_column": 220,
    "silent_condition": 180,
    "silent_aggregate": 130,
    "no_error_nl": 90,
}

VALID_NL_QUOTAS = {
    "silent_range": 28,
    "silent_column": 22,
    "silent_condition": 18,
    "silent_aggregate": 13,
    "no_error_nl": 9,
}

DRY_RUN_NL_QUOTAS = {
    "silent_range": 4,
    "silent_column": 2,
    "silent_condition": 2,
    "silent_aggregate": 2,
    "no_error_nl": 2,
}


# ---------------------------------------------------------------------------
# Leakage-free source pool loading
# ---------------------------------------------------------------------------

def load_disjoint_pools(seed: int = SEED):
    """Return disjoint (train_pool, valid_pool, test_raw_hashes, protected_norm_hashes)."""
    tr_raw = nl_records("train")
    va_raw = nl_records("valid")
    te_raw = nl_records("test")

    test_raw_hashes = {fingerprint(g["Table"]) for g in te_raw}
    valid_raw_hashes = {fingerprint(g["Table"]) for g in va_raw}
    train_raw_hashes = {fingerprint(g["Table"]) for g in tr_raw}

    protected_norm_hashes = {fingerprint(load_table(r["table"])) for r in forep_records()}
    blind_path = BENCHMARKS / "silent_blind_test.jsonl"
    if blind_path.exists():
        for ln in blind_path.read_text(encoding="utf-8").splitlines():
            if ln.strip():
                obj = json.loads(ln)
                protected_norm_hashes.add(fingerprint(load_table(obj["table"])))
                if obj.get("source_table_sha256"):
                    test_raw_hashes.add(obj["source_table_sha256"])

    def _filter_split(groups, excluded_raw: set[str], split_name: str):
        seen_raw: set[str] = set()
        out = []
        for idx, g in enumerate(groups):
            rh = fingerprint(g["Table"])
            if rh in excluded_raw or rh in seen_raw:
                continue
            rows = len(g["Table"]) - 1
            cols = len(g["Table"][0]) - 1
            if not (4 <= rows <= 22 and 3 <= cols <= 10):
                continue
            try:
                ctx = nl_table(g)
                nh = fingerprint(load_table(ctx))
            except Exception:
                continue
            if nh in protected_norm_hashes:
                continue
            seen_raw.add(rh)
            out.append(
                dict(
                    split=split_name,
                    group_idx=idx,
                    table_name=g["TableName"],
                    raw_hash=rh,
                    norm_hash=nh,
                    rows=rows,
                    cols=cols,
                    ctx=ctx,
                    formulas=g["t5Formulas"],
                )
            )
        return out

    train_pool = _filter_split(tr_raw, valid_raw_hashes | test_raw_hashes, "train")
    valid_pool = _filter_split(va_raw, train_raw_hashes | test_raw_hashes, "valid")

    rng = random.Random(seed)
    rng.shuffle(train_pool)
    rng.shuffle(valid_pool)
    return train_pool, valid_pool, test_raw_hashes, protected_norm_hashes


# ---------------------------------------------------------------------------
# Track 2 (50%): NL2Formula Real-Question Silent Errors + 3-Table Native No-Error
# ---------------------------------------------------------------------------

def _try_silent_range_subtype(pool, ctx, target, question, gold, info, subtype: str, rng):
    end_row = info["end_row"]
    if end_row < 5:
        return None
    if not _intent_matches_agg(info["agg"], question):
        return None
    tc = info["target_col"]
    cells = ctx["sheets"]["Sheet1"]["cells"]

    if subtype == "filter_shift":
        if info["kind"] != "agg_filter" or info["cond_col"] is None:
            return None
        cc, op, lit = info["cond_col"], info["op"], info["lit"]
        if not _intent_matches_cond(op, lit, question):
            return None
        old_t = f"{tc}2:{tc}{end_row}"
        new_t = f"{tc}3:{tc}{end_row + 1}"
        bad = gold.replace(old_t, new_t, 1)
        if bad == gold:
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
        edits1 = {f"{tc}{r1}": ("n", _perturb_number(cells[f"{tc}{r1}"]["v"], 1))}
        edits2 = {f"{tc}{r1}": ("n", _perturb_number(cells[f"{tc}{r1}"]["v"], 2))}
        variants = [_apply_edits(ctx, edits1), _apply_edits(ctx, edits2)]
        ver = _verify_candidate(pool, ctx, target, gold, bad, variants)
        if ver:
            return bad, variants, [edits1, edits2], ver
        return None

    if subtype == "head_trunc":
        drop_rows, new_start, new_end = [2], 3, end_row
    elif subtype == "tail_trunc":
        drop_rows, new_start, new_end = [end_row], 2, end_row - 1
    elif subtype == "both_trunc":
        if end_row < 6:
            return None
        drop_rows, new_start, new_end = [2, end_row], 3, end_row - 1
    else:
        return None

    bad = RE_RANGE.sub(lambda m: f"{m.group(1)}{new_start}:{m.group(2)}{new_end}", gold)
    if bad == gold:
        return None

    if info["cond_col"] is not None:
        cc, op, lit = info["cond_col"], info["op"], info["lit"]
        if not _intent_matches_cond(op, lit, question):
            return None
        drop_row = drop_rows[0]
        if f"{tc}{drop_row}" not in cells or cells[f"{tc}{drop_row}"]["t"] != "n":
            return None
        if op == "=":
            is_str_lit = lit.startswith('"')
            cond_kind = "s" if is_str_lit else "n"
            cond_val = lit[1:-1] if is_str_lit else (_parse_num(lit) if "." in lit else int(float(lit)))
            v1_t = _perturb_number(cells[f"{tc}{drop_row}"]["v"], 1)
            v2_t = _perturb_number(cells[f"{tc}{drop_row}"]["v"], 2)
            edits1 = {f"{cc}{drop_row}": (cond_kind, cond_val), f"{tc}{drop_row}": ("n", v1_t)}
            drop_r2 = drop_rows[-1]
            if f"{tc}{drop_r2}" in cells and cells[f"{tc}{drop_r2}"]["t"] == "n":
                edits2 = {
                    f"{cc}{drop_r2}": (cond_kind, cond_val),
                    f"{tc}{drop_r2}": ("n", _perturb_number(cells[f"{tc}{drop_r2}"]["v"], 2)),
                }
            else:
                edits2 = {f"{cc}{drop_row}": (cond_kind, cond_val), f"{tc}{drop_row}": ("n", v2_t)}
            variants = [_apply_edits(ctx, edits1), _apply_edits(ctx, edits2)]
            ver = _verify_candidate(pool, ctx, target, gold, bad, variants)
            if ver:
                return bad, variants, [edits1, edits2], ver
        else:
            tnum = _parse_num(lit)
            if tnum is None:
                return None
            m_val = tnum + 10 if op in (">", ">=") else tnum - 10
            if "." not in lit:
                m_val = int(round(m_val))
            v1_t = _perturb_number(cells[f"{tc}{drop_row}"]["v"], 1)
            v2_t = _perturb_number(cells[f"{tc}{drop_row}"]["v"], 2)
            edits1 = {f"{cc}{drop_row}": ("n", m_val), f"{tc}{drop_row}": ("n", v1_t)}
            edits2 = {f"{cc}{drop_row}": ("n", m_val), f"{tc}{drop_row}": ("n", v2_t)}
            variants = [_apply_edits(ctx, edits1), _apply_edits(ctx, edits2)]
            ver = _verify_candidate(pool, ctx, target, gold, bad, variants)
            if ver:
                return bad, variants, [edits1, edits2], ver
    else:
        drop_row = drop_rows[0]
        if f"{tc}{drop_row}" not in cells or cells[f"{tc}{drop_row}"]["t"] != "n":
            return None
        edits1 = {f"{tc}{drop_row}": ("n", _perturb_number(cells[f"{tc}{drop_row}"]["v"], 1))}
        r2 = drop_rows[-1]
        if f"{tc}{r2}" in cells and cells[f"{tc}{r2}"]["t"] == "n":
            edits2 = {f"{tc}{r2}": ("n", _perturb_number(cells[f"{tc}{r2}"]["v"], 2))}
        else:
            edits2 = {f"{tc}{drop_row}": ("n", _perturb_number(cells[f"{tc}{drop_row}"]["v"], 2))}
        variants = [_apply_edits(ctx, edits1), _apply_edits(ctx, edits2)]
        ver = _verify_candidate(pool, ctx, target, gold, bad, variants)
        if ver:
            return bad, variants, [edits1, edits2], ver
    return None


def collect_silent_cases(
    pool: FormulaExecutorPool,
    items: list[dict],
    nl_quotas: dict[str, int],
    used: set[str],
    rng: random.Random,
) -> list[dict]:
    """Collect 3-table-verified silent logic error cases using real NL2Formula questions."""
    targets = {
        "silent_range": nl_quotas.get("silent_range", 0),
        "silent_column": nl_quotas.get("silent_column", 0),
        "silent_condition": nl_quotas.get("silent_condition", 0),
        "silent_aggregate": nl_quotas.get("silent_aggregate", 0),
    }
    if sum(targets.values()) == 0:
        return []

    sr_total = targets["silent_range"]
    sr_sub_targets = {
        "head_trunc": int(round(sr_total * 0.35)),
        "tail_trunc": int(round(sr_total * 0.35)),
        "both_trunc": int(round(sr_total * 0.15)),
        "filter_shift": sr_total - int(round(sr_total * 0.35)) * 2 - int(round(sr_total * 0.15)),
    }
    sr_sub_counts = Counter()

    sc_total = targets["silent_condition"]
    sc_sub_targets = {"op_flip": sc_total // 2, "lit_swap": sc_total - sc_total // 2}
    sc_sub_counts = Counter()

    candidates = []
    for it in items:
        if it["raw_hash"] in used:
            continue
        for j, q in enumerate(it["formulas"]):
            gold = excel_formula(q["Formula2"])
            cs = set(function_calls(gold))
            if not cs or not (cs <= ALLOWED_FUNCS):
                continue
            info = _parse_formula(gold)
            if info is None or info["end_row"] != it["rows"]:
                continue
            candidates.append((it, j, gold, q["Question"], info))
    rng.shuffle(candidates)

    collected: dict[str, list[dict]] = {k: [] for k in targets}
    for pass_idx in (0, 1, 2):
        for it, j, gold, question, info in candidates:
            if it["raw_hash"] in used:
                continue
            if all(len(collected[k]) >= targets[k] for k in targets):
                break
            order = sorted(targets.keys(), key=lambda k: len(collected[k]) / max(1, targets[k]))
            ctx = it["ctx"]
            target_cell = scratch_cell(ctx)

            for label in order:
                if len(collected[label]) >= targets[label]:
                    continue
                if pass_idx == 0 and label not in ("silent_range", "silent_aggregate"):
                    continue

                subtype = label
                res = None
                if label == "silent_range":
                    sub_order = sorted(
                        sr_sub_targets.keys(),
                        key=lambda s: sr_sub_counts[s] / max(1, sr_sub_targets[s]),
                    )
                    for st in sub_order:
                        if pass_idx < 2 and sr_sub_counts[st] >= sr_sub_targets[st]:
                            continue
                        if pass_idx == 0 and st == "filter_shift":
                            continue
                        res = _try_silent_range_subtype(pool, ctx, target_cell, question, gold, info, st, rng)
                        if res is not None:
                            if pass_idx == 0 and not res[3]["orig_coincides"]:
                                res = None
                                continue
                            subtype = f"silent_range:{st}"
                            sr_sub_counts[st] += 1
                            break
                elif label == "silent_column":
                    res = _try_silent_column(pool, ctx, target_cell, question, gold, info, rng)
                    subtype = "silent_column:adjacent"
                elif label == "silent_condition":
                    cond_st = "op_flip" if info["op"] in (">", "<", ">=", "<=") else "lit_swap"
                    if pass_idx < 2 and sc_sub_counts[cond_st] >= sc_sub_targets[cond_st]:
                        continue
                    res = _try_silent_condition(pool, ctx, target_cell, question, gold, info, rng)
                    if res is not None:
                        subtype = f"silent_condition:{cond_st}"
                        sc_sub_counts[cond_st] += 1
                elif label == "silent_aggregate":
                    res = _try_silent_aggregate(pool, ctx, target_cell, question, gold, info, rng)
                    if res is not None and pass_idx == 0 and not res[3]["orig_coincides"]:
                        res = None
                    if res is not None:
                        subtype = f"silent_aggregate:{info['agg'].lower()}"

                if res is None:
                    continue
                bad, variants, _, ver = res
                case = dict(
                    id=f"sft:{it['split']}:{label}:{it['group_idx']}:{j}",
                    split=it["split"],
                    question=question,
                    error=label,
                    subtype=subtype,
                    source="nl2formula_silent",
                    teacher=None,
                    target=target_cell,
                    target_source="scratch_outside_table",
                    table=ctx,
                    gold=gold,
                    bad=bad,
                    variants=variants,
                    orig_coincides=ver["orig_coincides"],
                    gold_values=ver["gold_values"],
                    bad_values=ver["bad_values"],
                    source_table=it["table_name"],
                    source_table_sha256=it["raw_hash"],
                )
                collected[label].append(case)
                used.add(it["raw_hash"])
                break

    out = [c for k in targets for c in collected[k]]
    print(
        f"[{items[0]['split'] if items else '?'}] NL2Formula silent collected:",
        {k: len(v) for k, v in collected.items()},
        "range_subtypes:",
        dict(sr_sub_counts),
        "cond_subtypes:",
        dict(sc_sub_counts),
    )
    return out


def collect_native_no_error(
    pool: FormulaExecutorPool,
    items: list[dict],
    nl_quotas: dict[str, int],
    used: set[str],
) -> list[dict]:
    """Collect native NL2Formula no-error negatives verified on original + 2 variant tables."""
    target_n = nl_quotas.get("no_error_nl", 0)
    if target_n <= 0:
        return []
    out = []
    for it in items:
        if len(out) >= target_n:
            break
        if it["raw_hash"] in used:
            continue
        ctx = it["ctx"]
        cells = ctx["sheets"]["Sheet1"]["cells"]
        target_cell = scratch_cell(ctx)
        for j, q in enumerate(it["formulas"]):
            gold = excel_formula(q["Formula2"])
            cs = set(function_calls(gold))
            if not cs or not (cs <= ALLOWED_FUNCS):
                continue
            info = _parse_formula(gold)
            if info is None or info["end_row"] != it["rows"]:
                continue
            if not _intent_matches_agg(info["agg"], q["Question"]):
                continue
            if info["cond_col"] is not None and not _intent_matches_cond(info["op"], info["lit"], q["Question"]):
                continue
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
            else:
                matched = [
                    r for r in range(2, end_row + 1)
                    if f"{tc}{r}" in cells and cells[f"{tc}{r}"]["t"] == "n"
                ]
            if not matched:
                continue
            r1, r2 = matched[0], matched[-1]
            edits1 = {f"{tc}{r1}": ("n", _perturb_number(cells[f"{tc}{r1}"]["v"], 1))}
            edits2 = {f"{tc}{r2}": ("n", _perturb_number(cells[f"{tc}{r2}"]["v"], 2))}
            variants = [_apply_edits(ctx, edits1), _apply_edits(ctx, edits2)]
            tables = [ctx, *variants]
            digests = {fingerprint(load_table(t)) for t in tables}
            if len(digests) != 3:
                continue
            vals = []
            ok = True
            for tbl in tables:
                res = pool.execute(tbl, target_cell, gold).as_dict()
                if not _is_scalar_number(res):
                    ok = False
                    break
                vals.append(res["value"])
            if not ok or all(same_value(vals[0], v) for v in vals[1:]):
                continue
            out.append(
                dict(
                    id=f"sft:{it['split']}:no_error_nl:{it['group_idx']}:{j}",
                    split=it["split"],
                    question=q["Question"],
                    error="no_error",
                    subtype=f"no_error_nl:{info['kind']}",
                    source="nl2formula_no_error",
                    teacher=None,
                    target=target_cell,
                    target_source="scratch_outside_table",
                    table=ctx,
                    gold=gold,
                    bad=gold,
                    variants=variants,
                    gold_values=vals,
                    gold_value=vals[0],
                    source_table=it["table_name"],
                    source_table_sha256=it["raw_hash"],
                )
            )
            used.add(it["raw_hash"])
            break
    print(f"[{items[0]['split'] if items else '?'}] NL2Formula native no-error (3-table verified) collected: {len(out)}/{target_n}")
    return out


# ---------------------------------------------------------------------------
# Track 1 (50%): 3-Teacher Ensemble Explicit Runtime Errors + General No-Error
# ---------------------------------------------------------------------------

TEACHER_SYSTEM = (
    "You are creating ultra-clean, executable Excel formula repair training examples from a real spreadsheet table. "
    "Return ONLY a single valid JSON object with keys: "
    '"cell_edits" (object, optional 0-2 edits to existing data cells row>=2, e.g. {"B3": {"t": "n", "v": 0}} or {"C2": {"t": "s", "v": "TBD"}}), '
    '"question" (natural conversational English describing what the user wants to calculate; NEVER include "=", formula syntax, "Z100", or leak the corrected formula), '
    '"bad" (Excel formula starting with "=" that triggers the EXACT requested Excel runtime error on the edited table), '
    '"gold" (the minimal, clean corrected Excel formula starting with "=" that accurately solves the user request without error). '
    "QUALITY RULES: "
    "1) Only apply numeric aggregations or arithmetic (SUM, AVERAGE, COUNT, SUMIF, *, /, +, -) to columns containing pure unformatted numbers (NEVER comma-formatted strings like '65,639' or [text] cells, unless specifically editing a cell for value_text_number). "
    "2) Every formula must reference real table cells (never trivial constants like =1/0 or hardcoded answers). "
    "3) Keep repairs minimal and idiomatic: do NOT over-rewrite a simple row formula into SUMPRODUCT or wrap broken logic in lazy IFERROR(..., \"\"). "
    "4) Use ONLY standard Excel functions supported by HyperFormula (SUM, AVERAGE, MIN, MAX, COUNT, COUNTA, COUNTIF, SUMIF, SUMIFS, AVERAGEIF, AVERAGEIFS, MAXIFS, MINIFS, SUMPRODUCT, VLOOKUP, INDEX, MATCH, IF, IFERROR, IFNA, ISNUMBER, VALUE, AND, OR, ROUND, ABS, FILTER). "
    "Do NOT use XLOOKUP, LET, LAMBDA, CHOOSECOLS, or volatile functions (TODAY, NOW, RAND)."
)

TEACHER_NO_ERROR_SYSTEM = (
    "You are creating ultra-clean, executable Excel formula examples where the user's current formula is ALREADY 100% CORRECT. "
    "Return ONLY a single valid JSON object with keys: "
    '"question" (natural conversational English describing the calculation request; NEVER include "=" or formula syntax), '
    '"formula" (a clean, already-correct Excel formula starting with "=" using SUMIF, COUNTIF, AVERAGEIF, SUMIFS, IF, SUMPRODUCT, ROUND, row-level arithmetic, or occasional VLOOKUP/INDEX-MATCH on the given table). '
    "QUALITY RULES: "
    "1) Prefer diverse formulas (conditional aggregates, IF logic, SUMPRODUCT, row arithmetic); only occasionally use VLOOKUP/INDEX-MATCH. "
    "2) Any lookup (VLOOKUP / INDEX+MATCH) MUST match an ACTUAL existing entry in the table and return a real table value (NEVER construct a deliberate miss returning 'Not Found' or 'No match'). "
    "3) Only apply numeric aggregations/arithmetic to pure unformatted numeric columns (never comma-formatted strings like '65,639') and ensure the formula returns a real non-zero result. "
    "4) Use ONLY standard Excel functions supported by HyperFormula. Do NOT use XLOOKUP, LET, LAMBDA, or volatile functions."
)

SUBTYPE_BRIEFS = {
    ("#N/A", "na_wrong_key"): (
        "Create a #N/A case where `bad` uses VLOOKUP (or INDEX/MATCH) with a misspelled or slightly wrong lookup key string, "
        "while `question` clearly asks for an EXISTING item from the table. `gold` fixes the lookup key to match the table verbatim (returning the real table value, NOT blank)."
    ),
    ("#N/A", "na_wrong_start_col"): (
        "Create a #N/A case where the lookup key lives in column B or later (NOT column A), and `bad` uses VLOOKUP starting at column A (e.g. A2:E10, wrong leftmost lookup column), causing #N/A. "
        "`gold` fixes the VLOOKUP table range to start at the actual key column (e.g. B2:E10 or C2:E10) and adjusts the column index accordingly to return the real value."
    ),
    ("#N/A", "na_iferror_fallback"): (
        "Create a #N/A case where the user asks to look up an item that does NOT exist in the table AND explicitly asks to return blank / empty string if not found. "
        "`bad` is a bare VLOOKUP returning #N/A; `gold` wraps it with IFERROR(..., \"\") (or IFNA(..., \"\")) so it returns empty string \"\" cleanly."
    ),
    ("#N/A", "na_missing_key_unspecified"): (
        "Create a #N/A case where `bad` is a bare VLOOKUP or INDEX/MATCH (mix both!) whose lookup key is genuinely ABSENT from the table "
        "(a clearly different item, NOT a typo, abbreviation or near-miss of any existing value). "
        "`question` must be SHORT and DIRECT (1 concise sentence, <=140 chars): either simply ask to look up that item "
        "(e.g. 'Find the salary for David.' or 'Look up the score for Grapes.') or briefly note the error "
        "(e.g. 'My formula to look up Grapes returns #N/A, please fix it.'). "
        "Do NOT write long explanations like 'breaks the sheet', 'cope gracefully', or 'for items not in the list', "
        "and do NOT mention blank, empty, quotes, 0, or any replacement value. "
        "`gold` keeps the lookup EXACTLY as written in `bad` and only wraps it with IFERROR: =IFERROR(<bad body>, \"\"), returning \"\"."
    ),
    ("#VALUE!", "value_str_literal"): (
        "Create a #VALUE! case on a single row (or small pure-numeric slice) where `bad` illegally adds/concatenates a string literal like + \"abc\" or + \"units\" to a numeric expression (e.g. =B2*C2+\"abc\"). "
        "`gold` performs a MINIMAL local repair removing only the invalid text literal (e.g. =B2*C2), returning a non-zero number without rewriting into SUMPRODUCT or IFERROR."
    ),
    ("#VALUE!", "value_text_number"): (
        "Use `cell_edits` on 1 existing numeric cell (row>=2) to turn it into a non-numeric text note like \"TBD\" or \"45 units\" (t='s'), "
        "and make sure the formula combines it with ANOTHER pure numeric cell (e.g. =B3+C3 or =B3+VALUE(C3)) so `gold` uses "
        "+IFERROR(VALUE(...),0) on that ONE text operand, cleanly matching the user request. Never put IFERROR around a divisor."
    ),
    ("#VALUE!", "value_text_number_isnumber"): (
        "Use `cell_edits` on 1 existing numeric cell (row>=2) to turn it into a non-numeric text note like \"TBD\" or \"pending\" (t='s'), "
        "and make sure `bad` combines it arithmetically with ANOTHER pure numeric cell (e.g. =B3+C3 or =B3*C3). "
        "`gold` must NOT use IFERROR; it uses IF(ISNUMBER(C3),C3,0) or N(C3) for the text operand (e.g. =B3+IF(ISNUMBER(C3),C3,0) or =B3+N(C3))."
    ),
    ("#VALUE!", "value_wrong_text_cell"): (
        "Create a #VALUE! case where `bad` accidentally references a text cell (e.g. a row-1 header or a text-column cell) inside numeric arithmetic (*, +, -, /) instead of the intended pure numeric cell. "
        "`gold` minimally replaces only that wrong cell reference with the correct pure numeric cell, returning a real non-zero number."
    ),
    ("#DIV/0!", "div0_zero"): (
        "Use `cell_edits` on 1 existing numeric cell (row>=2) to set it to 0 (t='n', v=0). "
        "`bad` divides another real table cell or range (e.g. =C3/B3 or =(C3-B3)/B3 or =SUM(C2:C5)/B3) by that zero cell, causing #DIV/0!. "
        "`question` asks for the ratio/rate and EXPLICITLY says to return / show 0 if the denominator is zero. "
        "`gold` protects the WHOLE division: =IF(denom=0, 0, num/denom) or =IFERROR(num/denom, 0), returning numeric 0. "
        "Never wrap only the divisor (e.g. =C3/IFERROR(B3,0) is WRONG)."
    ),
    ("#DIV/0!", "div0_blank"): (
        "Use `cell_edits` on 1 existing numeric cell (row>=2) to set it to 0 (t='n', v=0). "
        "`bad` divides another real table cell or range by that zero cell, causing #DIV/0!. "
        "`question` asks for the ratio/rate and EXPLICITLY asks to display blank / empty string if the denominator is zero. "
        "`gold` protects the WHOLE division: =IF(denom=0, \"\", num/denom) or =IFERROR(num/denom, \"\"), returning empty string \"\". "
        "Never wrap only the divisor."
    ),
    ("#DIV/0!", "div0_unspec_blank"): (
        "Use `cell_edits` on 1 existing numeric cell (row>=2) to set it to 0 (t='n', v=0). "
        "`bad` divides another real table cell or range by that zero cell, causing #DIV/0!. "
        "`question` is short and natural: either asks for the ratio/rate/average directly or notes that it shows #DIV/0! and asks to fix it; "
        "it must NOT say what to show instead (do NOT mention blank, empty, 0, zero, or any replacement value). "
        "`gold` protects the WHOLE division with the conventional blank fallback: =IF(denom=0, \"\", num/denom) or =IFERROR(num/denom, \"\"), returning \"\"."
    ),
    ("#DIV/0!", "div0_composite"): (
        "Use `cell_edits` on 1 existing numeric cell (row>=2) to set it to 0 (t='n', v=0). "
        "`bad` is a COMPOUND expression with two or more divisions or a division plus another term "
        "(e.g. =B2/C2+B3/C3, =(B2/C2+B3/C3)/2, =B2/C2+D2), where one divisor is that zero cell, causing #DIV/0!. "
        "`question` asks for the combined total/average and says a zero divisor should simply count as 0. "
        "`gold` protects EACH division separately and keeps the rest unchanged, "
        "e.g. =IFERROR(B2/C2,0)+IFERROR(B3/C3,0) or =IF(C2=0,0,B2/C2)+D2, returning a finite number."
    ),
    ("#DIV/0!", "div0_fix_denom"): (
        "Create a #DIV/0! case where `bad` divides a real numeric cell by a zero cell (edit one unused numeric cell to 0 or divide by an existing 0 cell) "
        "when `question` EXPLICITLY NAMES a DIFFERENT non-zero numeric column/cell as the intended divisor (by its header or address). "
        "`gold` fixes the denominator to that named cell, returning a finite non-zero number."
    ),
    ("#NAME?", "name_typo"): (
        "Create a #NAME? case where `bad` misspells an Excel function name (e.g. SUMM, AVRG, VLOOKP, SUMIFF, COUNTIFF, SUMPROD, IFERR, AVERGE) in a realistic formula on this table. "
        "`gold` minimally corrects the misspelled function name and returns a real non-zero value."
    ),
    ("#NAME?", "name_unquoted"): (
        "Create a #NAME? case where `bad` forgets double quotes around a single-word alphabetic text criterion inside SUMIF, COUNTIF, or VLOOKUP (e.g. =SUMIF(A2:A6, France, C2:C6)). "
        "`gold` adds the missing double quotes and returns a real non-zero value."
    ),
    ("#REF!", "ref_vlookup_oob"): (
        "Create a #REF! case where `bad` uses VLOOKUP with either a column index larger than the lookup range width or a lookup range that stops too early before the return column. "
        "`gold` fixes the column index or widens the lookup range to return the requested column cleanly."
    ),
    ("#REF!", "ref_deleted_token"): (
        "Create a #REF! case where `bad` contains a broken #REF! reference (e.g. =B2+#REF! or =SUM(B2:B6)-#REF!) after a column/cell deletion, while `question` clearly specifies the two real numeric columns/cells to combine. "
        "`gold` replaces #REF! with the intended cell or range reference and returns a real non-zero value."
    ),
}

EXPLICIT_SUBTYPES = {
    "#N/A": ["na_wrong_key", "na_wrong_start_col", "na_iferror_fallback", "na_missing_key_unspecified"],
    "#VALUE!": ["value_str_literal", "value_text_number", "value_text_number_isnumber", "value_wrong_text_cell"],
    "#DIV/0!": ["div0_zero", "div0_blank", "div0_unspec_blank", "div0_composite", "div0_fix_denom"],
    "#NAME?": ["name_typo", "name_unquoted"],
    "#REF!": ["ref_vlookup_oob", "ref_deleted_token"],
}

# v3 subtype mix (fractions of each (teacher, category, lang) quota):
#  - #DIV/0!: removes div0_unspec_zero label noise; ALL unspecified #DIV/0! deterministically output ""
#    (div0_unspec_blank=50%), div0_zero (15%) requires explicit 0 cue, div0_fix_denom hard-capped at <=10%.
#  - #N/A: raises na_missing_key_unspecified to 35% with concise direct prompts + consistent IFERROR(...,"").
#  - #VALUE!: keeps halved IFERROR(VALUE(x),0) operand-level pattern.
SUBTYPE_WEIGHTS = {
    "#N/A": {"na_wrong_key": 0.25, "na_wrong_start_col": 0.25, "na_iferror_fallback": 0.15, "na_missing_key_unspecified": 0.35},
    "#VALUE!": {"value_str_literal": 1 / 3, "value_text_number": 1 / 6, "value_text_number_isnumber": 1 / 6, "value_wrong_text_cell": 1 / 3},
    "#DIV/0!": {
        "div0_zero": 0.15,
        "div0_blank": 0.15,
        "div0_unspec_blank": 0.50,
        "div0_composite": 0.10,
        "div0_fix_denom": 0.10,
    },
    "#NAME?": {"name_typo": 0.5, "name_unquoted": 0.5},
    "#REF!": {"ref_vlookup_oob": 0.5, "ref_deleted_token": 0.5},
}
# Subtypes that must never exceed their weighted share, even when relaxed final rounds backfill shortfalls.
SUBTYPE_HARD_CAP = {"div0_fix_denom"}


def subtype_targets(category: str, total: int) -> dict[str, int]:
    """Largest-remainder split of `total` across the category's subtype weights."""
    weights = SUBTYPE_WEIGHTS.get(category)
    if not weights:
        return {category: total}
    raw = {st: w * total for st, w in weights.items()}
    out = {st: int(math.floor(v)) for st, v in raw.items()}
    rem = total - sum(out.values())
    for st in sorted(raw, key=lambda s: (raw[s] - out[s], weights[s]), reverse=True)[:rem]:
        out[st] += 1
    return out


def _apply_teacher_edits(ctx: dict, edits: dict | None, max_row: int, max_col: int) -> dict | None:
    if not edits:
        return copy.deepcopy(ctx)
    if not isinstance(edits, dict) or len(edits) > 2:
        return None
    out = copy.deepcopy(ctx)
    cells = out["sheets"]["Sheet1"]["cells"]
    for addr, spec in edits.items():
        if not isinstance(addr, str) or not re.fullmatch(r"[A-Za-z]{1,2}[1-9]\d*", addr):
            return None
        addr_u = addr.upper()
        r, c = coordinate_to_tuple(addr_u)
        if not (2 <= r <= max_row and 1 <= c <= max_col):
            return None
        if not isinstance(spec, dict) or spec.get("t") not in ("n", "s"):
            return None
        t, v = spec["t"], spec.get("v")
        if t == "n":
            num = _parse_num(v)
            if num is None:
                return None
            cells[addr_u] = {"t": "n", "v": int(num) if float(num).is_integer() else num}
        else:
            sv = str(v)
            if len(sv) > 45:
                return None
            cells[addr_u] = {"t": "s", "v": sv}
    return out


TEACHER_ZH_TRANSLATE_SYSTEM = (
    "You are translating an English spreadsheet calculation question into natural, idiomatic Chinese for Excel formula repair training. "
    'Return ONLY a single valid JSON object: {"question_zh": "..."}. '
    "CRITICAL FIDELITY RULES: "
    "1) Keep ALL exact lookup values, entity names, column values, and numbers from the table/formula VERBATIM (do NOT translate proper nouns, team/person names, or quoted criteria strings so the question stays 100% aligned with the table cells). "
    "2) Preserve exact mathematical semantics: highest/maximum -> 最高/最大, lowest/minimum -> 最低/最小, total/sum -> 总计/总和, average/mean -> 平均/均值; "
    "strict '>' -> 大于/超过, '<' -> 小于/低于, '>=' -> 不少于/大于等于, '<=' -> 不超过/小于等于. "
    "3) NEVER include '=', Excel function names, or cell coordinates like A2:A10 in question_zh."
)


def _validate_teacher_question(q: str, gold: str, lang: str = "en") -> bool:
    if not isinstance(q, str):
        return False
    q = q.strip()
    min_len = 10 if lang == "zh" else 15
    if not (min_len <= len(q) <= 360):
        return False
    if "=" in q or "Z100" in q.upper():
        return False
    if gold.strip().lstrip("=").lower() in q.lower():
        return False
    if lang == "zh" and len(CJK_RE.findall(q)) < 6:
        return False
    return True


def _verify_explicit(
    pool: FormulaExecutorPool,
    ctx: dict,
    target: str,
    bad: str,
    gold: str,
    target_error: str,
) -> dict | None:
    if bad.strip().lower() == gold.strip().lower():
        return None
    if not A1_REF_RE.search(gold):
        return None
    br = pool.execute(ctx, target, bad).as_dict()
    if br["status"] != "excel_error" or br["error_type"] != target_error:
        return None
    gr = pool.execute(ctx, target, gold).as_dict()
    if gr["status"] != "ok":
        return None
    return dict(bad_result=br, gold_result=gr)


def _subtype_rule_check(
    subtype: str,
    q: str,
    bad: str,
    gold: str,
    gold_result: dict,
    ctx: dict,
    edits: dict | None,
) -> str:
    """Shared v2 per-subtype quality rules. Returns a reject reason, or "" if the case is acceptable.

    Used by both fresh teacher validation and cache re-verification so cached v1 rows obey v2 rules.
    """
    gval = gold_result["value"]
    g_upper = gold.upper()
    b_upper = bad.upper()
    distinct_refs = {m.upper().replace("$", "") for m in A1_REF_RE.findall(gold)}
    blank_cue = bool(BLANK_CUE_RE.search(q))
    zero_cue = bool(ZERO_CUE_RE.search(q))

    # Global v2 rule: never teach a guard wrapped around a divisor only.
    if GUARD_ON_DENOM_RE.search(gold):
        return "guard_on_denominator"

    if subtype == "na_iferror_fallback":
        if "IFERROR" not in g_upper and "IFNA" not in g_upper:
            return "na_fallback_missing_iferror"
        if "IFERROR" in b_upper or "IFNA" in b_upper:
            return "na_fallback_bad_already_wrapped"
        if gval != "":
            return "na_fallback_not_empty_string"
        if not blank_cue:
            return "na_fallback_question_ambiguous"
    elif subtype == "na_missing_key_unspecified":
        if "IFERROR" not in g_upper:
            return "na_missing_missing_iferror"
        if "IFERROR" in b_upper or "IFNA" in b_upper:
            return "na_missing_bad_already_wrapped"
        if gval != "":
            return "na_missing_not_empty_string"
        if blank_cue or zero_cue:
            return "na_missing_question_specifies_fallback"
        if len(q) > 180 or NA_VERBOSE_BOILERPLATE_RE.search(q):
            return "na_missing_verbose_boilerplate"
        if "".join(bad.lstrip("=").upper().split()) not in "".join(g_upper.split()):
            return "na_missing_not_pure_wrap"
        if _lookup_key_near_miss(bad, ctx):
            return "na_missing_key_is_near_miss"
    elif subtype == "na_wrong_start_col":
        if gval in ("", None):
            return "na_start_col_empty_val"
        bad_starts_a = bool(re.search(r"VLOOKUP\([^,]+,\s*\$?A\$?\d+:", b_upper))
        gold_starts_a = bool(re.search(r"VLOOKUP\([^,]+,\s*\$?A\$?\d+:", g_upper))
        if not (bad_starts_a and not gold_starts_a):
            return "na_start_col_no_range_shift"
    elif subtype == "na_wrong_key":
        if gval in ("", None):
            return "na_wrong_key_empty_val"
        if "IFERROR" in g_upper or "IFNA" in g_upper:
            return "na_wrong_key_lazy_iferror"
    elif subtype in ("div0_zero", "div0_blank", "div0_unspec_blank"):
        want_blank = subtype in ("div0_blank", "div0_unspec_blank")
        if want_blank and gval != "":
            return f"{subtype}_not_empty"
        if not want_blank and not same_value(gval, 0):
            return f"{subtype}_not_0"
        if not _divisions_guarded(gold):
            return f"{subtype}_division_not_guarded"
        if len(distinct_refs) < 2:
            return f"{subtype}_too_few_refs"
        if subtype == "div0_zero" and (not zero_cue or blank_cue):
            return "div0_zero_question_ambiguous"
        if subtype == "div0_blank" and (not blank_cue or zero_cue):
            return "div0_blank_question_ambiguous"
        if subtype == "div0_unspec_blank" and (blank_cue or zero_cue):
            return "div0_unspec_question_specifies_fallback"
    elif subtype == "div0_composite":
        if not _is_scalar_number(gold_result):
            return "div0_composite_non_numeric"
        if not _divisions_guarded(gold):
            return "div0_composite_division_not_guarded"
        compound = gold.count("/") >= 2 or bool(
            re.search(r"\)\s*[-+*]|[-+*]\s*\(?\s*(IFERROR|IFNA|IF)\s*\(", gold, re.I)
        )
        if not compound or "/" not in bad:
            return "div0_composite_not_compound"
    elif subtype == "div0_fix_denom":
        if not _is_scalar_number(gold_result) or "/" not in gold or same_value(gval, 0):
            return "div0_fix_denom_invalid_val"
        if len(distinct_refs) < 2:
            return "div0_fix_denom_too_few_refs"
        if GUARD_RE_ANY.search(gold):
            return "div0_fix_denom_mixed_guard"
    elif subtype in ("value_str_literal", "value_wrong_text_cell"):
        if not _is_scalar_number(gold_result) or same_value(gval, 0):
            return "value_non_numeric_or_zero"
        if "IFERROR" in g_upper:
            return "value_lazy_iferror"
    elif subtype == "value_text_number":
        if not _is_scalar_number(gold_result):
            return "value_text_non_numeric"
        if not any(fn in g_upper for fn in ("ISNUMBER", "VALUE", "IFERROR", "SUM")):
            return "value_text_missing_guard"
        if not edits:
            return "value_text_no_cell_edit"
    elif subtype == "value_text_number_isnumber":
        if not _is_scalar_number(gold_result):
            return "value_isnum_non_numeric"
        if "IFERROR" in g_upper:
            return "value_isnum_uses_iferror"
        if "ISNUMBER" not in g_upper and not re.search(r"(?<![A-Z])N\(", g_upper):
            return "value_isnum_missing_guard"
        if not edits:
            return "value_isnum_no_cell_edit"
    elif subtype in ("name_typo", "name_unquoted", "ref_vlookup_oob", "ref_deleted_token"):
        if gval in ("", None) or (isinstance(gval, (int, float)) and same_value(gval, 0)):
            return "name_or_ref_empty_or_zero"
        if subtype == "ref_deleted_token" and "#REF!" not in b_upper:
            return "ref_deleted_missing_token"
    return ""


def _validate_teacher_explicit(
    pool: FormulaExecutorPool,
    it: dict,
    target_error: str,
    subtype: str,
    obj: dict,
    lang: str = "en",
) -> tuple[dict | None, str]:
    q = str(obj.get("question", "")).strip()
    bad_raw = obj.get("bad")
    gold_raw = obj.get("gold")
    if not isinstance(bad_raw, str) or not isinstance(gold_raw, str):
        return None, "missing_formula_fields"
    try:
        bad = excel_formula(bad_raw)
        gold = excel_formula(gold_raw)
    except Exception:
        return None, "invalid_formula_text"
    if len(gold) > 180 or len(bad) > 180:
        return None, "formula_too_long"
    if not _validate_teacher_question(q, gold, lang=lang):
        return None, "question_leak_or_lang"

    edits = obj.get("cell_edits") or {}
    ctx = _apply_teacher_edits(it["ctx"], edits, it["rows"], it["cols"])
    if ctx is None:
        return None, "invalid_cell_edits"
    target_cell = scratch_cell(ctx)
    ver = _verify_explicit(pool, ctx, target_cell, bad, gold, target_error)
    if not ver:
        return None, "sandbox_error_or_gold_fail"

    gval = ver["gold_result"]["value"]
    reason = _subtype_rule_check(subtype, q, bad, gold, ver["gold_result"], ctx, edits)
    if reason:
        return None, reason

    return (
        dict(
            ctx=ctx,
            cell_edits=edits,
            target=target_cell,
            question=q,
            bad=bad,
            gold=gold,
            gold_value=gval,
        ),
        "",
    )


def _validate_teacher_no_error(
    pool: FormulaExecutorPool,
    it: dict,
    obj: dict,
    lang: str = "en",
) -> tuple[dict | None, str]:
    q = str(obj.get("question", "")).strip()
    f_raw = obj.get("formula")
    if not isinstance(f_raw, str):
        return None, "missing_formula"
    try:
        formula = excel_formula(f_raw)
    except Exception:
        return None, "invalid_formula"
    if len(formula) > 160 or not A1_REF_RE.search(formula) or not _validate_teacher_question(q, formula, lang=lang):
        return None, "question_or_ref_check"
    target_cell = scratch_cell(it["ctx"])
    res = pool.execute(it["ctx"], target_cell, formula).as_dict()
    if res["status"] != "ok":
        return None, f"exec_failed:{res['status']}"
    val = res["value"]
    if val in ("", None) or (isinstance(val, (int, float)) and same_value(val, 0)):
        return None, "empty_or_zero_val"
    if isinstance(val, str) and FALLBACK_TEXT_RE.search(val):
        return None, "no_error_lazy_fallback_miss"
    return (
        dict(
            ctx=it["ctx"],
            cell_edits={},
            target=target_cell,
            question=q,
            bad=formula,
            gold=formula,
            gold_value=val,
        ),
        "",
    )


def _load_cache(cache_path: Path) -> list[dict]:
    if not cache_path.exists():
        return []
    rows = []
    for ln in cache_path.read_text(encoding="utf-8").splitlines():
        if ln.strip():
            rows.append(json.loads(ln))
    return rows


def _recheck_cached_case(pool: FormulaExecutorPool, row: dict, it: dict) -> bool:
    """Re-verify cached teacher rows against current strict quality rules."""
    err = row.get("error")
    gold = row.get("gold", "")
    bad = row.get("bad", "")
    q = row.get("question", "")
    lang = row.get("lang", "en")
    if not _validate_teacher_question(q, gold, lang=lang):
        return False
    if err == "no_error":
        res = pool.execute(row["table"], row["target"], gold).as_dict()
        if res["status"] != "ok":
            return False
        v = res["value"]
        if v in ("", None) or (isinstance(v, (int, float)) and same_value(v, 0)):
            return False
        if isinstance(v, str) and FALLBACK_TEXT_RE.search(v):
            return False
        return True
    st = str(row.get("subtype", "")).removeprefix("teacher:")
    ver = _verify_explicit(pool, row["table"], row["target"], bad, gold, err)
    if not ver:
        return False
    return not _subtype_rule_check(st, q, bad, gold, ver["gold_result"], row["table"], row.get("cell_edits"))


def collect_teacher_cases_exact(
    pool: FormulaExecutorPool,
    items: list[dict],
    teacher_matrix: dict[str, dict[str, int]],
    used: set[str],
    teachers: list[TeacherSpec],
    cache_path: Path,
    max_workers: int = 15,
    use_cache: bool = True,
    zh_matrix: dict[str, dict[str, int]] | None = None,
) -> tuple[list[dict], dict]:
    """Fill exact per-(teacher, category, lang) quotas with strict HyperFormula verification."""
    t_map = {t.name: t for t in teachers}
    for tname in teacher_matrix:
        if tname not in t_map:
            raise RuntimeError(f"Required teacher {tname!r} missing from loaded teachers {list(t_map)}")

    # Build exact (teacher, category, lang) target table.
    lang_targets: dict[tuple[str, str, str], int] = {}
    for tn, cats in teacher_matrix.items():
        for cat, total_n in cats.items():
            zh_n = (zh_matrix or {}).get(tn, {}).get(cat, 0)
            if not (0 <= zh_n <= total_n):
                raise ValueError(f"Invalid zh quota {zh_n} > total {total_n} for {(tn, cat)}")
            lang_targets[(tn, cat, "en")] = total_n - zh_n
            lang_targets[(tn, cat, "zh")] = zh_n

    collected: dict[tuple[str, str, str], list[dict]] = {k: [] for k in lang_targets}
    # v2: exact per-subtype targets inside each (teacher, category, lang) bucket.
    sub_targets: dict[tuple[str, str, str], dict[str, int]] = {
        k: subtype_targets(k[1], tgt) if k[1] in SUBTYPE_WEIGHTS else {} for k, tgt in lang_targets.items()
    }
    sub_counts: dict[tuple[str, str, str], Counter] = {k: Counter() for k in lang_targets}

    def _subtype_of(row: dict) -> str:
        return str(row.get("subtype", "")).removeprefix("teacher:")

    no_error_lookup_counts: Counter = Counter()

    def _no_error_lookup_cap(key: tuple[str, str, str]) -> int:
        # v3: cap lookup formulas in teacher:no_error at <=35% so bare VLOOKUP isn't 90%+ copy-verbatim.
        tgt = lang_targets[key]
        return max(1, int(math.floor(tgt * 0.35))) if tgt >= 3 else tgt

    def _can_accept(key: tuple[str, str, str], st: str, relaxed: bool, formula: str = "") -> bool:
        if len(collected[key]) >= lang_targets[key]:
            return False
        tg = sub_targets[key]
        if not tg:  # no_error bucket
            if not relaxed and formula and LOOKUP_FUNC_RE.search(formula):
                if no_error_lookup_counts[key] >= _no_error_lookup_cap(key):
                    return False
            return True
        if st not in tg:
            return False  # retired subtype
        if sub_counts[key][st] < tg[st]:
            return True
        return relaxed and st not in SUBTYPE_HARD_CAP

    def _accept(key: tuple[str, str, str], row: dict) -> None:
        collected[key].append(row)
        sub_counts[key][_subtype_of(row)] += 1
        if key[1] == "no_error" and LOOKUP_FUNC_RE.search(row.get("gold", "")):
            no_error_lookup_counts[key] += 1

    by_hash = {it["raw_hash"]: it for it in items}
    reused = 0
    if use_cache:
        for row in _load_cache(cache_path):
            rh = row.get("source_table_sha256")
            tn = row.get("teacher")
            cat = row.get("error")
            lang = row.get("lang", "en")
            key = (tn, cat, lang)
            if rh not in by_hash or rh in used or key not in collected:
                continue
            if not _can_accept(key, _subtype_of(row), relaxed=False, formula=row.get("gold", "")):
                continue
            if not _recheck_cached_case(pool, row, by_hash[rh]):
                continue
            row = dict(row, lang=lang)
            _accept(key, row)
            used.add(rh)
            reused += 1

    stats = dict(
        cached_reused=reused,
        api_calls=0,
        api_accepted=0,
        api_rejected=0,
        by_teacher_accepted=Counter(),
        by_teacher_calls=Counter(),
        by_teacher_rejected=Counter(),
        by_lang_accepted=Counter(),
        reject_reasons=Counter(),
        tokens_prompt=0,
        tokens_completion=0,
    )

    avail = [it for it in items if it["raw_hash"] not in used]
    cursor = 0
    cache_lock = threading.Lock()
    cache_path.parent.mkdir(parents=True, exist_ok=True)

    def _lang_directive(lang: str) -> str:
        if lang == "zh":
            return (
                "LANGUAGE REQUIREMENT: Write `question` in natural, colloquial Chinese (简体中文，如日常办公表格用户提问口吻). "
                "Keep all exact table cell string values / entity names verbatim when referencing lookup keys so formulas match the table 100%. "
                "For `value_text_number`, Chinese text notes such as \"待定\" or \"120元\" are encouraged. "
                "For `div0_blank`, explicitly ask in Chinese to 留空 / 返回空字符串. "
                "For `div0_zero`, explicitly ask in Chinese to 返回0 / 显示0. "
                "For `div0_unspec_blank` and `na_missing_key_unspecified`, write a SHORT direct Chinese question "
                "(1句即可，如\u201c查一下 Grapes 的价格\u201d或\u201c算一下比率，现在显示 #DIV/0! 了，帮我修一下\u201d), "
                "and do NOT mention 留空/空白/返回0 or any replacement value."
            )
        return "LANGUAGE REQUIREMENT: Write `question` in natural conversational English."

    def _run_one(task: dict):
        it = task["item"]
        teacher: TeacherSpec = task["teacher"]
        cat = task["category"]
        lang = task["lang"]
        table_md = serialize_table(it["ctx"])
        if cat == "no_error":
            user_prompt = (
                f"Table:\n{table_md}\n\n"
                f"{_lang_directive(lang)}\n"
                "Create ONE already-correct Excel formula example on this table "
                "(prefer SUMIF, COUNTIF, AVERAGEIF, SUMIFS, IF, SUMPRODUCT, ROUND, or row-level arithmetic; "
                "avoid VLOOKUP/INDEX-MATCH unless specifically needed). "
                "Return ONLY the JSON object."
            )
            obj, usage, err_msg = chat_json(teacher, TEACHER_NO_ERROR_SYSTEM, user_prompt)
            if obj is None:
                return task, None, usage, f"api_or_json:{err_msg[:60]}"
            verified, reason = _validate_teacher_no_error(pool, it, obj, lang=lang)
            if verified is None:
                return task, None, usage, reason
            case = dict(
                id=f"sft:{it['split']}:teacher:no_error:{it['group_idx']}",
                split=it["split"],
                lang=lang,
                question=verified["question"],
                error="no_error",
                subtype="teacher:no_error",
                source="teacher_no_error",
                teacher=teacher.name,
                target=verified["target"],
                target_source="scratch_outside_table",
                table=verified["ctx"],
                cell_edits=verified["cell_edits"],
                gold=verified["gold"],
                bad=verified["bad"],
                gold_value=verified["gold_value"],
                source_table=it["table_name"],
                source_table_sha256=it["raw_hash"],
            )
            return task, case, usage, ""

        st = task["subtype"]
        brief = SUBTYPE_BRIEFS[(cat, st)]
        user_prompt = (
            f"Table:\n{table_md}\n\n"
            f"Target runtime error: {cat}\n"
            f"Specific pattern requirement: {brief}\n"
            f"{_lang_directive(lang)}\n\n"
            "Return ONLY the JSON object."
        )
        obj, usage, err_msg = chat_json(teacher, TEACHER_SYSTEM, user_prompt)
        if obj is None:
            return task, None, usage, f"api_or_json:{err_msg[:60]}"
        verified, reason = _validate_teacher_explicit(pool, it, cat, st, obj, lang=lang)
        if verified is None:
            return task, None, usage, reason
        case = dict(
            id=f"sft:{it['split']}:teacher:{cat}:{it['group_idx']}",
            split=it["split"],
            lang=lang,
            question=verified["question"],
            error=cat,
            subtype=f"teacher:{st}",
            source="teacher_explicit",
            teacher=teacher.name,
            target=verified["target"],
            target_source="scratch_outside_table",
            table=verified["ctx"],
            cell_edits=verified["cell_edits"],
            gold=verified["gold"],
            bad=verified["bad"],
            gold_value=verified["gold_value"],
            source_table=it["table_name"],
            source_table_sha256=it["raw_hash"],
        )
        return task, case, usage, ""

    max_rounds = 7
    for rnd in range(max_rounds):
        relaxed = rnd >= max_rounds - 2  # last 2 rounds may backfill any non-capped subtype
        batch_tasks = []
        per_teacher_queues: dict[str, list[dict]] = {tn: [] for tn in teacher_matrix}
        for tn, cats in teacher_matrix.items():
            teacher = t_map[tn]
            for cat in cats:
                for lang in ("en", "zh"):
                    key = (tn, cat, lang)
                    tgt = lang_targets[key]
                    rem = tgt - len(collected[key])
                    if rem <= 0:
                        continue
                    tg = sub_targets[key]
                    if not tg:
                        deficits = {"no_error": rem}
                    else:
                        deficits = {st: tg[st] - sub_counts[key][st] for st in tg if tg[st] - sub_counts[key][st] > 0}
                        if relaxed or not deficits:
                            open_sts = [st for st in tg if st not in SUBTYPE_HARD_CAP or sub_counts[key][st] < tg[st]]
                            deficits = dict(deficits)
                            for st in open_sts:
                                deficits[st] = max(deficits.get(st, 0), 1)
                    for st, d in deficits.items():
                        over = 1.0 if (rnd == 0 and tgt <= 2) else (1.22 if d >= 4 else 1.5)
                        n_req = max(d, int(math.ceil(d * over)))
                        if rnd == 0 and tgt == 1:
                            n_req = 1
                        for _ in range(n_req):
                            if cursor >= len(avail):
                                break
                            it = avail[cursor]
                            cursor += 1
                            per_teacher_queues[tn].append(
                                dict(category=cat, subtype=st, lang=lang, item=it, teacher=teacher)
                            )
        while any(per_teacher_queues.values()):
            for tn in teacher_matrix:
                if per_teacher_queues[tn]:
                    batch_tasks.append(per_teacher_queues[tn].pop(0))

        if not batch_tasks:
            break

        split_tag = items[0]["split"] if items else "?"
        print(
            f"[{split_tag}] Teacher round {rnd + 1}: dispatching {len(batch_tasks)} calls "
            f"(cached_reused={reused})...",
            flush=True,
        )
        t0 = time.perf_counter()
        round_ok = 0
        with ThreadPoolExecutor(max_workers=max_workers) as ex:
            futs = [ex.submit(_run_one, task) for task in batch_tasks]
            for idx_done, fut in enumerate(as_completed(futs), 1):
                task, case, usage, reason = fut.result()
                tn = task["teacher"].name
                stats["api_calls"] += 1
                stats["by_teacher_calls"][tn] += 1
                stats["tokens_prompt"] += int(usage.get("prompt_tokens", 0) or 0)
                stats["tokens_completion"] += int(usage.get("completion_tokens", 0) or 0)
                if case is None:
                    stats["api_rejected"] += 1
                    stats["by_teacher_rejected"][tn] += 1
                    stats["reject_reasons"][reason] += 1
                else:
                    with cache_lock:
                        with cache_path.open("a", encoding="utf-8") as cf:
                            cf.write(json.dumps(case, ensure_ascii=False) + "\n")
                    key = (tn, case["error"], case["lang"])
                    if _can_accept(key, _subtype_of(case), relaxed, formula=case.get("gold", "")) and case["source_table_sha256"] not in used:
                        _accept(key, case)
                        used.add(case["source_table_sha256"])
                        stats["api_accepted"] += 1
                        stats["by_teacher_accepted"][tn] += 1
                        stats["by_lang_accepted"][case["lang"]] += 1
                        round_ok += 1
                if idx_done % 50 == 0:
                    print(
                        f"    progress {idx_done}/{len(batch_tasks)} | +{round_ok} filled | "
                        f"calls={stats['api_calls']} rej={stats['api_rejected']}",
                        flush=True,
                    )
        dt = time.perf_counter() - t0
        by_t_filled = {
            tn: sum(len(collected[(tn, c, lg)]) for c in cats for lg in ("en", "zh"))
            for tn, cats in teacher_matrix.items()
        }
        by_l_filled = {
            lg: sum(len(collected[(tn, c, lg)]) for tn, cats in teacher_matrix.items() for c in cats)
            for lg in ("en", "zh")
        }
        print(
            f"  round {rnd + 1} done in {dt:.1f}s: +{round_ok} filled | by_teacher={by_t_filled} | by_lang={by_l_filled}",
            flush=True,
        )

    out = [
        c
        for tn, cats in teacher_matrix.items()
        for cat in cats
        for lg in ("en", "zh")
        for c in collected[(tn, cat, lg)]
    ]
    for k in ("by_teacher_accepted", "by_teacher_calls", "by_teacher_rejected", "by_lang_accepted", "reject_reasons"):
        stats[k] = dict(stats[k])
    sub_total: Counter = Counter()
    sub_short: dict[str, int] = {}
    for key, cnt in sub_counts.items():
        for st, n in cnt.items():
            sub_total[f"{key[1]}:{st}"] += n
        for st, tg_n in sub_targets[key].items():
            if cnt[st] < tg_n:
                sub_short[f"{key[1]}:{st}"] = sub_short.get(f"{key[1]}:{st}", 0) + tg_n - cnt[st]
    stats["by_subtype_accepted"] = dict(sorted(sub_total.items()))
    stats["by_subtype_shortfall"] = dict(sorted(sub_short.items()))
    return out, stats


def translate_nl_subset_to_zh(
    nl_cases: list[dict],
    zh_quotas: dict[str, int] | None,
    teachers: list[TeacherSpec],
    cache_path: Path,
    max_workers: int = 12,
    use_cache: bool = True,
) -> dict:
    """Translate a stratified ~15% subset of NL2Formula questions into natural Chinese.

    Tables, variants, bad formulas, and gold formulas remain 100% untouched so all 3-table
    counterfactual invariants stay mathematically exact.
    """
    for c in nl_cases:
        c.setdefault("lang", "en")
    if not zh_quotas or sum(zh_quotas.values()) == 0:
        return dict(translated=0, cached_reused=0, api_calls=0, api_rejected=0)

    cached_by_id: dict[str, dict] = {}
    if use_cache and cache_path.exists():
        for row in _load_cache(cache_path):
            cached_by_id[row["id"]] = row

    by_err: dict[str, list[dict]] = {}
    for c in nl_cases:
        by_err.setdefault(c["error"], []).append(c)

    def _fidelity_ok(c: dict, q_zh: str) -> bool:
        if not _validate_teacher_question(q_zh, c["gold"], lang="zh"):
            return False
        # Require literal filter criterion from gold formula to stay verbatim in Chinese question.
        info = _parse_formula(c["gold"])
        if info and info.get("lit"):
            lit = info["lit"].strip()
            token = lit[1:-1].strip() if lit.startswith('"') else lit
            if token:
                ql = q_zh.lower()
                if token.lower() not in ql and not (token.endswith(".0") and token[:-2] in ql):
                    return False
        return True

    translated_counts = Counter()
    reused = 0
    t_idx = 0
    remaining_by_err: dict[str, list[dict]] = {}
    for err, target_n in zh_quotas.items():
        if target_n <= 0:
            continue
        pool_err = by_err.get(err, [])
        leftover = []
        for c in pool_err:
            if translated_counts[err] >= target_n:
                break
            hit = cached_by_id.get(c["id"])
            if hit and _fidelity_ok(c, hit.get("question_zh", "")):
                c["orig_question_en"] = c["question"]
                c["question"] = hit["question_zh"]
                c["lang"] = "zh"
                c["zh_translator"] = hit.get("translator")
                translated_counts[err] += 1
                reused += 1
                continue
            leftover.append(c)
        if translated_counts[err] < target_n and leftover:
            remaining_by_err[err] = leftover

    stats = dict(
        translated=sum(translated_counts.values()),
        cached_reused=reused,
        api_calls=0,
        api_rejected=0,
        by_translator=Counter(),
    )
    if not remaining_by_err:
        stats["by_translator"] = dict(stats["by_translator"])
        stats["by_error"] = dict(translated_counts)
        return stats

    cache_lock = threading.Lock()
    cache_path.parent.mkdir(parents=True, exist_ok=True)

    def _tr_one(pair: tuple[dict, TeacherSpec]):
        c, teacher = pair
        info = _parse_formula(c["gold"])
        keep_hint = ""
        if info and info.get("lit"):
            keep_hint = f"\nVerbatim literal that MUST appear unchanged in question_zh: {info['lit']}"
        user_prompt = (
            f"English question: {c['question']}{keep_hint}\n"
            'Return ONLY JSON: {"question_zh": "..."}'
        )
        obj, _, _ = chat_json(teacher, TEACHER_ZH_TRANSLATE_SYSTEM, user_prompt, timeout=45.0)
        if not obj or not isinstance(obj.get("question_zh"), str):
            return c, teacher, None
        q_zh = obj["question_zh"].strip()
        if not _fidelity_ok(c, q_zh):
            return c, teacher, None
        return c, teacher, q_zh

    cursors = {err: 0 for err in remaining_by_err}
    for rnd in range(4):
        pending: list[tuple[dict, TeacherSpec]] = []
        for err, target_n in zh_quotas.items():
            need = target_n - translated_counts[err]
            if need <= 0 or err not in remaining_by_err:
                continue
            pool_err = remaining_by_err[err]
            n_req = min(len(pool_err) - cursors[err], max(need, int(math.ceil(need * 1.25))))
            for _ in range(n_req):
                c = pool_err[cursors[err]]
                cursors[err] += 1
                pending.append((c, teachers[t_idx % len(teachers)]))
                t_idx += 1
        if not pending:
            break
        print(
            f"[{nl_cases[0]['split'] if nl_cases else '?'}] Translating round {rnd + 1}: {len(pending)} NL2Formula questions to Chinese "
            f"(cached_reused={reused})...",
            flush=True,
        )
        with ThreadPoolExecutor(max_workers=max_workers) as ex:
            for c, teacher, q_zh in ex.map(_tr_one, pending):
                stats["api_calls"] += 1
                if q_zh is None:
                    stats["api_rejected"] += 1
                    continue
                if translated_counts[c["error"]] < zh_quotas.get(c["error"], 0):
                    c["orig_question_en"] = c["question"]
                    c["question"] = q_zh
                    c["lang"] = "zh"
                    c["zh_translator"] = teacher.name
                    translated_counts[c["error"]] += 1
                    stats["translated"] += 1
                    stats["by_translator"][teacher.name] += 1
                    with cache_lock:
                        with cache_path.open("a", encoding="utf-8") as cf:
                            cf.write(
                                json.dumps(
                                    dict(id=c["id"], error=c["error"], translator=teacher.name, question_zh=q_zh),
                                    ensure_ascii=False,
                                )
                                + "\n"
                            )
    stats["by_translator"] = dict(stats["by_translator"])
    stats["by_error"] = dict(translated_counts)
    print(f"  NL2Formula zh translation done: {stats}", flush=True)
    return stats


# ---------------------------------------------------------------------------
# Emergency-Only Programmatic Explicit Fallback (ONLY if teacher bucket short)
# ---------------------------------------------------------------------------

def _table_schema(ctx: dict) -> dict:
    cols, max_row, headers, numeric_rows = _col_info(ctx)
    cells = ctx["sheets"]["Sheet1"]["cells"]
    data_rows = max_row - 1
    num_cols = [
        c for c in cols
        if headers.get(c, "").strip()
        and len(numeric_rows.get(c, [])) >= max(3, data_rows - 1)
    ]
    key_cols = []
    for c in cols:
        h = headers.get(c, "").strip()
        if not h:
            continue
        vals = []
        ok_str = True
        for r in range(2, max_row + 1):
            cell = cells.get(f"{c}{r}")
            if not cell or cell["t"] != "s":
                ok_str = False
                break
            v = str(cell["v"]).strip()
            if not v or '"' in v or len(v) > 45 or not v[0].isalnum():
                ok_str = False
                break
            vals.append(v)
        if ok_str and len(vals) == data_rows and len({v.casefold() for v in vals}) == len(vals):
            key_cols.append(c)
    return dict(cols=cols, max_row=max_row, headers=headers, num_cols=num_cols, key_cols=key_cols)


def fill_emergency_fallback(
    pool: FormulaExecutorPool,
    items: list[dict],
    teacher_cases: list[dict],
    teacher_matrix: dict[str, dict[str, int]],
    used: set[str],
    rng: random.Random,
) -> list[dict]:
    """Only invoked if any explicit bucket remains short after all teacher retry rounds."""
    target_by_cat = Counter()
    for cats in teacher_matrix.values():
        for cat, n in cats.items():
            target_by_cat[cat] += n
    have_by_cat = Counter(c["error"] for c in teacher_cases)
    deficits = {cat: target_by_cat[cat] - have_by_cat[cat] for cat in TEACHER_CATEGORIES if target_by_cat[cat] > have_by_cat[cat]}
    if not deficits:
        return []
    print(f"WARNING: Triggering emergency programmatic fallback for deficits: {deficits}")
    fallback = []
    for cat, need in deficits.items():
        got = 0
        for it in items:
            if got >= need:
                break
            if it["raw_hash"] in used:
                continue
            ctx = copy.deepcopy(it["ctx"])
            cells = ctx["sheets"]["Sheet1"]["cells"]
            sch = _table_schema(ctx)
            target_cell = scratch_cell(ctx)
            bad = gold = q = None
            if cat == "#N/A" and sch["key_cols"] and sch["num_cols"]:
                pairs = [(kc, vc) for kc in sch["key_cols"] for vc in sch["num_cols"] if sch["cols"].index(vc) > sch["cols"].index(kc)]
                if pairs:
                    kc, vc = rng.choice(pairs)
                    row = rng.randint(2, sch["max_row"])
                    kv = str(cells[f"{kc}{row}"]["v"]).strip()
                    rel = sch["cols"].index(vc) - sch["cols"].index(kc) + 1
                    bad = f'=VLOOKUP("{kv}_missing", {kc}2:{vc}{sch["max_row"]}, {rel}, FALSE)'
                    gold = f'=VLOOKUP("{kv}", {kc}2:{vc}{sch["max_row"]}, {rel}, FALSE)'
                    q = f'Look up the {sch["headers"][vc]} for "{kv}" in the {sch["headers"][kc]} column.'
            elif cat == "#VALUE!" and len(sch["num_cols"]) >= 2:
                c1, c2 = rng.sample(sch["num_cols"], 2)
                row = rng.randint(2, sch["max_row"])
                if f"{c1}{row}" in cells and f"{c2}{row}" in cells:
                    bad = f'={c1}{row}*{c2}{row}+"abc"'
                    gold = f"={c1}{row}*{c2}{row}"
                    q = f'Multiply {sch["headers"][c1]} and {sch["headers"][c2]} for row {row}.'
            elif cat == "#DIV/0!" and len(sch["num_cols"]) >= 2:
                c1, c2 = rng.sample(sch["num_cols"], 2)
                row = rng.randint(2, sch["max_row"])
                if f"{c1}{row}" in cells and f"{c2}{row}" in cells:
                    cells[f"{c2}{row}"] = {"t": "n", "v": 0}
                    bad = f"={c1}{row}/{c2}{row}"
                    if got % 2 == 0:  # v2: unspecified question -> conventional blank fallback
                        gold = f'=IF({c2}{row}=0, "", {c1}{row}/{c2}{row})'
                        q = f'Divide {sch["headers"][c1]} by {sch["headers"][c2]} on row {row}; it currently shows #DIV/0!.'
                    else:
                        gold = f"=IF({c2}{row}=0, 0, {c1}{row}/{c2}{row})"
                        q = f'Divide {sch["headers"][c1]} by {sch["headers"][c2]} on row {row}, returning 0 if zero.'
            elif cat == "#NAME?" and sch["num_cols"]:
                vc = rng.choice(sch["num_cols"])
                bad = f'=SUMM({vc}2:{vc}{sch["max_row"]})'
                gold = f'=SUM({vc}2:{vc}{sch["max_row"]})'
                q = f'Find the total {sch["headers"][vc]} across all rows.'
            elif cat == "#REF!" and len(sch["num_cols"]) >= 2:
                c1, c2 = rng.sample(sch["num_cols"], 2)
                row = rng.randint(2, sch["max_row"])
                bad = f"={c1}{row}+#REF!"
                gold = f"={c1}{row}+{c2}{row}"
                q = f'Add {sch["headers"][c1]} and {sch["headers"][c2]} on row {row}.'
            elif cat == "no_error" and sch["num_cols"]:
                vc = rng.choice(sch["num_cols"])
                bad = gold = f'=SUM({vc}2:{vc}{sch["max_row"]})'
                q = f'Calculate the total {sch["headers"][vc]} across all rows.'
            if not bad or not gold:
                continue
            if cat == "no_error":
                res = pool.execute(ctx, target_cell, gold).as_dict()
                if res["status"] != "ok" or res["value"] in ("", None, 0):
                    continue
                gval = res["value"]
            else:
                ver = _verify_explicit(pool, ctx, target_cell, bad, gold, cat)
                if not ver:
                    continue
                gval = ver["gold_result"]["value"]
            fallback.append(
                dict(
                    id=f"sft:{it['split']}:fallback:{cat}:{it['group_idx']}",
                    split=it["split"],
                    question=q,
                    error=cat,
                    subtype=f"fallback:{cat}",
                    source="programmatic_fallback",
                    teacher=None,
                    target=target_cell,
                    target_source="scratch_outside_table",
                    table=ctx,
                    gold=gold,
                    bad=bad,
                    gold_value=gval,
                    source_table=it["table_name"],
                    source_table_sha256=it["raw_hash"],
                )
            )
            used.add(it["raw_hash"])
            got += 1
    return fallback


# ---------------------------------------------------------------------------
# Export & Strict Audit
# ---------------------------------------------------------------------------

def export_chat_messages(cases: list[dict], out_path: Path) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8") as f:
        for c in cases:
            msgs = build_messages(c, mode="repair")
            msgs.append({"role": "assistant", "content": excel_formula(c["gold"])})
            rec = dict(
                id=c["id"],
                split=c["split"],
                lang=c.get("lang", "en"),
                error=c["error"],
                subtype=c["subtype"],
                source=c["source"],
                teacher=c.get("teacher"),
                source_table_sha256=c["source_table_sha256"],
                messages=msgs,
            )
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def final_audit(
    train_cases: list[dict],
    valid_cases: list[dict],
    test_raw_hashes: set[str],
    protected_norm_hashes: set[str],
) -> dict:
    tr_raw = {c["source_table_sha256"] for c in train_cases}
    va_raw = {c["source_table_sha256"] for c in valid_cases}
    assert len(tr_raw) == len(train_cases), "Duplicate source table in train!"
    assert len(va_raw) == len(valid_cases), "Duplicate source table in valid!"
    assert len(tr_raw & va_raw) == 0, "Train/Valid source table overlap!"
    assert len(tr_raw & test_raw_hashes) == 0, "Train/Test source table overlap!"
    assert len(va_raw & test_raw_hashes) == 0, "Valid/Test source table overlap!"

    tr_norm = {fingerprint(load_table(c["table"])) for c in train_cases}
    va_norm = {fingerprint(load_table(c["table"])) for c in valid_cases}
    assert len(tr_norm & protected_norm_hashes) == 0, "Train overlaps protected benchmark!"
    assert len(va_norm & protected_norm_hashes) == 0, "Valid overlaps protected benchmark!"

    return dict(
        train_total=len(train_cases),
        valid_total=len(valid_cases),
        train_unique_source_tables=len(tr_raw),
        valid_unique_source_tables=len(va_raw),
        overlap_train_valid=0,
        overlap_with_test=0,
        overlap_with_forep_or_blind=0,
        train_by_lang=dict(Counter(c.get("lang", "en") for c in train_cases)),
        valid_by_lang=dict(Counter(c.get("lang", "en") for c in valid_cases)),
        train_by_error=dict(Counter(c["error"] for c in train_cases)),
        valid_by_error=dict(Counter(c["error"] for c in valid_cases)),
        train_by_source=dict(Counter(c["source"] for c in train_cases)),
        valid_by_source=dict(Counter(c["source"] for c in valid_cases)),
        train_by_teacher=dict(Counter(c.get("teacher") or "none" for c in train_cases)),
        valid_by_teacher=dict(Counter(c.get("teacher") or "none" for c in valid_cases)),
        train_silent_coincides=sum(bool(c.get("orig_coincides")) for c in train_cases if c["error"].startswith("silent_")),
        valid_silent_coincides=sum(bool(c.get("orig_coincides")) for c in valid_cases if c["error"].startswith("silent_")),
    )


def build_split(
    split_name: str,
    pool: FormulaExecutorPool,
    items: list[dict],
    nl_quotas: dict[str, int],
    teacher_matrix: dict[str, dict[str, int]],
    teachers: list[TeacherSpec],
    cache_path: Path,
    seed: int,
    max_workers: int,
    use_cache: bool = True,
    zh_teacher_matrix: dict[str, dict[str, int]] | None = None,
    nl_zh_quotas: dict[str, int] | None = None,
    zh_translate_cache: Path | None = None,
) -> tuple[list[dict], dict]:
    rng = random.Random(seed)
    used: set[str] = set()
    # 50% Track 2: NL2Formula real-question silent errors + 3-table native no-error
    silent = collect_silent_cases(pool, items, nl_quotas, used, rng)
    native_ne = collect_native_no_error(pool, items, nl_quotas, used)
    nl_all = silent + native_ne
    zh_tr_stats = translate_nl_subset_to_zh(
        nl_all,
        nl_zh_quotas,
        teachers,
        zh_translate_cache or (CACHE / f"sft_zh_translate_cache_{split_name}.jsonl"),
        max_workers=max_workers,
        use_cache=use_cache,
    )
    # 50% Track 1: 3-teacher ensemble (exact 1/3 each, 20% zh + 80% en) + emergency-only fallback
    teacher_cases, t_stats = collect_teacher_cases_exact(
        pool,
        items,
        teacher_matrix,
        used,
        teachers,
        cache_path,
        max_workers=max_workers,
        use_cache=use_cache,
        zh_matrix=zh_teacher_matrix,
    )
    fallback = fill_emergency_fallback(pool, items, teacher_cases, teacher_matrix, used, rng)
    t_stats["emergency_fallback_used"] = len(fallback)
    t_stats["nl_zh_translation"] = zh_tr_stats
    all_cases = nl_all + teacher_cases + fallback
    rng.shuffle(all_cases)
    return all_cases, t_stats


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dry-run", action="store_true", help="Run an 18-case 3-teacher dry run (6 per teacher) + 12 NL2Formula cases.")
    ap.add_argument("--dry-run-zh", action="store_true", help="Run a 10-case Chinese bilingual dry-run preview (6 teacher zh + 4 NL2Formula zh).")
    ap.add_argument("--en-only", action="store_true", help="Disable the Option 1 ~17.5% Chinese bilingual mix (English only).")
    ap.add_argument("--seed", type=int, default=SEED)
    ap.add_argument("--workers", type=int, default=6, help="HyperFormula pool workers.")
    ap.add_argument("--api-workers", type=int, default=15, help="Concurrent teacher API workers.")
    ap.add_argument(
        "--tag",
        default="v3",
        help="Output suffix (sft_train_cases_<tag>.jsonl, ...). Use '' to write the legacy v1 filenames.",
    )
    args = ap.parse_args()
    sfx = f"_{args.tag}" if args.tag else ""

    teachers = load_default_teachers()
    print("Loaded teachers:", [(t.name, t.provider, t.model) for t in teachers])

    train_pool, valid_pool, test_raw_hashes, protected_norm_hashes = load_disjoint_pools(seed=args.seed)
    print(f"Disjoint compact pools: train={len(train_pool)}, valid={len(valid_pool)}")

    with FormulaExecutorPool(workers=args.workers) as pool:
        if args.dry_run_zh:
            CACHE.mkdir(parents=True, exist_ok=True)
            cache_p = CACHE / "sft_teacher_cache_dryrun_zh.jsonl"
            tr_cache = CACHE / "sft_zh_translate_cache_dryrun.jsonl"
            for p in (cache_p, tr_cache):
                if p.exists():
                    p.unlink()
            dry_cases, t_stats = build_split(
                "train",
                pool,
                train_pool[:1500],
                {"silent_range": 1, "silent_column": 1, "silent_condition": 1, "silent_aggregate": 1, "no_error_nl": 0},
                DRY_RUN_ZH_TEACHER_MATRIX,
                teachers,
                cache_p,
                args.seed,
                max_workers=6,
                use_cache=False,
                zh_teacher_matrix=DRY_RUN_ZH_TEACHER_MATRIX,
                nl_zh_quotas=DRY_RUN_NL_ZH_QUOTAS,
                zh_translate_cache=tr_cache,
            )
            print("\n=== CHINESE BILINGUAL DRY RUN SUMMARY ===")
            print("By lang:", dict(Counter(c.get("lang", "en") for c in dry_cases)))
            print("Stats:", json.dumps(t_stats, ensure_ascii=False, indent=2))
            for idx, c in enumerate(dry_cases, 1):
                who = c.get("teacher") or f"nl2formula(tr={c.get('zh_translator')})"
                print(f"{idx:2d}. [{who} | {c['error']} | lang={c.get('lang')}]")
                print(f"    Q:    {c['question']}")
                print(f"    BAD:  {c['bad']}")
                print(f"    GOLD: {c['gold']}")
            return

        if args.dry_run:
            CACHE.mkdir(parents=True, exist_ok=True)
            cache_p = CACHE / "sft_teacher_cache_dryrun_planb.jsonl"
            if cache_p.exists():
                cache_p.unlink()
            dry_cases, t_stats = build_split(
                "train",
                pool,
                train_pool[:1500],
                DRY_RUN_NL_QUOTAS,
                DRY_RUN_TEACHER_MATRIX,
                teachers,
                cache_p,
                args.seed,
                max_workers=9,
                use_cache=False,
                zh_teacher_matrix=None if args.en_only else DRY_RUN_ZH_TEACHER_MATRIX,
                nl_zh_quotas=None if args.en_only else DRY_RUN_NL_ZH_QUOTAS,
            )
            out_cases = CACHE / "sft_dryrun_planb_cases.jsonl"
            out_cases.write_text(
                "".join(json.dumps(c, ensure_ascii=False) + "\n" for c in dry_cases),
                encoding="utf-8",
            )
            export_chat_messages(dry_cases, CACHE / "sft_dryrun_planb_messages.jsonl")
            print("\n=== PLAN B DRY RUN SUMMARY ===")
            print("Total cases:", len(dry_cases))
            print("By lang:", dict(Counter(c.get("lang", "en") for c in dry_cases)))
            print("By error:", dict(Counter(c["error"] for c in dry_cases)))
            print("By source:", dict(Counter(c["source"] for c in dry_cases)))
            print("By teacher:", dict(Counter(c.get("teacher") or "none" for c in dry_cases)))
            print("Teacher stats:", json.dumps(t_stats, ensure_ascii=False, indent=2))
            print("\n=== ALL 18 TEACHER SAMPLES ===")
            t_only = sorted(
                [x for x in dry_cases if x.get("teacher")],
                key=lambda x: (TEACHER_ORDER.index(x["teacher"]), TEACHER_CATEGORIES.index(x["error"])),
            )
            for idx, c in enumerate(t_only, 1):
                print(f"{idx:2d}. [{c['teacher']} | {c['error']} | {c['subtype']} | lang={c.get('lang')}] edits={c.get('cell_edits') or {}}")
                print(f"    Q:    {c['question']}")
                print(f"    BAD:  {c['bad']}")
                print(f"    GOLD: {c['gold']}  => {c.get('gold_value')!r}")
            return

        CACHE.mkdir(parents=True, exist_ok=True)
        train_cases, tr_tstats = build_split(
            "train",
            pool,
            train_pool,
            TRAIN_NL_QUOTAS,
            TRAIN_TEACHER_MATRIX,
            teachers,
            CACHE / "sft_teacher_cache_train.jsonl",
            args.seed,
            args.api_workers,
            use_cache=True,
            zh_teacher_matrix=None if args.en_only else TRAIN_TEACHER_ZH_MATRIX,
            nl_zh_quotas=None if args.en_only else TRAIN_NL_ZH_QUOTAS,
            zh_translate_cache=CACHE / "sft_zh_translate_cache_train.jsonl",
        )
        valid_cases, va_tstats = build_split(
            "valid",
            pool,
            valid_pool,
            VALID_NL_QUOTAS,
            VALID_TEACHER_MATRIX,
            teachers,
            CACHE / "sft_teacher_cache_valid.jsonl",
            args.seed + 1,
            args.api_workers,
            use_cache=True,
            zh_teacher_matrix=None if args.en_only else VALID_TEACHER_ZH_MATRIX,
            nl_zh_quotas=None if args.en_only else VALID_NL_ZH_QUOTAS,
            zh_translate_cache=CACHE / "sft_zh_translate_cache_valid.jsonl",
        )

    audit = final_audit(train_cases, valid_cases, test_raw_hashes, protected_norm_hashes)
    audit["seed"] = args.seed
    audit["teachers"] = [t.name for t in teachers]
    audit["plan"] = ("50_50_symmetric_plan_b_en_only" if args.en_only else "50_50_symmetric_plan_b_bilingual_opt1") + sfx
    audit["subtype_weights"] = SUBTYPE_WEIGHTS
    audit["train_teacher_stats"] = tr_tstats
    audit["valid_teacher_stats"] = va_tstats

    out_dir = SFT_DATA / (args.tag or "v1")
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / f"sft_train_cases{sfx}.jsonl").write_text(
        "".join(json.dumps(c, ensure_ascii=False) + "\n" for c in train_cases), encoding="utf-8"
    )
    (out_dir / f"sft_valid_cases{sfx}.jsonl").write_text(
        "".join(json.dumps(c, ensure_ascii=False) + "\n" for c in valid_cases), encoding="utf-8"
    )
    export_chat_messages(train_cases, out_dir / f"sft_train_messages{sfx}.jsonl")
    export_chat_messages(valid_cases, out_dir / f"sft_valid_messages{sfx}.jsonl")
    save_json(out_dir / f"sft_dataset_manifest{sfx}.json", audit)
    print("\n=== FINAL PLAN B (OPTION 1 BILINGUAL) SFT DATASET AUDIT ===")
    print(json.dumps(audit, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
