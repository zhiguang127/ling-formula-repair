"""Offline formula evaluation in an isolated, time- and memory-bounded Node process."""

import collections
from functools import lru_cache
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
from dataclasses import asdict, dataclass
from pathlib import Path
from time import perf_counter
from openpyxl.formula.tokenizer import Tokenizer, TokenizerError
from openpyxl.utils.cell import get_column_letter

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


@lru_cache(maxsize=4)
def _node_permission_flag(node: str) -> str:
    """Select the Node.js permission model flag across Linux/Windows Node 20–26 runtimes."""
    try:
        out = subprocess.check_output([node, "-v"], text=True, timeout=5).strip()
    except (OSError, subprocess.SubprocessError) as exc:
        raise InputIssue("engine_unavailable", f"Failed to probe Node.js version: {exc}") from exc
    m = re.match(r"^v?(\d+)\.(\d+)", out)
    if not m:
        return "--permission"
    ver = (int(m.group(1)), int(m.group(2)))
    if ver >= (22, 13):
        return "--permission"
    if ver >= (20, 0):
        return "--experimental-permission"
    raise InputIssue("engine_unavailable", f"Node.js >= 20 is required (found {out})")


def _node_cmd(daemon: bool = False):
    node = shutil.which("node")
    if not node:
        raise InputIssue("engine_unavailable", "Node.js 20+ (22.13+ recommended) is required")
    worker = HERE.resolve() / "hf_worker.cjs"
    allow_paths: list[str] = []
    for candidate in (HERE, HERE.resolve(), HERE.parent / "node_modules", (HERE.parent / "node_modules").resolve()):
        s = str(candidate)
        if s not in allow_paths:
            allow_paths.append(s)
    for entry in os.environ.get("NODE_PATH", "").split(os.pathsep):
        if entry:
            s = str(Path(entry).resolve())
            if s not in allow_paths:
                allow_paths.append(s)
    flags = [_node_permission_flag(node), *(f"--allow-fs-read={p}" for p in allow_paths)]
    cmd = [node, *flags, "--max-old-space-size=192", str(worker)]
    if daemon:
        cmd.append("--daemon")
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
            "TMPDIR",
            "LANG",
            "LC_ALL",
        }
    }
    return cmd, env


