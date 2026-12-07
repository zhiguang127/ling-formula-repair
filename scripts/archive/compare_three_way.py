"""Three-way Base / v1 / v2 comparison on both frozen panels (strict + lenient), written to outputs/sft/lora_r16_v2/comparisons/."""
import json
from pathlib import Path

from evaluation.compare_sft_vs_base import compare_panel
from src.dataset_loader import save_json

B568 = Path("outputs/baselines/base_repair_568.scores.json")
V1_568 = Path("outputs/sft/lora_r16_v1/eval/sft_repair_568.scores.json")
V2_568 = Path("outputs/sft/lora_r16_v2/eval/v2_repair_568.scores.json")
BS = Path("outputs/baselines/base_repair_silent120.scores.json")
V1S = Path("outputs/sft/lora_r16_v1/eval/sft_repair_silent120.scores.json")
V2S = Path("outputs/sft/lora_r16_v2/eval/v2_repair_silent120.scores.json")
SILENT_CASES = Path("data/processed/benchmarks/silent_blind_test.jsonl")
OUT = Path("outputs/sft/lora_r16_v2/comparisons")

pairs = {
    "568_v2_vs_base": compare_panel(B568, V2_568),
    "568_v2_vs_v1": compare_panel(V1_568, V2_568),
    "568_v1_vs_base": compare_panel(B568, V1_568),
    "silent120_v2_vs_base": compare_panel(BS, V2S, cases_path=SILENT_CASES, multi_test=True),
    "silent120_v2_vs_v1": compare_panel(V1S, V2S, cases_path=SILENT_CASES, multi_test=True),
}
for k, v in pairs.items():
    save_json(OUT / f"cmp_{k}.json", v)

a, b = pairs["568_v2_vs_base"], pairs["568_v2_vs_v1"]
diag = {"Base": a["base_diagnostics"], "v1": b["base_diagnostics"], "v2": a["sft_diagnostics"]}
met = {"Base": a["base_metrics"], "v1": b["base_metrics"], "v2": a["sft_metrics"]}
print("=== 568 ===")
for name in ("Base", "v1", "v2"):
    d, m = diag[name], met[name]
    pe = d["per_error"]
    print(
        f"{name:5s} EM={m['exact_match']['n']:3d} ExecSucc={m['execution_success_rate']['rate']:.3f} "
        f"strict={d['strict_orig_acc']['n']:3d} ({d['strict_orig_acc']['rate']:.3f}) lenient={d['lenient_orig_acc']['n']:3d} ({d['lenient_orig_acc']['rate']:.3f}) "
        f"hard_div0={d['div0_hard_errors_total']} {d['div0_hard_errors']}"
    )
    print("      per_error strict/lenient:", {k: f"{v['strict_ok']}/{v['lenient_ok']}/{v['total']}" for k, v in pe.items()})
print("copied_bad: Base", a["base_copied_bad"], "| v1", b["base_copied_bad"], "| v2", a["sft_copied_bad"])
for k in ("568_v2_vs_base", "568_v2_vs_v1", "568_v1_vs_base"):
    print(k, "strict", pairs[k]["paired_matrix"], "| lenient", pairs[k]["lenient_paired_matrix"])
print("per-error paired v2 vs base:", json.dumps({e: {kk: vv for kk, vv in v.items() if kk in ("sft_only_ok", "base_only_ok")} for e, v in a["per_error"].items()}))
print("per-error paired v2 vs v1:", json.dumps({e: {kk: vv for kk, vv in v.items() if kk in ("sft_only_ok", "base_only_ok")} for e, v in b["per_error"].items()}))

print("\n=== silent120 (multi-test) ===")
s, t = pairs["silent120_v2_vs_base"], pairs["silent120_v2_vs_v1"]
for name, m in (("Base", s["base_metrics"]), ("v1", t["base_metrics"]), ("v2", s["sft_metrics"])):
    print(f"{name:5s} EM={m['exact_match']['n']} orig={m['execution_accuracy']['n']}/{m['execution_accuracy']['d']} multi={m['multi_test_execution_accuracy']['n']}/{m['multi_test_execution_accuracy']['d']}")
print("per-error v2 vs v1 (multi):", json.dumps({e: (v.get("base_multi_ok"), v.get("sft_multi_ok")) for e, v in t["per_error"].items()}))
print("v2 vs v1 paired:", t["paired_matrix"], "| v2 vs base:", s["paired_matrix"])
print("copied_bad v1", t["base_copied_bad"], "v2", t["sft_copied_bad"])
