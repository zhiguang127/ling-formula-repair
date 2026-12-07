"""Smoke-test OpenAI-compatible teacher API endpoints configured in .env."""

from __future__ import annotations

import json
import os
from pathlib import Path
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parents[2]


def load_dotenv(path: Path | None = None) -> dict[str, str]:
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


def _req(url: str, api_key: str, payload: dict | None = None, timeout: float = 30.0) -> tuple[int, str]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "User-Agent": "ling-formula-repair/1.0",
    }
    req = urllib.request.Request(url, data=data, headers=headers, method="POST" if data else "GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")


def probe_provider(name: str, base_url: str, api_key: str, candidate_models: list[str]) -> None:
    print(f"\n=== Probing {name} ({base_url}) ===")
    base = base_url.rstrip("/")
    try:
        code, body = _req(f"{base}/models", api_key)
        print(f"GET /models -> HTTP {code}")
        if code == 200:
            parsed = json.loads(body)
            ids = [m.get("id") for m in parsed.get("data", []) if isinstance(m, dict)]
            print(f"Available models ({len(ids)}): {ids[:40]}")
        else:
            print("  body:", body[:300])
    except Exception as exc:
        print(f"GET /models failed: {exc}")

    seen = set()
    for model in candidate_models:
        if model in seen:
            continue
        seen.add(model)
        payload = {
            "model": model,
            "messages": [
                {
                    "role": "system",
                    "content": 'Return ONLY a compact JSON object: {"question": "...", "bad": "=...", "gold": "=..."}',
                },
                {
                    "role": "user",
                    "content": "Create a #NAME? Excel repair pair summing A2:A5.",
                },
            ],
            "max_tokens": 512,
            "temperature": 0.2,
        }
        try:
            code, body = _req(f"{base}/chat/completions", api_key, payload=payload, timeout=45.0)
            if code == 200:
                parsed = json.loads(body)
                msg = parsed["choices"][0]["message"]
                content = msg.get("content")
                usage = parsed.get("usage", {})
                print(f"  [OK] model={model!r} -> content={content!r} (usage={usage})")
            else:
                print(f"  [HTTP {code}] model={model!r} -> {body[:220]}")
        except Exception as exc:
            print(f"  [ERR] model={model!r} -> {exc}")


def main() -> None:
    load_dotenv()
    probe_provider(
        "DashScope (Alibaba Bailian)",
        os.environ["DASHSCOPE_BASE_URL"],
        os.environ["DASHSCOPE_API_KEY"],
        ["qwen4-max", "qwen3.7-plus"],
    )
    probe_provider(
        "DeepSeek",
        os.environ["DEEPSEEK_BASE_URL"],
        os.environ["DEEPSEEK_API_KEY"],
        ["deepseek-flash"],
    )


if __name__ == "__main__":
    main()
