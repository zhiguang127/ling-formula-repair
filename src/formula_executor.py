"""Offline formula evaluation in an isolated, time- and memory-bounded Node process."""

import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from time import perf_counter
from openpyxl.formula.tokenizer import Tokenizer, TokenizerError

from .dataset_loader import (
    InputIssue,
    bounded_address,
    excel_formula,
    function_calls,
    load_table,
)

HERE = Path(__file__).resolve().parent
# Reject workbook I/O, dynamic external references, and nondeterministic inputs.
NETWORK = {
    "WEBSERVICE",
    "HYPERLINK",
    "RTD",
    "DDE",
    "CALL",
    "REGISTER.ID",
    "EXEC",
    "EVALUATE",
    "INDIRECT",
    "IMAGE",
    "STOCKHISTORY",
    "PY",
    "SQL.REQUEST",
    "FILTERXML",
    "ENCODEURL",
}
VOLATILE = {"RAND", "RANDBETWEEN", "RANDARRAY", "TODAY", "NOW"}


@dataclass
class ExecutionResult:
    status: str
    value: object = None
    error_type: str | None = None
    elapsed_ms: float = 0
    engine_ms: float | None = None
    table_loaded: bool = False
    detail: str = ""
    unsupported: tuple = ()
    engine: str = "HyperFormula 3.5.0"

    def as_dict(self):
        return asdict(self)


def inspect_formula(text):
    if len(text) > 8192:
        raise InputIssue("resource_limit", "Formula exceeds Excel length limit")
    tokens = set(function_calls(text))
    # Mask literal strings so a search criterion containing brackets is still usable.
    code = re.sub(r'"(?:[^"]|"")*"', '""', text)
    if any(c in code for c in ("[", "]", "|", "\\", "://")):
        raise InputIssue("blocked", "External, structured or DDE reference")
    blocked = tokens & NETWORK
    if blocked or any(f.startswith(("CUBE", "_XLL.", "_XLUDF.")) for f in tokens):
        raise InputIssue(
            "blocked",
            "External or dynamic function: " + ", ".join(sorted(blocked or tokens)),
        )
    if tokens & VOLATILE:
        raise InputIssue(
            "unsupported", "Volatile formula is ineligible for deterministic scoring"
        )
    axes = re.search(r"(?i)(?:\$?[A-Z]{1,3}:\$?[A-Z]{1,3}|\$?\d+:\$?\d+)\b", code)
    if axes and tokens & {"ROWS", "COLUMNS", "COUNTBLANK", "ROW", "COLUMN", "SEQUENCE"}:
        raise InputIssue(
            "unsupported", "Whole-axis dimensions differ in the bounded grid"
        )
    if "FILTER" in tokens and tokens & {"IFNA", "ISNA", "ERROR.TYPE"}:
        raise InputIssue(
            "unsupported",
            "Empty FILTER error type differs between Excel and HyperFormula",
        )
    return tokens


def portable_spelling(text):
    """Remove OOXML transport namespaces only from function tokens, preserving string literals."""
    if "_xlfn." not in text.lower() and "_xlws." not in text.lower():
        return text
    try:
        tokens = Tokenizer(text)
        for token in tokens.items:
            if token.type == "FUNC" and token.subtype == "OPEN":
                token.value = re.sub(
                    r"^(?:_xlfn\.|_xlws\.)+", "", token.value, flags=re.I
                )
        return tokens.render()
    except (ValueError, IndexError, TokenizerError) as exc:
        raise InputIssue(
            "unsupported", "Cannot decode OOXML function namespace"
        ) from exc


def target_parts(target, names):
    if not isinstance(target, str):
        raise InputIssue("invalid_target", "Expected A1 or Sheet!A1")
    if "!" in target:
        name, address = target.rsplit("!", 1)
        if name.startswith("'") and name.endswith("'"):
            name = name[1:-1].replace("''", "'")
        sheet = next((n for n in names if n.casefold() == name.casefold()), None)
    else:
        sheet, address = next(iter(names)), target
    if sheet is None:
        raise InputIssue("invalid_target", "Unknown target worksheet")
    row, col = bounded_address(address.replace("$", "").upper())
    return sheet, row - 1, col - 1