def _prepare_request(table_context, target_cell: str, formula: str, remaining):
    loaded = False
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
    target_a1 = f"{get_column_letter(col + 1)}{row + 1}"
    # The target cell will be overwritten by `formula`; never let its prior formula pollute inspection.
    table[sheet].pop(target_a1, None)
    formula = portable_spelling(excel_formula(formula))
    candidate_calls = inspect_formula(formula)
    table_calls = set()
    for cells in table.values():
        for pair in cells.values():
            kind, value = pair
            if kind == "f":
                pair[1] = portable_spelling(value)
                table_calls |= inspect_formula(pair[1])
    calls = candidate_calls | table_calls
    data = json.dumps(
        dict(
            table=table,
            sheet=sheet,
            row=row,
            col=col,
            formula=formula,
            calls=sorted(calls),
            candidate_calls=sorted(candidate_calls),
        ),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")
    if len(data) > 16 * 1024 * 1024:
        raise InputIssue("resource_limit", "Evaluation request exceeds 16 MiB")
    return loaded, data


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
        loaded, data = _prepare_request(table_context, target_cell, formula, remaining)
        cmd, env = _node_cmd(daemon=False)
        proc = subprocess.run(
            cmd,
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
        remaining()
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


class _DaemonWorker:
    """Single isolated Node --permission worker process with fresh HyperFormula per call."""

    def __init__(self, max_calls: int = 500):
        self.max_calls = max_calls
        self.proc = None
        self.calls = 0
        self._stderr_chunks: collections.deque[bytes] = collections.deque(maxlen=16)
        self._stderr_thread: threading.Thread | None = None

    def _drain_stderr(self, stream, buf: collections.deque[bytes]) -> None:
        try:
            while True:
                chunk = stream.read(512)
                if not chunk:
                    break
                buf.append(chunk)
        except (OSError, ValueError):
            pass

    def _recent_stderr(self) -> str:
        if self._stderr_thread is not None and self._stderr_thread.is_alive():
            self._stderr_thread.join(timeout=0.05)
        return b"".join(self._stderr_chunks).decode("utf-8", "replace")[-450:]

    def _start(self):
        self.close()
        cmd, env = _node_cmd(daemon=True)
        self._stderr_chunks = collections.deque(maxlen=16)
        self.proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
        # Continuously drain stderr so worker warnings can never fill the OS pipe buffer and deadlock.
        self._stderr_thread = threading.Thread(
            target=self._drain_stderr,
            args=(self.proc.stderr, self._stderr_chunks),
            daemon=True,
        )
        self._stderr_thread.start()
        self.calls = 0

    def close(self):
        if self.proc is not None:
            try:
                self.proc.kill()
            except OSError:
                pass
            try:
                self.proc.wait(timeout=2)
            except (OSError, subprocess.TimeoutExpired):
                pass
            for stream in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
            self.proc = None
            self.calls = 0

    def eval_bytes(self, payload: bytes, timeout: float) -> dict:
        deadline = perf_counter() + timeout
        if self.proc is None or self.proc.poll() is not None or self.calls >= self.max_calls:
            if deadline - perf_counter() <= 0:
                raise TimeoutError("Execution deadline exceeded")
            self._start()
        rem = deadline - perf_counter()
        if rem <= 0:
            raise TimeoutError("Execution deadline exceeded")
        proc = self.proc
        box = []

        def _io():
            try:
                proc.stdin.write(payload + b"\n")
                proc.stdin.flush()
                line = proc.stdout.readline()
                box.append(("ok", line))
            except Exception as exc:  # pragma: no cover - surfaced below
                box.append(("err", exc))

        t = threading.Thread(target=_io, daemon=True)
        t.start()
        t.join(rem)
        if t.is_alive():
            self.close()
            raise TimeoutError("Execution deadline exceeded")
        if not box:
            self.close()
            raise InputIssue("engine_error", "Worker terminated unexpectedly")
        tag, val = box[0]
        if tag == "err" or not val:
            stderr = self._recent_stderr()
            self.close()
            status = (
                "engine_unavailable"
                if "MODULE_NOT_FOUND" in stderr
                else "engine_error"
            )
            raise InputIssue(status, stderr or str(val))
        self.calls += 1
        return json.loads(val)


class FormulaExecutorPool:
    """Thread-safe pool of sandboxed Node daemon workers for fast batch evaluation."""

    def __init__(self, workers: int = 4, max_calls_per_worker: int = 500):
        self.workers = max(1, int(workers))
        self._pool = [_DaemonWorker(max_calls=max_calls_per_worker) for _ in range(self.workers)]
        self._queue: queue.Queue[_DaemonWorker] = queue.Queue()
        for w in self._pool:
            self._queue.put(w)
        self._lock = threading.Lock()
        self._closed = False

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()

    def close(self):
        with self._lock:
            if self._closed:
                return
            self._closed = True
        for w in self._pool:
            w.close()

    def execute(
        self, table_context, target_cell: str, formula: str, *, timeout=8.0
    ) -> ExecutionResult:
        if self._closed:
            raise RuntimeError("FormulaExecutorPool is closed")
        start = perf_counter()

        def remaining():
            seconds = timeout - (perf_counter() - start)
            if seconds <= 0:
                raise TimeoutError("Execution deadline exceeded")
            return seconds

        loaded = False
        try:
            loaded, data = _prepare_request(table_context, target_cell, formula, remaining)
            worker = self._queue.get(timeout=remaining())
            try:
                if self._closed:
                    worker.close()
                    raise RuntimeError("FormulaExecutorPool is closed")
                decoded = worker.eval_bytes(data, timeout=remaining())
                remaining()
            finally:
                if self._closed:
                    worker.close()
                self._queue.put(worker)
            result = ExecutionResult(**decoded, table_loaded=loaded)
        except (TimeoutError, queue.Empty, subprocess.TimeoutExpired):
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
