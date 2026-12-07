"""Leak-free table serialization, prompt construction, and formula extraction."""

from __future__ import annotations

import json
import re
from openpyxl.utils.cell import column_index_from_string, coordinate_to_tuple, get_column_letter

from .dataset_loader import NUMERIC, excel_formula, load_table

SYSTEM_REPAIR = (
    "You are an expert Excel formula repair assistant. "
    "Given a spreadsheet table, the user's calculation request, a target cell, and the user's current formula, "
    "output ONLY the corrected Excel formula starting with '=' that can be placed directly into the target cell. "
    "Fix both Excel runtime errors (such as #DIV/0!, #NAME?, #N/A, #VALUE!, #REF!) and silent logic errors "
    "(where the formula returns a value without error, but violates the user's intent on the table or updated values). "
    "Output ONLY the single formula starting with '=', with no explanation, no markdown, and no extra text."
)

SYSTEM_REPAIR_EXPLAIN = (
    "You are an expert Excel formula repair assistant. "
    "Given a spreadsheet table, the user's calculation request, a target cell, and the user's current formula, "
    "briefly diagnose the issue (either an Excel runtime error such as #DIV/0!, #NAME?, #N/A, #VALUE!, #REF!, "
    "or a silent logic error where the formula runs without error but violates the user's intent, or confirm it is already correct) "
    "and provide the minimal corrected Excel formula starting with '=' that can be placed directly into the target cell. "
    "Respond in EXACTLY two lines with no markdown fences or extra text:\n"
    "Explanation: <1-2 concise sentences diagnosing the cause and minimal fix>\n"
    "Formula: <=corrected Excel formula>"
)

SYSTEM_REGENERATE = (
    "You are an expert Excel formula assistant. "
    "Given a spreadsheet table, the user's calculation request, and a target cell, "
    "output ONLY a single valid Excel formula starting with '=' that satisfies the user's request and can be placed "
    "directly into the target cell. "
    "Output ONLY the single formula starting with '=', with no explanation, no markdown, and no extra text."
)

