"""Typed execution comparison and metrics on a fixed, candidate-independent panel."""

import math
from collections import defaultdict


def same_value(left, right):
    if isinstance(left, bool) or isinstance(right, bool):
        return type(left) is type(right) and left == right
    if isinstance(left, (float, int)) and isinstance(right, (float, int)):
        return (
            math.isfinite(left)
            and math.isfinite(right)
            and math.isclose(left, right, rel_tol=1e-9, abs_tol=1e-9)
        )
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(
            same_value(a, b) for a, b in zip(left, right)
        )
    return type(left) is type(right) and left == right


def fraction(n, d):
    return {"n": n, "d": d, "rate": n / d if d else None}


def agreement(a, b):
    if a["status"] == b["status"] == "ok":
        return same_value(a["value"], b["value"])
    return (
        a["status"] == b["status"] == "excel_error"
        and a["error_type"] == b["error_type"]
    )


def score(rows):
    """Each row contains the original and, optionally, at least two distinct variants."""
    per_error = defaultdict(list)
    counts = defaultdict(int)
    unresolved = {
        "unsupported",
        "timeout",
        "engine_error",
        "engine_unavailable",
        "blocked",
        "load_error",
        "unsupported_workbook",
        "resource_limit",
        "invalid_target",
        "parse_error",
    }
    for r in rows:
        counts["all"] += 1
        counts["exact"] += r["prediction"] == r["reference"]
        tests = r["runs"]
        if not tests:
            raise ValueError("Missing original workbook execution")
        g, p = tests[0]["gold"], tests[0]["pred"]
        counts["success"] += p["status"] == "ok"
        counts["missing"] += p["status"] == "missing_prediction"
        counts["unevaluated_predictions"] += p["status"] in unresolved
        if g["status"] == "ok":
            correct = p["status"] == "ok" and same_value(g["value"], p["value"])
            counts["eligible"] += 1
            counts["correct"] += correct
            bucket = per_error[r["error"]]
            if p["status"] in unresolved:
                counts["eligible_unresolved"] += 1
            else:
                bucket.append(correct)
        if len(tests) >= 3 and all(t["gold"]["status"] == "ok" for t in tests):
            counts["multi_eligible"] += 1
            mismatched = any(
                t["pred"]["status"] not in unresolved
                and not (
                    t["pred"]["status"] == "ok"
                    and same_value(t["pred"]["value"], t["gold"]["value"])
                )
                for t in tests
            )
            if not mismatched:
                if any(t["pred"]["status"] in unresolved for t in tests):
                    counts["multi_unresolved"] += 1
                else:
                    counts["multi_correct"] += 1
    return dict(
        exact_match=fraction(counts["exact"], counts["all"]),
        execution_success_rate=fraction(
            counts["success"], counts["all"] - counts["unevaluated_predictions"]
        ),
        execution_accuracy=fraction(
            counts["correct"], counts["eligible"] - counts["eligible_unresolved"]
        ),
        multi_test_execution_accuracy=fraction(
            counts["multi_correct"],
            counts["multi_eligible"] - counts["multi_unresolved"],
        ),
        execution_coverage=fraction(
            counts["all"] - counts["unevaluated_predictions"], counts["all"]
        ),
        fixed_panel_success_lower_bound=fraction(counts["success"], counts["all"]),
        fixed_panel_accuracy_lower_bound=fraction(
            counts["correct"], counts["eligible"]
        ),
        fixed_panel_accuracy_upper_bound=fraction(
            counts["correct"] + counts["eligible_unresolved"], counts["eligible"]
        ),
        fixed_panel_multi_lower_bound=fraction(
            counts["multi_correct"], counts["multi_eligible"]
        ),
        fixed_panel_multi_upper_bound=fraction(
            counts["multi_correct"] + counts["multi_unresolved"],
            counts["multi_eligible"],
        ),
        per_error_accuracy={
            k: fraction(sum(v), len(v)) for k, v in sorted(per_error.items())
        },
        gold_ineligible=counts["all"] - counts["eligible"],
        missing_predictions=counts["missing"],
        unevaluated_predictions=counts["unevaluated_predictions"],
    )