def execute_formula(
    table_context, target_cell: str, formula: str, *, timeout=8.0
) -> ExecutionResult:
    start = perf_counter()

    def remaining():
        seconds = timeout - (perf_counter() - start)
        if seconds <= 0:
            raise TimeoutError("Execution deadline exceeded")
        return seconds

    loaded = False
    try:
        remaining()
        if isinstance(table_context, (str, Path)):
            if str(table_context).startswith(("//", "\\\\")) or "://" in str(
                table_context
            ):
                raise InputIssue("blocked", "Only local .xlsx paths are supported")
            # Read OOXML in a killable, data-only Python process. Office never opens the input.
            raw = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "src.read_workbook",
                    str(Path(table_context).resolve()),
                ],
                cwd=HERE.parent,
                capture_output=True,
                timeout=remaining(),
            )
            if raw.returncode:
                raise InputIssue(
                    "load_error", raw.stderr.decode("utf-8", "replace")[-400:]
                )
            decoded = json.loads(raw.stdout)
            if "error" in decoded:
                raise InputIssue(decoded["status"], decoded["error"])
            table = decoded["table"]
        else:
            table = load_table(table_context)
        loaded = True
        sheet, row, col = target_parts(target_cell, table)
        formula = portable_spelling(excel_formula(formula))
        calls = inspect_formula(formula)
        for cells in table.values():
            for pair in cells.values():
                kind, value = pair
                if kind == "f":
                    pair[1] = portable_spelling(value)
                    calls |= inspect_formula(pair[1])
        node = shutil.which("node")
        if not node:
            raise InputIssue("engine_unavailable", "Node.js 22+ is required")
        worker = HERE / "hf_worker.cjs"
        flags = [
            "--permission",
            f"--allow-fs-read={HERE}",
            f"--allow-fs-read={HERE.parent / 'node_modules'}",
        ]
        for entry in os.environ.get("NODE_PATH", "").split(os.pathsep):
            if entry:
                flags.append(f"--allow-fs-read={Path(entry).resolve()}")
        data = json.dumps(
            dict(
                table=table,
                sheet=sheet,
                row=row,
                col=col,
                formula=formula,
                calls=sorted(calls),
            ),
            ensure_ascii=False,
            allow_nan=False,
        ).encode("utf-8")
        if len(data) > 16 * 1024 * 1024:
            raise InputIssue("resource_limit", "Evaluation request exceeds 16 MiB")
        env = {
            k: v
            for k, v in os.environ.items()
            if k.upper()
            in {
                "SYSTEMROOT",
                "WINDIR",
                "PATH",
                "NODE_PATH",
                "TEMP",
                "TMP",
                "LANG",
                "LC_ALL",
            }
        }
        proc = subprocess.run(
            [node, *flags, "--max-old-space-size=192", str(worker)],
            input=data,
            capture_output=True,
            timeout=remaining(),
            env=env,
        )
        if proc.returncode:
            stderr = proc.stderr.decode("utf-8", "replace")
            raise InputIssue(
                "engine_unavailable"
                if "MODULE_NOT_FOUND" in stderr
                else "engine_error",
                stderr[-450:],
            )
        result = ExecutionResult(**json.loads(proc.stdout), table_loaded=loaded)
    except (TimeoutError, subprocess.TimeoutExpired):
        result = ExecutionResult(
            "timeout", table_loaded=loaded, detail="Wall-clock deadline exceeded"
        )
    except InputIssue as exc:
        result = ExecutionResult(exc.status, table_loaded=loaded, detail=str(exc))
    except (
        TypeError,
        ValueError,
        KeyError,
        OSError,
        AttributeError,
        IndexError,
        OverflowError,
    ) as exc:
        result = ExecutionResult(
            "engine_error" if loaded else "load_error",
            table_loaded=loaded,
            detail=str(exc),
        )
    result.elapsed_ms = round((perf_counter() - start) * 1000, 3)
    return result
