"""v2 data-construction and evaluation rules (fixes for the v1 #DIV/0! / #N/A regressions)."""

from evaluation.compare_sft_vs_base import _hard_errors, _lenient_ok
from scripts.build_sft_dataset import (
    BLANK_CUE_RE,
    EXPLICIT_SUBTYPES,
    SUBTYPE_HARD_CAP,
    SUBTYPE_WEIGHTS,
    TRAIN_TEACHER_MATRIX,
    TRAIN_TEACHER_ZH_MATRIX,
    ZERO_CUE_RE,
    _divisions_guarded,
    _lookup_key_near_miss,
    _subtype_rule_check,
    subtype_targets,
)

CTX = {
    "sheets": {
        "Sheet1": {
            "cells": {
                "A1": {"t": "s", "v": "Item"},
                "B1": {"t": "s", "v": "Price"},
                "A2": {"t": "s", "v": "Apple"},
                "B2": {"t": "n", "v": 3},
                "A3": {"t": "s", "v": "Banana"},
                "B3": {"t": "n", "v": 0},
            }
        }
    }
}


def _ok(value):
    return {"status": "ok", "value": value, "error_type": None}


def test_divisions_guarded():
    assert _divisions_guarded('=IF(B3=0,"",A3/B3)')
    assert _divisions_guarded("=IFERROR(SUM(C2:C5)/B3,0)")
    assert _divisions_guarded("=IFERROR(B2/A2,0)+IFERROR(B3/A3,0)")
    assert not _divisions_guarded("=B2/IFERROR(B3,0)")
    assert not _divisions_guarded("=A2/IF(B3=0,1,B3)")
    assert not _divisions_guarded("=IFERROR(B2/A2,0)+B3/A3")
    assert not _divisions_guarded("=A2/B2")
    assert not _divisions_guarded("=SUM(A1:A3)")  # no division at all
    assert _divisions_guarded('=IF(B3=0,"a/b",A3/B3)')  # '/' inside string literal ignored


def test_cue_regexes():
    assert ZERO_CUE_RE.search("Compute the margin and return 0 if the cost is zero.")
    assert ZERO_CUE_RE.search("算一下比率，分母是0就返回0")
    assert not ZERO_CUE_RE.search("The ratio column shows #DIV/0!, please fix it.")
    assert not ZERO_CUE_RE.search("When the denominator could be 0 the formula breaks; fix it.")
    assert not BLANK_CUE_RE.search("The ratio column shows #DIV/0!, please fix it.")


def test_subtype_weights_and_targets():
    for cat, subs in EXPLICIT_SUBTYPES.items():
        assert set(SUBTYPE_WEIGHTS[cat]) == set(subs), cat
        assert abs(sum(SUBTYPE_WEIGHTS[cat].values()) - 1.0) < 1e-9, cat
    assert SUBTYPE_WEIGHTS["#DIV/0!"]["div0_fix_denom"] <= 0.10
    assert "div0_fix_denom" in SUBTYPE_HARD_CAP
    for total in (1, 2, 13, 53, 54, 67):
        t = subtype_targets("#DIV/0!", total)
        assert sum(t.values()) == total
    # v3 full train mix: no div0_unspec_zero label conflict, unspecified all blank (50%), fix_denom <= 10%.
    agg = {}
    for tn, cats in TRAIN_TEACHER_MATRIX.items():
        for cat, n in cats.items():
            if cat not in SUBTYPE_WEIGHTS:
                continue
            zh = TRAIN_TEACHER_ZH_MATRIX[tn][cat]
            for part in (n - zh, zh):
                for st, k in subtype_targets(cat, part).items():
                    agg[st] = agg.get(st, 0) + k
    div0 = {k: v for k, v in agg.items() if k.startswith("div0_")}
    assert sum(div0.values()) == 200
    assert div0["div0_fix_denom"] <= 20
    assert "div0_unspec_zero" not in div0
    assert div0["div0_unspec_blank"] >= 95
    assert agg["na_missing_key_unspecified"] >= 80


