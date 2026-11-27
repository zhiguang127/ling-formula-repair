"""Fetch pinned upstream files into data/raw and verify each SHA-256."""

import hashlib
import json
import os
from pathlib import Path
import shutil
import tempfile
import time
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
LOCK = Path(__file__).with_name("sources.json")


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def download(entry):
    dest = ROOT / "data/raw" / entry["file"]
    if dest.is_file() and sha256(dest) == entry["sha256"]:
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    for attempt in range(3):
        tmp = None
        try:
            with tempfile.NamedTemporaryFile(dir=dest.parent, delete=False) as output:
                tmp = Path(output.name)
                with urlopen(
                    Request(
                        entry["url"], headers={"User-Agent": "ling-formula-repair"}
                    ),
                    timeout=120,
                ) as response:
                    shutil.copyfileobj(response, output)
            if sha256(tmp) != entry["sha256"]:
                raise ValueError(f"SHA-256 mismatch: {dest.name}")
            os.replace(tmp, dest)
            return
        except (OSError, ValueError):
            if attempt == 2:
                raise
            time.sleep(2**attempt)
        finally:
            if tmp:
                tmp.unlink(missing_ok=True)


if __name__ == "__main__":
    entries = json.loads(LOCK.read_text(encoding="utf-8"))
    for entry in entries:
        download(entry)
        print(f"verified {entry['file']}")
