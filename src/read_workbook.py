import json
import sys

from .dataset_loader import InputIssue, load_table

if __name__ == "__main__":
    try:
        result = {"table": load_table(sys.argv[1])}
    except Exception as exc:
        result = {
            "status": exc.status if isinstance(exc, InputIssue) else "load_error",
            "error": str(exc),
        }
    sys.stdout.buffer.write(
        json.dumps(result, ensure_ascii=False, allow_nan=False).encode("utf-8")
    )
