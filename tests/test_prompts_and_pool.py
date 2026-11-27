import pytest

from evaluation.metrics import same_value
from src.formula_executor import FormulaExecutorPool, execute_formula
from src.prompts import build_messages, extract_formula, serialize_table

TABLE = {
    "sheets": {
        "Sheet1": {
            "cells": {
                "A1": {"t": "s", "v": "Item"},
                "B1": {"t": "s", "v": "Price"},
                "C1": {"t": "s", "v": "Note"},
                "A2": {"t": "s", "v": "Apple"},
                "B2": {"t": "n", "v": "1.5"},
                "C2": {"t": "s", "v": "10"},
                "A3": {"t": "s", "v": "Pear"},
                "B3": {"t": "n", "v": "nan"},
                "C3": {"t": "e", "v": "#N/A"},
            }
        }
    }
}


def test_executor_pool_matches_single_shot():
    formulas = [
        "=SUM(B2:B3)",
        "=B2/0",
        "=SUMM(B2:B3)",
        "=FILTER(A2:A3,B2:B3>0)",
        '=HYPERLINK("about:blank")',
        "=CHOOSECOLS(A2:B3,1)",
    ]
    with FormulaExecutorPool(workers=2) as pool:
        for formula in formulas:
            single = execute_formula(TABLE, "Z100", formula)
            pooled = pool.execute(TABLE, "Z100", formula)
            assert pooled.status == single.status
            assert pooled.error_type == single.error_type
            assert same_value(pooled.value, single.value)
        assert pool.execute(TABLE, "Z100", "=1", timeout=0.0001).status == "timeout"
        # Pool remains healthy after a worker timeout.
        assert pool.execute(TABLE, "Z100", "=B2*2").value == 3


def test_serialize_table_and_anti_leakage():
    grid = serialize_table(TABLE)
    assert "| Row | A | B | C |" in grid
    assert '"10" [text]' in grid
    assert "<ERROR:#N/A>" in grid
    assert "nan" not in grid

    case = {
        "id": "silent:demo",
        "table": TABLE,
        "question": "Find the highest price",
        "target": "Z100",
        "bad": "MIN(B2:B3)",
        "gold": "=MAX(B2:B3)",
        "error": "silent_aggregate",
        "explanation": "DO_NOT_LEAK_EXPLANATION",
    }
    repair_msgs = build_messages(case, mode="repair")
    full_repair = repair_msgs[0]["content"] + "\n" + repair_msgs[1]["content"]
    assert "Current formula: =MIN(B2:B3)" in full_repair
    assert "silent_aggregate" not in full_repair
    assert "DO_NOT_LEAK_EXPLANATION" not in full_repair
    assert "MAX(B2:B3)" not in full_repair

    regen_msgs = build_messages(case, mode="regenerate")
    full_regen = regen_msgs[0]["content"] + "\n" + regen_msgs[1]["content"]
    assert "MIN(B2:B3)" not in full_regen
    assert "Observed Excel error" not in full_regen

    runtime_case = dict(case, error="#DIV/0!")
    runtime_text = build_messages(runtime_case, mode="repair")[1]["content"]
    assert "Observed Excel error: #DIV/0!" in runtime_text


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("=SUM(B2:B4)", "=SUM(B2:B4)"),
        ("<think>Check B2 and C2.</think>\n=IF(B2=0,0,C2/B2)", "=IF(B2=0,0,C2/B2)"),
        ("<think>truncated reasoning without end tag", None),
        ("```excel\n=VLOOKUP(\"Bananas\", A2:B4, 2, FALSE)\n```", "=VLOOKUP(\"Bananas\", A2:B4, 2, FALSE)"),
        ("Corrected formula: `=B2*C2`", "=B2*C2"),
        ('{"formula": "=MAX(F2:F10)"}', "=MAX(F2:F10)"),
        ("SUM(A1:A5)", "=SUM(A1:A5)"),
    ],
)
def test_extract_formula(raw, expected):
    assert extract_formula(raw) == expected


def test_extract_formula_thinking_in_prompt():
    assert extract_formula("Step 1: check B2.\n</think>\n=B2*C2", thinking_in_prompt=True) == "=B2*C2"
    assert extract_formula("Step 1: maybe =B2*C2 truncated...", thinking_in_prompt=True) is None