_EXCEL_RUNTIME_ERRORS = {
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


_CELL_REF_RE = re.compile(r"(?<![A-Za-z0-9_])\$?([A-Za-z]{1,3})\$?([1-9]\d{0,6})(?![A-Za-z0-9_(])")
_COL_RANGE_RE = re.compile(r"(?<![A-Za-z0-9_])\$?([A-Za-z]{1,3}):\$?([A-Za-z]{1,3})(?![A-Za-z0-9_(])")


def _escape_md_cell(value) -> str:
    return str(value).replace("\r\n", "\\n").replace("\n", "\\n").replace("|", "\\|")


def _extract_formula_focus(*texts: str | None) -> tuple[set[int], set[int]]:
    """Extract referenced 1-based row and column indices from formulas/targets (ignoring string literals)."""
    rows: set[int] = set()
    cols: set[int] = set()
    for raw in texts:
        if not isinstance(raw, str) or not raw.strip():
            continue
        code = re.sub(r'"(?:[^"]|"")*"', '""', raw)
        for col_s, row_s in _CELL_REF_RE.findall(code):
            try:
                c_idx = column_index_from_string(col_s.upper())
            except ValueError:
                continue
            r_idx = int(row_s)
            if 1 <= c_idx <= 512 and 1 <= r_idx <= 10000:
                cols.add(c_idx)
                rows.add(r_idx)
        for c1_s, c2_s in _COL_RANGE_RE.findall(code):
            try:
                c1 = column_index_from_string(c1_s.upper())
                c2 = column_index_from_string(c2_s.upper())
            except ValueError:
                continue
            lo, hi = min(c1, c2), max(c1, c2)
            if 1 <= lo and hi <= 512 and (hi - lo) <= 20:
                cols.update(range(lo, hi + 1))
    return rows, cols


def _select_rows(max_r: int, max_rows: int, focus_rows: set[int] | None) -> list[int | None]:
    if max_r <= max_rows:
        return list(range(1, max_r + 1))
    valid_focus = sorted(r for r in (focus_rows or ()) if 1 <= r <= max_r)
    if not valid_focus:
        head = max_rows - 10
        return list(range(1, head + 1)) + [None] + list(range(max_r - 9, max_r + 1))

    kept: set[int] = {1}
    focus_budget = max(1, max_rows // 2)
    # Prioritize exact referenced rows first, then +/-1 and +/-2 neighbors.
    focus_ordered: list[int] = []
    for dist in (0, 1, 2):
        for r in valid_focus:
            for nr in (r,) if dist == 0 else (r - dist, r + dist):
                if 1 <= nr <= max_r and nr not in kept and nr not in focus_ordered:
                    focus_ordered.append(nr)
    for r in focus_ordered:
        if len(kept) >= 1 + focus_budget:
            break
        kept.add(r)

    rem = max(0, max_rows - len(kept))
    tail_target = min(10, max(1, rem // 3)) if rem > 0 else 0
    head_target = rem - tail_target
    added_head = 0
    for r in range(2, max_r + 1):
        if added_head >= head_target:
            break
        if r not in kept:
            kept.add(r)
            added_head += 1
    added_tail = 0
    for r in range(max_r, 1, -1):
        if added_tail >= tail_target:
            break
        if r not in kept:
            kept.add(r)
            added_tail += 1
    # Fill any leftover slots from the top if head/tail overlapped focus.
    for r in range(2, max_r + 1):
        if len(kept) >= max_rows:
            break
        kept.add(r)

    ordered = sorted(kept)
    out: list[int | None] = []
    for idx, r in enumerate(ordered):
        if idx > 0 and r > ordered[idx - 1] + 1:
            out.append(None)
        out.append(r)
    return out


def _format_cell(kind: str, value) -> str:
    if kind == "n":
        if isinstance(value, float) and value.is_integer():
            return str(int(value))
        return repr(value) if isinstance(value, float) else str(value)
    if kind == "b":
        return "TRUE" if value else "FALSE"
    if kind == "f":
        return _escape_md_cell(value)
    if kind == "e":
        return f"<ERROR:{value}>"
    # Text cell: highlight numeric/boolean/formula-looking strings so type mismatches are visible.
    text = _escape_md_cell(value)
    stripped = text.strip()
    looks_ambiguous = (
        text != stripped
        or stripped == ""
        or stripped.startswith(("=", "#"))
        or stripped.upper() in {"TRUE", "FALSE"}
        or bool(NUMERIC.fullmatch(stripped))
    )
    return f'"{text}" [text]' if looks_ambiguous else text


def serialize_table(
    table_context,
    *,
    max_rows: int = 40,
    focus_rows: set[int] | None = None,
    focus_cols: set[int] | None = None,
    sparse_col_threshold: int = 10,
) -> str:
    """Serialize a normalized workbook into an explicit A1-coordinate Markdown grid.

    For large (>max_rows) or wide sparse (>sparse_col_threshold) sheets, preserves referenced
    rows (with +/-2 context) and skips empty columns while printing exact Excel A1 coordinates.
    """
    sheets = load_table(table_context)
    blocks: list[str] = []
    for sheet_name, cells in sheets.items():
        if not cells:
            blocks.append(f"Sheet: {sheet_name}\n(empty)")
            continue
        coords = {addr: coordinate_to_tuple(addr) for addr in cells}
        max_r = max(r for r, _ in coords.values())
        max_c = max(c for _, c in coords.values())
        grid: dict[tuple[int, int], str] = {
            coords[addr]: _format_cell(kind, val) for addr, (kind, val) in cells.items()
        }
        if max_c <= sparse_col_threshold:
            col_indices = list(range(1, max_c + 1))
        else:
            populated_cols = {c for _, c in coords.values()}
            ref_cols = {c for c in (focus_cols or ()) if 1 <= c <= max_c}
            col_indices = sorted(populated_cols | ref_cols)
        col_letters = [get_column_letter(c) for c in col_indices]
        lines = [f"Sheet: {sheet_name}"]
        lines.append("| Row | " + " | ".join(col_letters) + " |")
        lines.append("|---:|" + "|".join(["---"] * len(col_indices)) + "|")
        row_indices = _select_rows(max_r, max_rows, focus_rows)
        for r in row_indices:
            if r is None:
                lines.append("| ... | " + " | ".join(["..."] * len(col_indices)) + " |")
                continue
            vals = [grid.get((r, c), "") for c in col_indices]
            lines.append(f"| {r} | " + " | ".join(vals) + " |")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


def _visible_runtime_error(error_label: str | None) -> str | None:
    """Return the Excel runtime error code if legitimately observable, never benchmark category tags."""
    if not isinstance(error_label, str):
        return None
    cleaned = error_label.strip().upper()
    if cleaned in _EXCEL_RUNTIME_ERRORS or cleaned.startswith("#"):
        return cleaned
    return None


def build_messages(case: dict, *, mode: str = "repair") -> list[dict[str, str]]:
    """Build leak-free chat messages for 'repair', 'repair_explain', or 'regenerate' modes."""
    if mode not in {"repair", "repair_explain", "regenerate"}:
        raise ValueError(f"Unsupported prompt mode: {mode!r}")
    focus_sources = (case.get("bad"), case.get("target")) if mode in {"repair", "repair_explain"} else (case.get("target"),)
    focus_rows, focus_cols = _extract_formula_focus(*focus_sources)
    table_text = serialize_table(case["table"], focus_rows=focus_rows, focus_cols=focus_cols)
    question = str(case["question"]).strip()
    target = str(case["target"]).strip()
    parts = [
        f"Table:\n{table_text}",
        f"User request: {question}",
        f"Target cell: {target}",
    ]
    if mode in {"repair", "repair_explain"}:
        bad_formula = excel_formula(case["bad"])
        parts.append(f"Current formula: {bad_formula}")
        visible_err = _visible_runtime_error(case.get("error"))
        if visible_err:
            parts.append(f"Observed Excel error: {visible_err}")
        else:
            parts.append(
                "Observed Excel error: None (runs without an Excel error, check logic against the user request)"
            )
        if mode == "repair":
            parts.append("Corrected Excel formula:")
            system = SYSTEM_REPAIR
        else:
            parts.append("Respond with Explanation and Formula:")
            system = SYSTEM_REPAIR_EXPLAIN
    else:
        parts.append("Excel formula:")
        system = SYSTEM_REGENERATE
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": "\n\n".join(parts)},
    ]


def build_retry_messages(case: dict, attempt1_formula: str | None, exec_result: dict) -> list[dict[str, str]]:
    """Build a leak-free 2nd-turn sandbox feedback prompt after a failed Pass-1 formula."""
    msgs = build_messages(case, mode="repair")
    msgs.append({"role": "assistant", "content": attempt1_formula or "(no valid formula)"})
    status = exec_result.get("status")
    error_type = exec_result.get("error_type")
    detail = str(exec_result.get("detail") or "").strip()
    unsupported = [str(f) for f in (exec_result.get("unsupported") or ())]

    if attempt1_formula is None:
        header = "Your previous response did not contain a valid Excel formula starting with '='."
    elif status == "excel_error" and error_type:
        suffix = f" ({detail})" if detail else ""
        header = f"Your previous formula failed in Excel evaluation with error {error_type}{suffix}."
    elif status == "unsupported":
        fn_list = ", ".join(unsupported) if unsupported else (detail or "unsupported dialect")
        header = f"Your previous formula uses unsupported Excel function(s): {fn_list}."
    else:
        suffix = f": {detail}" if detail else ""
        header = f"Your previous formula failed in Excel evaluation ({status}{suffix})."

    hints = {
        "#NAME?": "Use standard Excel names (AVERAGE instead of AVG/AVE, SUM instead of ADD, PI() instead of PI, * instead of MULTIPLY), quote text literals, use cell ranges instead of header names, and never wrap #NAME? in IFERROR.",
        "#REF!": "Widen the lookup range to cover the return column or replace #REF! with valid cell references, and never wrap #REF! in IFERROR.",
        "#VALUE!": "Check numeric versus [text] operands, use SUMPRODUCT(r1,r2) instead of SUM(r1*r2), and use IF(ISNUMBER(...),...,...) or IFERROR(VALUE(...),0) instead of bare VALUE() on non-numeric text.",
        "#DIV/0!": 'Guard the entire division with IF(denom=0,"",num/denom) or IFERROR(num/denom,"") and never guard only the divisor.',
        "#N/A": 'Verify that the lookup key and range exist in the table and use IFERROR(...,"") only if the match is genuinely absent.',
    }
    if status == "unsupported":
        hint = "Replace the unsupported operations with standard Excel functions."
    else:
        hint = hints.get(error_type, "Check the Excel syntax and cell references against the table.")

    msgs.append(
        {
            "role": "user",
            "content": (
                f"{header}\n{hint}\n"
                "Output ONLY the corrected single Excel formula starting with '=', with no explanation."
            ),
        }
    )
    return msgs


def strip_thinking(text: str, *, thinking_in_prompt: bool = False) -> str:
    """Remove <think>...</think> blocks emitted by hybrid-reasoning models."""
    if not text:
        return ""
    if "</think>" in text:
        return text.rsplit("</think>", 1)[1].strip()
    # If output was truncated inside an unclosed <think> block (including when the chat template
    # opens <think> in the prompt), discard it so we do not parse reasoning scratchpad.
    if thinking_in_prompt or text.lstrip().startswith("<think>"):
        return ""
    return text.strip()


def extract_formula(raw_text: str, *, thinking_in_prompt: bool = False) -> str | None:
    """Extract a single Excel formula starting with '=' from model output."""
    text = strip_thinking(raw_text or "", thinking_in_prompt=thinking_in_prompt)
    if not text:
        return None
    # Unwrap fenced code block if present.
    fenced = re.findall(r"```(?:excel|formula|text|json)?\s*([\s\S]*?)```", text, flags=re.I)
    if fenced:
        text = fenced[-1].strip()
    # Handle JSON fallback such as {"formula": "=SUM(A1:A2)"}.
    if text.startswith("{") and text.endswith("}"):
        try:
            obj = json.loads(text)
            if isinstance(obj, dict) and isinstance(obj.get("formula"), str):
                text = obj["formula"].strip()
        except json.JSONDecodeError:
            pass
    # Priority 1: explicit "Formula: =..." line (used by repair_explain mode).
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    formula_labeled: list[str] = []
    for ln in lines:
        cleaned = ln.strip("`").strip()
        m = re.match(r"^(?:corrected\s+)?(?:excel\s+)?formula\s*[:：]\s*(.+)$", cleaned, flags=re.I)
        if m:
            candidate = m.group(1).strip().strip("`").strip()
            if candidate.startswith("="):
                formula_labeled.append(candidate)
            elif re.match(r"^[A-Za-z_][A-Za-z0-9_.]*\(.*\)$", candidate):
                formula_labeled.append("=" + candidate)
    if formula_labeled:
        return formula_labeled[-1]
    # Priority 2: direct formula line starting with '='.
    for ln in lines:
        cleaned = ln.strip("`").strip()
        if cleaned.startswith("="):
            return cleaned
    # Last resort: find inline backticked formula starting with '='.
    inline = re.findall(r"`(=[^`\n]+)`", text)
    if inline:
        return inline[-1].strip()
    # Or a single short line without '=' that looks like a bare function call (e.g., SUM(A1:A2)).
    if len(lines) == 1:
        single = lines[0].strip("`").strip()
        if re.match(r"^[A-Za-z_][A-Za-z0-9_.]*\(.*\)$", single):
            return "=" + single
    return None
