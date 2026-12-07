"""Pick the best LoRA checkpoint by execution accuracy on dev sets, not by `eval_loss`.

v1 lesson: in-distribution `eval_loss` kept dropping while FoRepBench #DIV/0! collapsed. This script runs
greedy inference for every saved checkpoint on one or more dev case files, scores them with the same
sandboxed executor as the frozen panels (strict + #DIV/0!-fallback-lenient), and ranks checkpoints.

Selection rule: maximize lenient accuracy on the FIRST --cases file (the OOD dev set); break ties with
the mean strict accuracy over the remaining files. Frozen test panels (FoRepBench 568 / silent blind 120)
are refused.

Example (after training with --save-total-limit 0):
  python -m scripts.select_checkpoint \
      --run-dir outputs/sft/lora_r16_v3 \
      --cases data/processed/benchmarks/ood_dev_seed.jsonl data/processed/sft/v3/sft_valid_cases_v3.jsonl
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import shutil
import subprocess
import sys

from evaluation.compare_sft_vs_base import _hard_errors, _lenient_ok, _orig_ok
from evaluation.score_predictions import jsonl, measure
from src.dataset_loader import save_json

FROZEN_NAMES = ("silent_blind_test", "verified_forep", "FoRepBenchmarks", "forep_pilot50")

# Training-only checkpoint artifacts excluded when promoting an adapter for inference.
PROMOTE_IGNORE_PATTERNS = (
    "optimizer.pt",
    "optimizer.bin",
    "scheduler.pt",
    "scaler.pt",
    "rng_state*.pth",
    "training_args.bin",
    "zero_to_fp32.py",
    "global_step*",
)


def _pred_path_for(out_dir: Path, ck_name: str, cases_stem: str, mode: str, *, allow_legacy: bool) -> Path:
    if mode == "repair":
        return out_dir / f"{ck_name}__{cases_stem}.jsonl"
    scoped = out_dir / f"{ck_name}__{mode}__{cases_stem}.jsonl"
    if allow_legacy and not scoped.exists():
        legacy = out_dir / f"{ck_name}__{cases_stem}.jsonl"
        if legacy.exists():
            return legacy
    return scoped


def _pred_is_complete(pred: Path, expected_mode: str) -> tuple[bool, str | None]:
    meta_path = pred.with_suffix(".meta.json")
    if not (pred.exists() and meta_path.exists()):
        return False, None
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False, "corrupt_meta"
    found_mode = meta.get("mode")
    if found_mode != expected_mode:
        return False, str(found_mode)
    return True, None


def promote_adapter(src: Path, dst: Path) -> None:
    """Safely promote only inference-needed adapter artifacts without deleting dst before src is verified."""
    if not src.is_dir() or not (src / "adapter_config.json").exists():
        raise SystemExit(
            f"Cannot promote {src}: directory or adapter_config.json is missing (check --score-from vs local checkpoints)."
        )
    staging = dst.with_name(f".{dst.name}.staging")
    backup = dst.with_name(f".{dst.name}.backup")
    if staging.exists():
        shutil.rmtree(staging)
    if backup.exists():
        shutil.rmtree(backup)
    try:
        shutil.copytree(src, staging, ignore=shutil.ignore_patterns(*PROMOTE_IGNORE_PATTERNS))
        if dst.exists():
            dst.rename(backup)
        staging.rename(dst)
    except Exception:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
        if not dst.exists() and backup.exists():
            backup.rename(dst)
        raise
    else:
        if backup.exists():
            shutil.rmtree(backup, ignore_errors=True)


def _checkpoints(run_dir: Path) -> list[Path]:
    cks = sorted(
        (p for p in (run_dir / "checkpoints").glob("checkpoint-*") if (p / "adapter_config.json").exists()),
        key=lambda p: int(p.name.split("-")[-1]),
    )
    best = run_dir / "best_adapter"
    if (best / "adapter_config.json").exists():
        cks.append(best)
    return cks


def _score_file(cases_path: Path, preds_path: Path, workers: int) -> dict:
    cases = jsonl(cases_path)
    res = measure(cases, jsonl(preds_path), workers=workers)
    rows = res["rows"]
    bad_by_id = {c["id"]: c["bad"] for c in cases}
    n = len(rows)
    strict = sum(_orig_ok(r) for r in rows)
    lenient = sum(_lenient_ok(r) for r in rows)
    hard = sum(len(_hard_errors(r, bad_by_id.get(r["id"]))) for r in rows)
    return dict(
        n=n,
        strict_acc=strict / n if n else None,
        lenient_acc=lenient / n if n else None,
        div0_hard_errors=hard,
        per_error=res["metrics"]["per_error_accuracy"],
    )


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--run-dir", type=Path, required=True, help="train_lora.py --output-dir")
    ap.add_argument("--cases", type=Path, nargs="+", required=True, help="Dev case JSONL files; first = primary OOD.")
    ap.add_argument("--model", default="inclusionAI/Ling-3.0-tiny")
    ap.add_argument("--mode", choices=["repair", "repair_explain"], default="repair")
    ap.add_argument("--device", default="cuda:0")
    ap.add_argument("--batch-size", type=int, default=8)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument(
        "--min-valid-strict",
        type=float,
        default=0.90,
        help="Stage-1 gate: minimum mean strict accuracy on secondary (in-distribution valid) files before OOD ranking.",
    )
    ap.add_argument("--promote", action="store_true", help="Copy the winner to <run-dir>/selected_adapter.")
    ap.add_argument(
        "--inference-only",
        action="store_true",
        help="Only generate predictions for every checkpoint (e.g. on a GPU server whose Node.js cannot run the scorer).",
    )
    ap.add_argument(
        "--score-from",
        type=Path,
        default=None,
        help="Score existing <ckpt>__<cases-stem>.jsonl predictions in this dir without needing checkpoints/GPU.",
    )
    args = ap.parse_args()

    for c in args.cases:
        if any(name in c.name for name in FROZEN_NAMES):
            ap.error(f"{c} looks like a frozen test panel; never select checkpoints on test data.")

    if args.score_from is not None:
        out_dir = args.score_from
        names = sorted(
            {p.name.split("__", 1)[0] for p in out_dir.glob("*__*.jsonl") if not p.name.endswith(".details.jsonl")},
            key=lambda s: (s == "best_adapter", int(s.split("-")[-1]) if s.split("-")[-1].isdigit() else 0),
        )
        cks = [args.run_dir / "checkpoints" / n if n.startswith("checkpoint-") else args.run_dir / n for n in names]
    else:
        out_dir = args.run_dir / "ckpt_selection"
        cks = _checkpoints(args.run_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    results = []
    for ck in cks:
        entry = dict(checkpoint=str(ck).replace("\\", "/"), files={})
        for cases_path in args.cases:
            pred = _pred_path_for(
                out_dir,
                ck.name,
                cases_path.stem,
                args.mode,
                allow_legacy=(args.score_from is not None),
            )
            done, bad_mode = _pred_is_complete(pred, args.mode)
            if not done:
                if args.score_from is not None:
                    detail = f" (found mode={bad_mode!r}, expected {args.mode!r})" if bad_mode else ""
                    raise SystemExit(f"missing/incomplete prediction file {pred}{detail}")
                if bad_mode is not None:
                    raise SystemExit(
                        f"Existing prediction file {pred} has mode={bad_mode!r}, expected {args.mode!r}; "
                        "remove it or use a separate run dir."
                    )
                cmd = [
                    sys.executable, "-m", "scripts.run_inference",
                    "--model", args.model,
                    "--adapter", str(ck),
                    "--mode", args.mode,
                    "--cases", str(cases_path),
                    "--batch-size", str(args.batch_size),
                    "--temperature", "0.0",
                    "--device", args.device,
                    "--resume",
                    "--out", str(pred),
                ]
                print("$", " ".join(cmd), flush=True)
                subprocess.run(cmd, check=True)
            if args.inference_only:
                continue
            entry["files"][cases_path.stem] = _score_file(cases_path, pred, args.workers)
        if args.inference_only:
            continue
        primary = entry["files"][args.cases[0].stem]
        others = [entry["files"][c.stem]["strict_acc"] or 0.0 for c in args.cases[1:]]
        other_hard = sum(entry["files"][c.stem]["div0_hard_errors"] for c in args.cases[1:])
        valid_strict = sum(others) / len(others) if others else 0.0
        passes_gate = (not others) or (valid_strict >= args.min_valid_strict and other_hard == 0)
        entry["passes_gate"] = passes_gate
        entry["valid_strict"] = valid_strict
        entry["score"] = (
            1 if passes_gate else 0,
            primary["strict_acc"] or 0.0,
            primary["lenient_acc"] or 0.0,
            valid_strict,
        )
        results.append(entry)
        print(json.dumps({"checkpoint": ck.name, "passes_gate": passes_gate, **{k: (v["strict_acc"], v["lenient_acc"]) for k, v in entry["files"].items()}}), flush=True)

    if args.inference_only:
        print(f"Predictions written to {out_dir}; score them with --score-from on a machine with Node.js 22+.")
        return
    if not results:
        raise SystemExit(f"No checkpoints with adapter_config.json under {args.run_dir}")
    gated = [e for e in results if e["passes_gate"]]
    if gated:
        best = max(gated, key=lambda e: e["score"])
        rule_desc = (
            f"two-stage: gate(mean other strict_acc >= {args.min_valid_strict:.2f} & div0_hard_errors == 0) "
            "-> max(primary strict_acc, primary lenient_acc, mean other strict_acc)"
        )
    else:
        max_vs = max(e["valid_strict"] for e in results)
        near_top = [e for e in results if e["valid_strict"] >= max_vs - 0.02]
        best = max(near_top, key=lambda e: (e["score"][1], e["score"][2], e["valid_strict"]))
        rule_desc = (
            f"two-stage fallback (none met >= {args.min_valid_strict:.2f}; max={max_vs:.4f}): "
            "within 0.02 of max valid strict -> max(primary strict_acc, primary lenient_acc, valid_strict)"
        )
    summary = dict(selection_rule=rule_desc, min_valid_strict=args.min_valid_strict, best=best["checkpoint"], results=results)
    save_json(out_dir / "selection_summary.json", summary)
    print("\nBest checkpoint:", best["checkpoint"], "score=", best["score"], "rule=", rule_desc)
    if args.promote:
        dst = args.run_dir / "selected_adapter"
        promote_adapter(Path(best["checkpoint"]), dst)
        print("Promoted to", dst)


if __name__ == "__main__":
    main()
