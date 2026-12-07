"""Thread-safe OpenAI-compatible client for teacher LLM synthesis (DashScope + DeepSeek)."""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import time
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parents[1]


def load_dotenv(path: Path | None = None) -> dict[str, str]:
    """Load key=value pairs from .env without overriding already-set env vars."""
    p = path or (ROOT / ".env")
    loaded: dict[str, str] = {}
    if not p.exists():
        return loaded
    for raw in p.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k, v = k.strip(), v.strip().strip('"').strip("'")
        os.environ.setdefault(k, v)
        loaded[k] = v
    return loaded


@dataclass(frozen=True)
class TeacherSpec:
    name: str
    provider: str
    base_url: str
    api_key: str
    model: str
    max_tokens: int = 1536
    temperature: float = 0.4


def load_default_teachers() -> list[TeacherSpec]:
    """Load the configured 3-teacher ensemble: qwen4-max, qwen3.7-plus, deepseek-flash."""
    load_dotenv()
    ds_key = os.environ.get("DASHSCOPE_API_KEY", "").strip()
    ds_url = os.environ.get("DASHSCOPE_BASE_URL", "").strip()
    ds_models = [
        m.strip()
        for m in os.environ.get("DASHSCOPE_MODELS", "qwen4-max,qwen3.7-plus").split(",")
        if m.strip()
    ]
    dk_key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    dk_url = os.environ.get("DEEPSEEK_BASE_URL", "").strip()
    dk_model = os.environ.get("DEEPSEEK_MODEL", "deepseek-flash").strip()

    teachers: list[TeacherSpec] = []
    if ds_key and ds_url:
        for m in ds_models:
            teachers.append(
                TeacherSpec(
                    name=m,
                    provider="dashscope",
                    base_url=ds_url.rstrip("/"),
                    api_key=ds_key,
                    model=m,
                    max_tokens=2048,
                    temperature=0.5,
                )
            )
    if dk_key and dk_url and dk_model:
        teachers.append(
            TeacherSpec(
                name=dk_model,
                provider="deepseek",
                base_url=dk_url.rstrip("/"),
                api_key=dk_key,
                model=dk_model,
                max_tokens=2048,
                temperature=0.5,
            )
        )
    if not teachers:
        raise RuntimeError("No teacher API credentials found in environment or .env")
    return teachers


def extract_json_object(text: str) -> dict | None:
    """Parse a JSON object from raw LLM content (tolerating markdown fences and prose)."""
    if not text:
        return None
    s = text.strip()
    # Strip <think>...</think> if a provider embeds reasoning inline.
    if "</think>" in s:
        s = s.rsplit("</think>", 1)[1].strip()
    fenced = re.findall(r"```(?:json)?\s*([\s\S]*?)```", s, flags=re.I)
    candidates = [*reversed(fenced), s]
    for cand in candidates:
        cand = cand.strip()
        try:
            obj = json.loads(cand)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass
        # Fallback: outermost {...} span
        start = cand.find("{")
        end = cand.rfind("}")
        if 0 <= start < end:
            try:
                obj = json.loads(cand[start : end + 1])
                if isinstance(obj, dict):
                    return obj
            except json.JSONDecodeError:
                pass
    return None


def chat_json(
    teacher: TeacherSpec,
    system_prompt: str,
    user_prompt: str,
    *,
    timeout: float = 60.0,
    max_retries: int = 3,
) -> tuple[dict | None, dict, str]:
    """Call an OpenAI-compatible chat/completions endpoint and extract a JSON object.

    Returns (parsed_json_or_None, usage_dict, error_message).
    """
    payload = {
        "model": teacher.model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "max_tokens": teacher.max_tokens,
        "temperature": teacher.temperature,
    }
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {
        "Authorization": f"Bearer {teacher.api_key}",
        "Content-Type": "application/json",
        "User-Agent": "ling-formula-repair/1.0",
    }
    url = f"{teacher.base_url}/chat/completions"

    last_err = ""
    for attempt in range(max_retries):
        req = urllib.request.Request(url, data=data, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", "replace")
            parsed_resp = json.loads(raw)
            msg = parsed_resp["choices"][0]["message"]
            content = msg.get("content") or ""
            usage = parsed_resp.get("usage") or {}
            obj = extract_json_object(content)
            if obj is not None:
                return obj, usage, ""
            last_err = f"non_json_content: {content[:160]!r}"
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", "replace")[:240]
            last_err = f"HTTP {exc.code}: {body}"
            if exc.code in (429, 500, 502, 503, 504):
                time.sleep(min(2.0 * (2**attempt), 15.0))
                continue
            return None, {}, last_err
        except Exception as exc:
            last_err = f"{type(exc).__name__}: {exc}"
            if "10013" in last_err or "PermissionError" in last_err:
                return None, {}, last_err
            time.sleep(min(1.5 * (2**attempt), 10.0))
            continue
    return None, {}, last_err
