"""Leak-free table serialization, prompt construction, and formula extraction."""

from __future__ import annotations

import json
import re
from openpyxl.utils.cell import coordinate_to_tuple, get_column_letter

from .dataset_loader import NUMERIC, excel_formula, load_table

SYSTEM_REPAIR = (
    "You are an expert Excel formula repair assistant. "
    "Given a spreadsheet table, the user's calculation request, a target cell, and the user's current formula, "
    "output ONLY the corrected Excel formula starting with '=' that can be placed directly into the target cell. "
    "Fix both Excel runtime errors (such as #DIV/0!, #NAME?, #N/A, #VALUE!, #REF!) and silent logic errors "
    "(where the formula returns a value without error, but violates the user's intent on the table or updated values). "
    "Output ONLY the single formula starting with '=', with no explanation, no markdown, and no extra text."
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


def _format_cell(kind: str, value) -> str:
    if kind == "n":
        if isinstance(value, float) and value.is_integer():
            return str(int(value))
        return repr(value) if isinstance(value, float) else str(value)
    if kind == "b":
        return "TRUE" if value else "FALSE"
    if kind == "f":
        return str(value)
    if kind == "e":
        return f"<ERROR:{value}>"
    # Text cell: highlight numeric/boolean/formula-looking strings so type mismatches are visible.
    text = str(value).replace("\r\n", "\\n").replace("\n", "\\n").replace("|", "\\|")
    stripped = text.strip()
    looks_ambiguous = (
        text != stripped
        or stripped == ""
        or stripped.startswith(("=", "#"))
        or stripped.upper() in {"TRUE", "FALSE"}
        or bool(NUMERIC.fullmatch(stripped))
    )
    return f'"{text}" [text]' if looks_ambiguous else text


def serialize_table(table_context, *, max_rows: int = 40) -> str:
    """Serialize a normalized workbook into an explicit A1-coordinate Markdown grid."""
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
        col_letters = [get_column_letter(c) for c in range(1, max_c + 1)]
        lines = [f"Sheet: {sheet_name}"]
        lines.append("| Row | " + " | ".join(col_letters) + " |")
        lines.append("|---:|" + "|".join(["---"] * max_c) + "|")
        if max_r <= max_rows:
            row_indices = list(range(1, max_r + 1))
        else:
            head = max_rows - 10
            row_indices = list(range(1, head + 1)) + [None] + list(range(max_r - 9, max_r + 1))
        for r in row_indices:
            if r is None:
                lines.append("| ... | " + " | ".join(["..."] * max_c) + " |")
                continue
            vals = [grid.get((r, c), "") for c in range(1, max_c + 1)]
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
    """Build leak-free chat messages for 'repair' or 'regenerate' modes."""
    if mode not in {"repair", "regenerate"}:
        raise ValueError(f"Unsupported prompt mode: {mode!r}")
    table_text = serialize_table(case["table"])
    question = str(case["question"]).strip()
    target = str(case["target"]).strip()
    parts = [
        f"Table:\n{table_text}",
        f"User request: {question}",
        f"Target cell: {target}",
    ]
    if mode == "repair":
        bad_formula = excel_formula(case["bad"])
        parts.append(f"Current formula: {bad_formula}")
        visible_err = _visible_runtime_error(case.get("error"))
        if visible_err:
            parts.append(f"Observed Excel error: {visible_err}")
        else:
            parts.append(
                "Observed Excel error: None (runs without an Excel error, check logic against the user request)"
            )
        parts.append("Corrected Excel formula:")
        system = SYSTEM_REPAIR
    else:
        parts.append("Excel formula:")
        system = SYSTEM_REGENERATE
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": "\n\n".join(parts)},
    ]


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
    # Check lines for a direct formula.
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    for ln in lines:
        cleaned = ln.strip("`").strip()
        if cleaned.startswith("="):
            return cleaned
        m = re.match(r"^(?:corrected\s+)?(?:excel\s+)?formula\s*[:：]\s*(.+)$", cleaned, flags=re.I)
        if m:
            candidate = m.group(1).strip().strip("`").strip()
            if candidate.startswith("="):
                return candidate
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
