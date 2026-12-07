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

    explain_msgs = build_messages(case, mode="repair_explain")
    full_explain = explain_msgs[0]["content"] + "\n" + explain_msgs[1]["content"]
    assert "Explanation:" in explain_msgs[0]["content"]
    assert "Formula:" in explain_msgs[0]["content"]
    assert "Current formula: =MIN(B2:B3)" in full_explain
    assert "silent_aggregate" not in full_explain
    assert "DO_NOT_LEAK_EXPLANATION" not in full_explain
    assert "MAX(B2:B3)" not in full_explain


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("=SUM(B2:B4)", "=SUM(B2:B4)"),
        ("<think>Check B2 and C2.</think>\n=IF(B2=0,0,C2/B2)", "=IF(B2=0,0,C2/B2)"),
        ("<think>truncated reasoning without end tag", None),
        ("```excel\n=VLOOKUP(\"Bananas\", A2:B4, 2, FALSE)\n```", "=VLOOKUP(\"Bananas\", A2:B4, 2, FALSE)"),
        ("Corrected formula: `=B2*C2`", "=B2*C2"),
        ("Explanation: The divisor B3 is 0, causing #DIV/0!. Wrap the division in IFERROR.\nFormula: =IFERROR(B2/B3,\"\")", '=IFERROR(B2/B3,"")'),
        ("Explanation: 原公式误用 MIN 代替 MAX。\nFormula: `=MAX(B2:B3)`", "=MAX(B2:B3)"),
        ("Explanation: Current formula is\n=B2/B3 which divides by zero.\nFormula: =IF(B3=0,\"\",B2/B3)", '=IF(B3=0,"",B2/B3)'),
        ('{"formula": "=MAX(F2:F10)"}', "=MAX(F2:F10)"),
        ("SUM(A1:A5)", "=SUM(A1:A5)"),
    ],
)
def test_extract_formula(raw, expected):
    assert extract_formula(raw) == expected


def test_extract_formula_thinking_in_prompt():
    assert extract_formula("Step 1: check B2.\n</think>\n=B2*C2", thinking_in_prompt=True) == "=B2*C2"
    assert extract_formula("Step 1: maybe =B2*C2 truncated...", thinking_in_prompt=True) is None


def test_executor_calls_isolation_and_closed_guard():
    # Overwritten target formula (=NOW()) and unrelated =ROW() must not pollute candidate verdict.
    t = {
        "sheets": {
            "Sheet1": {
                "cells": {
                    "A1": {"t": "n", "v": 3},
                    "A2": {"t": "n", "v": 7},
                    "B1": {"t": "f", "v": "=ROW()"},
                    "C1": {"t": "f", "v": "=NOW()"},
                }
            }
        }
    }
    # Overwriting C1 (=NOW()) with a clean formula must succeed.
    res_overwrite = execute_formula(t, "C1", "=SUM(A1:A2)")
    assert res_overwrite.status == "ok" and res_overwrite.value == 10
    # Unrelated B1 (=ROW()) must not break a clean FILTER spill at D1.
    t_no_volatile = {
        "sheets": {
            "Sheet1": {
                "cells": {
                    "A1": {"t": "n", "v": 3},
                    "A2": {"t": "n", "v": 7},
                    "B1": {"t": "f", "v": "=ROW()"},
                }
            }
        }
    }
    with FormulaExecutorPool(workers=1) as pool:
        res_spill = pool.execute(t_no_volatile, "D1", "=FILTER(A1:A2,A1:A2>0)")
        assert res_spill.status == "ok" and res_spill.value == [[3], [7]]
    # Pool raises cleanly after close instead of spawning orphan workers.
    with pytest.raises(RuntimeError, match="closed"):
        pool.execute(t_no_volatile, "D1", "=1")


def test_prompts_formula_escape_and_reference_guided_slicing():
    t_pipe = {
        "sheets": {
            "Sheet1": {
                "cells": {
                    "A1": {"t": "s", "v": "Expr"},
                    "A2": {"t": "f", "v": '="a|b\nc"'},
                }
            }
        }
    }
    grid = serialize_table(t_pipe)
    assert r'="a\|b\nc"' in grid

    # Large 80-row sheet: bad references row 50, which must survive max_rows=40 slicing.
    cells_80 = {"A1": {"t": "s", "v": "Name"}, "B1": {"t": "s", "v": "Num"}, "C1": {"t": "s", "v": "Den"}}
    for r in range(2, 81):
        cells_80[f"A{r}"] = {"t": "s", "v": f"Item{r}"}
        cells_80[f"B{r}"] = {"t": "n", "v": r * 10}
        cells_80[f"C{r}"] = {"t": "n", "v": 0 if r == 50 else 2}
    case_80 = {
        "id": "large:1",
        "table": {"sheets": {"Sheet1": {"cells": cells_80}}},
        "question": "Fix the ratio on row 50.",
        "target": "D50",
        "bad": "=B50/C50",
        "gold": '=IF(C50=0,"",B50/C50)',
        "error": "#DIV/0!",
    }
    msg = build_messages(case_80, mode="repair")[1]["content"]
    assert "| 1 | Name | Num | Den |" in msg
    assert "| 49 | Item49 |" in msg
    assert "| 50 | Item50 | 500 | 0 |" in msg
    assert "| 51 | Item51 |" in msg
    assert "| ... |" in msg

    # Wide sparse 16-column sheet: only N and P populated -> drop 14 empty filler columns.
    sparse_table = {
        "sheets": {
            "Arrow": {
                "cells": {
                    "N26": {"t": "s", "v": "Go"},
                    "P25": {"t": "n", "v": 5},
                }
            }
        }
    }
    sparse_grid = serialize_table(sparse_table, focus_rows={25, 26}, focus_cols={14, 16})
    assert "| Row | N | P |" in sparse_grid
    assert "| A |" not in sparse_grid


