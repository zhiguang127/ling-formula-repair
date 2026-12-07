import re

from scripts.build_sft_dataset import (
    BLANK_CUE_RE,
    DRY_RUN_TEACHER_MATRIX,
    TRAIN_NL_QUOTAS,
    TRAIN_NL_ZH_QUOTAS,
    TRAIN_TEACHER_MATRIX,
    TRAIN_TEACHER_ZH_MATRIX,
    VALID_NL_QUOTAS,
    VALID_NL_ZH_QUOTAS,
    VALID_TEACHER_MATRIX,
    VALID_TEACHER_ZH_MATRIX,
    _apply_teacher_edits,
    _validate_teacher_question,
)
from src.teacher_client import extract_json_object


def test_plan_b_symmetric_quotas():
    # Train: 900 teacher (exact 300 each) + 900 NL2Formula = 1800
    assert sum(TRAIN_NL_QUOTAS.values()) == 900
    for tn, cats in TRAIN_TEACHER_MATRIX.items():
        assert sum(cats.values()) == 300, (tn, sum(cats.values()))
        assert sum(TRAIN_TEACHER_ZH_MATRIX[tn].values()) == 60
        for cat, total in cats.items():
            assert 0 <= TRAIN_TEACHER_ZH_MATRIX[tn][cat] <= total
    tr_cat_sums = {c: sum(m[c] for m in TRAIN_TEACHER_MATRIX.values()) for c in ("#N/A", "#VALUE!", "#DIV/0!", "#NAME?", "#REF!", "no_error")}
    assert tr_cat_sums == {"#N/A": 250, "#VALUE!": 200, "#DIV/0!": 200, "#NAME?": 100, "#REF!": 60, "no_error": 90}
    assert sum(TRAIN_NL_ZH_QUOTAS.values()) == 135  # 15% of 900 NL2Formula; total zh = 180 + 135 = 315 (17.5%)

    # Valid: 90 teacher (exact 30 each) + 90 NL2Formula = 180
    assert sum(VALID_NL_QUOTAS.values()) == 90
    for tn, cats in VALID_TEACHER_MATRIX.items():
        assert sum(cats.values()) == 30, (tn, sum(cats.values()))
        assert sum(VALID_TEACHER_ZH_MATRIX[tn].values()) == 6
        for cat, total in cats.items():
            assert 0 <= VALID_TEACHER_ZH_MATRIX[tn][cat] <= total
    va_cat_sums = {c: sum(m[c] for m in VALID_TEACHER_MATRIX.values()) for c in ("#N/A", "#VALUE!", "#DIV/0!", "#NAME?", "#REF!", "no_error")}
    assert va_cat_sums == {"#N/A": 25, "#VALUE!": 20, "#DIV/0!": 20, "#NAME?": 10, "#REF!": 6, "no_error": 9}
    assert sum(VALID_NL_ZH_QUOTAS.values()) == 14  # total valid zh = 18 + 14 = 32 (17.8%)

    # Dry run: exact 18 teacher cases (6 each)
    assert sum(sum(c.values()) for c in DRY_RUN_TEACHER_MATRIX.values()) == 18

    # Chinese question validation & blank cue detection
    assert _validate_teacher_question("查询表格里 Vancouver 那行的上座人数，不要报错误。", '=VLOOKUP("Vancouver",B2:F14,5,FALSE)', lang="zh")
    assert not _validate_teacher_question("Find attendance for Vancouver.", '=VLOOKUP("Vancouver",B2:F14,5,FALSE)', lang="zh")
    assert BLANK_CUE_RE.search("如果分母为 0 请直接留空，不要显示错误。")

LING_TARGET_REGEX = (
    r"^model\.layers\.\d+\.attention\."
    r"(q_proj|k_proj|v_proj|o_proj|q_a_proj|q_b_proj|kv_a_proj_with_mqa|kv_b_proj|dense|g_proj)$"
    r"|^model\.layers\.\d+\.mlp\.(?:shared_experts\.)?(gate_proj|up_proj|down_proj)$"
)


def test_extract_json_object_variants():
    assert extract_json_object('{"bad": "=A1/0", "gold": "=IF(B1=0,0,A1/B1)"}')["bad"] == "=A1/0"
    assert extract_json_object('<think>plan</think>\n```json\n{"a": 1}\n```') == {"a": 1}
    assert extract_json_object('Here is the JSON:\n{"x": "ok"}\nThanks!') == {"x": "ok"}
    assert extract_json_object("not json at all") is None


def test_teacher_question_and_edit_guardrails():
    assert _validate_teacher_question("Find the total sales for North region.", "=SUMIF(A2:A5,\"North\",B2:B5)")
    assert not _validate_teacher_question("Fix =SUM(A2:A5) in Z100.", "=SUM(A2:A5)")
    assert not _validate_teacher_question("short", "=SUM(A2:A5)")

    ctx = {
        "sheets": {
            "Sheet1": {
                "cells": {
                    "A1": {"t": "s", "v": "Item"},
                    "B1": {"t": "s", "v": "Qty"},
                    "A2": {"t": "s", "v": "Apple"},
                    "B2": {"t": "n", "v": 10},
                }
            }
        },
        "sheetNames": ["Sheet1"],
    }
    edited = _apply_teacher_edits(ctx, {"B2": {"t": "n", "v": 0}}, max_row=2, max_col=2)
    assert edited is not None and edited["sheets"]["Sheet1"]["cells"]["B2"]["v"] == 0
    # Header row edit or out-of-bounds edit must be rejected.
    assert _apply_teacher_edits(ctx, {"B1": {"t": "n", "v": 0}}, max_row=2, max_col=2) is None
    assert _apply_teacher_edits(ctx, {"C2": {"t": "n", "v": 0}}, max_row=2, max_col=2) is None


def test_ling_lora_target_regex_excludes_routed_experts():
    should_match = [
        "model.layers.0.attention.q_proj",
        "model.layers.0.attention.o_proj",
        "model.layers.3.attention.q_a_proj",
        "model.layers.3.attention.kv_a_proj_with_mqa",
        "model.layers.3.attention.dense",
        "model.layers.5.attention.g_proj",
        "model.layers.0.mlp.gate_proj",
        "model.layers.1.mlp.shared_experts.up_proj",
        "model.layers.23.mlp.shared_experts.down_proj",
    ]
    should_skip = [
        "lm_head",
        "model.layers.1.mlp.experts.0.gate_proj",
        "model.layers.12.mlp.experts.99.down_proj",
        "model.layers.1.attention.f_proj",
        "model.layers.1.attention.b_proj",
    ]
    for name in should_match:
        assert re.fullmatch(LING_TARGET_REGEX, name), f"Expected match: {name}"
    for name in should_skip:
        assert not re.fullmatch(LING_TARGET_REGEX, name), f"Expected skip: {name}"