def test_rule_check_div0():
    q_unspec = "The price ratio for Banana shows #DIV/0!, can you fix it?"
    q_zero = "Give the ratio for Banana and return 0 if the price is zero."
    q_blank = "Give the ratio for Banana; leave it blank if the price is zero."
    ok_blank = '=IF(B3=0,"",B2/B3)'
    ok_zero = "=IFERROR(B2/B3,0)"
    assert _subtype_rule_check("div0_unspec_blank", q_unspec, "=B2/B3", ok_blank, _ok(""), CTX, {}) == ""
    assert _subtype_rule_check("div0_unspec_blank", q_unspec, "=B2/B3", ok_zero, _ok(0), CTX, {}) == "div0_unspec_blank_not_empty"
    assert _subtype_rule_check("div0_unspec_blank", q_blank, "=B2/B3", ok_blank, _ok(""), CTX, {}) != ""
    assert _subtype_rule_check("div0_zero", q_zero, "=B2/B3", ok_zero, _ok(0), CTX, {}) == ""
    assert _subtype_rule_check("div0_zero", q_unspec, "=B2/B3", ok_zero, _ok(0), CTX, {}) == "div0_zero_question_ambiguous"
    assert _subtype_rule_check("div0_blank", q_blank, "=B2/B3", ok_blank, _ok(""), CTX, {}) == ""
    # Divisor-only guard is rejected globally, whatever the subtype.
    assert _subtype_rule_check("div0_fix_denom", q_unspec, "=B2/B3", "=B2/IF(B3=0,1,B3)", _ok(3), CTX, {}) == "guard_on_denominator"
    assert _subtype_rule_check("value_text_number", q_unspec, "=B2+A2", "=B2/IFERROR(B3,1)", _ok(3), CTX, {"A2": 1}) == "guard_on_denominator"
    # Composite needs every division guarded and a compound expression.
    assert _subtype_rule_check("div0_composite", q_zero, "=B2/B3+B2/B2", "=IFERROR(B2/B3,0)+IFERROR(B2/B2,0)", _ok(1), CTX, {}) == ""
    assert _subtype_rule_check("div0_composite", q_zero, "=B2/B3", "=IFERROR(B2/B3,0)", _ok(0), CTX, {}) == "div0_composite_not_compound"


def test_rule_check_na_missing_key():
    q = "Find the price for Cherry; the lookup shows #N/A."
    bad = '=VLOOKUP("Cherry",A2:B3,2,FALSE)'
    gold = '=IFERROR(VLOOKUP("Cherry",A2:B3,2,FALSE),"")'
    assert _subtype_rule_check("na_missing_key_unspecified", q, bad, gold, _ok(""), CTX, {}) == ""
    # v3: reject verbose v2 boilerplate and IFNA inconsistency.
    q_verbose = "My lookup for Cherry shows #N/A and breaks the sheet for items that are not in the list. Please fix."
    assert _subtype_rule_check("na_missing_key_unspecified", q_verbose, bad, gold, _ok(""), CTX, {}) == "na_missing_verbose_boilerplate"
    gold_ifna = '=IFNA(VLOOKUP("Cherry",A2:B3,2,FALSE),"")'
    assert _subtype_rule_check("na_missing_key_unspecified", q, bad, gold_ifna, _ok(""), CTX, {}) == "na_missing_missing_iferror"
    # Near-miss typo key must be fixed, not wrapped.
    bad_typo = '=VLOOKUP("Banan",A2:B3,2,FALSE)'
    assert _lookup_key_near_miss(bad_typo, CTX)
    gold_typo = '=IFERROR(VLOOKUP("Banan",A2:B3,2,FALSE),"")'
    assert _subtype_rule_check("na_missing_key_unspecified", q, bad_typo, gold_typo, _ok(""), CTX, {}) == "na_missing_key_is_near_miss"
    # Gold must be a pure wrap of bad.
    gold_changed = '=IFERROR(VLOOKUP("Cherry",A2:B3,1,FALSE),"")'
    assert _subtype_rule_check("na_missing_key_unspecified", q, bad, gold_changed, _ok(""), CTX, {}) == "na_missing_not_pure_wrap"


def test_rule_check_value_isnumber():
    q = "Add the two prices for row 2 even though one says TBD."
    assert _subtype_rule_check("value_text_number_isnumber", q, "=B2+B3", "=B2+N(B3)", _ok(3), CTX, {"B3": 1}) == ""
    assert _subtype_rule_check("value_text_number_isnumber", q, "=B2+B3", "=B2+IFERROR(VALUE(B3),0)", _ok(3), CTX, {"B3": 1}) == "value_isnum_uses_iferror"


def _row(pred, ref, gval, pval, err="#DIV/0!"):
    return {
        "id": "x",
        "error": err,
        "prediction": pred,
        "reference": ref,
        "runs": [{"gold": _ok(gval), "pred": _ok(pval)}],
    }


def test_lenient_metric_and_hard_errors():
    assert _lenient_ok(_row("=IF(B2=0,0,A2/B2)", '=IF(B2=0,"",A2/B2)', "", 0))
    assert not _lenient_ok(_row("=IF(B2=0,0,A2/B2)", '=IF(B2=0,"",A2/B2)', "", 0, err="#N/A"))
    assert not _lenient_ok(_row("=A2/IF(B2=0,1,B2)", '=IF(B2=0,"",A2/B2)', "", 0))
    assert not _lenient_ok(_row("=IF(B2=0,0,A2/B2)", "=IF(B2=0,0,A2/B2)", 5, 0))
    assert _hard_errors(_row("=C5/IFERROR(B5,1)", "", 0, 0), "=C5/B5") == ["guard_on_denominator"]
    assert _hard_errors(_row("=SUM(A1:A3)/A3", "", 0, 0), "=SUM(A1:A3)/A2") == ["denominator_swapped"]
    assert _hard_errors(_row("=IFERROR(SUM(A1:A3)/A2,0)", "", 0, 0), "=SUM(A1:A3)/A2") == []