def test_select_checkpoint_promote_and_mode_guard(tmp_path):
    import json
    from scripts.select_checkpoint import _pred_is_complete, _pred_path_for, promote_adapter

    ckpt = tmp_path / "checkpoints" / "checkpoint-200"
    ckpt.mkdir(parents=True)
    (ckpt / "adapter_config.json").write_text('{"r": 16}', encoding="utf-8")
    (ckpt / "adapter_model.safetensors").write_bytes(b"weights")
    (ckpt / "trainer_state.json").write_text('{"global_step": 200}', encoding="utf-8")
    (ckpt / "optimizer.pt").write_bytes(b"heavy-optimizer")
    (ckpt / "rng_state_0.pth").write_bytes(b"rng")
    (ckpt / "scheduler.pt").write_bytes(b"sched")
    (ckpt / "training_args.bin").write_bytes(b"args")

    dst = tmp_path / "selected_adapter"
    promote_adapter(ckpt, dst)
    assert (dst / "adapter_config.json").exists()
    assert (dst / "adapter_model.safetensors").exists()
    assert (dst / "trainer_state.json").exists()
    for excluded in ("optimizer.pt", "rng_state_0.pth", "scheduler.pt", "training_args.bin"):
        assert not (dst / excluded).exists()

    # Promoting a missing checkpoint must fail WITHOUT wiping existing selected_adapter.
    with pytest.raises(SystemExit):
        promote_adapter(tmp_path / "checkpoints" / "checkpoint-999", dst)
    assert (dst / "adapter_model.safetensors").read_bytes() == b"weights"

    # Mode-aware completion check prevents reusing repair outputs for repair_explain.
    out_dir = tmp_path / "ckpt_selection"
    out_dir.mkdir()
    pred_r = _pred_path_for(out_dir, "checkpoint-200", "ood", "repair", allow_legacy=False)
    pred_e = _pred_path_for(out_dir, "checkpoint-200", "ood", "repair_explain", allow_legacy=False)
    assert pred_r != pred_e
    pred_r.write_text('{"id":"1","formula":"=1"}\n', encoding="utf-8")
    pred_r.with_suffix(".meta.json").write_text(json.dumps({"mode": "repair"}), encoding="utf-8")
    assert _pred_is_complete(pred_r, "repair") == (True, None)
    assert _pred_is_complete(pred_r, "repair_explain") == (False, "repair")


def test_run_inference_helpers(tmp_path):
    import json
    from scripts.run_inference import aggregate_run_totals, completion_len, sort_by_prompt_length

    # completion_len is invariant to pad_token_id == eos_token_id vs distinct pad_token_id.
    assert completion_len([10, 20, 2, 2, 2], eos_token_id=2, pad_token_id=2) == 3
    assert completion_len([10, 20, 2, 0, 0], eos_token_id=2, pad_token_id=0) == 3
    assert completion_len([10, 20, 30], eos_token_id=[2, 99], pad_token_id=0) == 3
    assert completion_len([10, 99, 20], eos_token_id=[2, 99], pad_token_id=0) == 2

    items = [({"id": "b"}, "x" * 50), ({"id": "a"}, "x" * 10), ({"id": "c"}, "x" * 10)]
    ordered = sort_by_prompt_length(items)
    assert [c["id"] for c, _ in ordered] == ["a", "c", "b"]

    pred = tmp_path / "out.jsonl"
    det = tmp_path / "out.details.jsonl"
    pred.write_text('{"id":"1","formula":"=1"}\n{"id":"2","formula":null}\n', encoding="utf-8")
    det.write_text(
        json.dumps({"id": "1", "prompt_tokens": 100, "completion_tokens": 12}) + "\n"
        + json.dumps({"id": "2", "prompt_tokens": 80, "completion_tokens": 5}) + "\n",
        encoding="utf-8",
    )
    assert aggregate_run_totals(pred, det) == (1, 180, 17)
