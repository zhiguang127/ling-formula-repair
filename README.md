# Ling-3.0-tiny Context-Aware Excel Formula Repair

面向表格上下文的 Excel 公式自动修复与评测项目：围绕 `inclusionAI/Ling-3.0-tiny`（1.3B 激活参数）构建沙盒公式执行器、多变体表反例防静默评测体系、零泄漏双语 SFT 数据管线、BF16 LoRA 微调与沙盒反馈推理闭环。

## 核心实验进展（定版模型：SFT V3，`outputs/sft/lora_r16_v3/selected_adapter`）

| 评测面板 | 考察目标 | Base-Repair (`no-think`) | **SFT V3 (`ckpt-200`)** | **SFT V3 + Verified Feedback** |
|---|---|---:|---:|---:|
| **FoRepBench 568**（双引擎冻结） | 显式运行时报错修复（严格 / 宽松） | 50.7% / 59.9% | **69.9% / 76.1%**（`0.40s/题`） | **72.4% / 78.5%** |
| **FoRepBench 618**（论文全集同分母） | 论文同分母参考 Exec Acc | — | **71.3%**（415/582） | **73.2%**（427/583，宽松 79.2%） |
| **Silent Blind 120**（3 表多测） | 静默逻辑错防偶合修复（Multi-Test） | 40.0%（虚高 -21.7%） | **95.8%**（虚高 0.0%） | — |
| **SpreadsheetBench v1 Repair (53)** | 外部真实论坛复杂修错（3 表多测） | 19.1%（固定 17.0%） | 16.3%（固定 15.1%） | **18.4%**（固定 17.0%，`v400` 21.4%） |
| **SpreadsheetBench v1 No-Error (188)** | 外部无错防过改（3 表多测） | 57.4%（固定 51.6%） | **87.3%（固定 84.0%）** | — |
| **SpreadsheetBench v1 Regen (188)** | 外部从零写公式防遗忘（3 表多测） | 21.7%（固定 16.0%） | **23.4%（固定 18.1%）** | — |

> V4（解释 + 公式两行格式，`lora_r16_v4_explain`）经严格 A/B 消融证实存在小模型自条件幻觉与延迟增加 ~3× 问题，已作为负面消融归档，最终定版 **V3 纯公式直出**。

## 报告与文档导航

| 主题 | 文档入口 |
|---|---|
| **评测报告**：原生基线与静默错误盲测集（568 + 120） | [reports/eval/baseline_summary.md](reports/eval/baseline_summary.md) |
| **评测报告**：SFT v1 → v2 → v3 → v4 迭代与最终定版 | [reports/eval/sft_eval_summary.md](reports/eval/sft_eval_summary.md) |
| **评测报告**：SpreadsheetBench v1 & Forum OOD 全景体检 | [reports/eval/spreadsheetbench_ood_eval.md](reports/eval/spreadsheetbench_ood_eval.md) |
| **可行性调研**：项目可行性与微调决策 | [reports/feasibility/feasibility_report.md](reports/feasibility/feasibility_report.md) |
| **可行性调研**：FoRepBench & NL2Formula 数据普查 | [reports/feasibility/dataset_analysis.md](reports/feasibility/dataset_analysis.md) |
| **可行性调研**：五种公式执行方案对比与平台边界 | [reports/feasibility/executor_comparison.md](reports/feasibility/executor_comparison.md) |
| **可行性调研**：十条完整原始样本附录 | [reports/feasibility/complete_examples.md](reports/feasibility/complete_examples.md) |
| **设计笔记与实战日志**：表格序列化 / 模型诊断 / 博客草稿 | [设计笔记](reports/notes/formula_repair_design_notes.md) · [实战日志](reports/notes/blog_ling_formula_repair.md) |

## 目录结构

~~~text
ling-formula-repair/
├── src/                        # 核心库：沙盒执行器、表格加载器、Prompt 构建、教师 API 客户端
│   ├── formula_executor.py     # HyperFormula 隔离执行器与常驻进程池 (FormulaExecutorPool)
│   ├── hf_worker.cjs           # Node.js HyperFormula 沙盒计算工作进程
│   ├── dataset_loader.py       # 数据读取、标准化与路径常量 (RAW/CACHE/BENCHMARKS/FEASIBILITY/SFT_DATA)
│   ├── prompts.py              # 无泄漏表格序列化、修复/重试 Prompt 构造与公式提取
│   ├── teacher_client.py       # 三教师 OpenAI-compatible 并发客户端
│   ├── read_workbook.py        # 独立进程安全读取 .xlsx
│   └── excel_functions.json    # Excel 工作表函数注册表快照
├── evaluation/                 # 评测与评分框架
│   ├── metrics.py              # 类型感知等价判断与固定分母指标
│   ├── score_predictions.py    # 预测 JSONL 批量沙盒评分入口
│   ├── compare_sft_vs_base.py  # 配对对比、严格/宽松口径与错因诊断
│   ├── analyze_errors.py       # 成对 Bad Case 分析
│   ├── run_benchmark.py        # FoRepBench 试跑 / 全量基准执行
│   ├── compare_engines.py      # 四引擎（HF / Excel / LibreOffice / formulas）重放对照
│   └── audit_results.py        # 跨引擎一致性审计与冻结名单生成
├── scripts/                    # 数据构建、训练、选模与推理流水线
│   ├── run_local.ps1           # Windows 便携运行时包装器（绑定 .venv 与 .runtime）
│   ├── download_dataset.py     # 固定提交下载与 SHA-256 校验（配置见 sources.json）
│   ├── inspect_dataset.py      # 数据字段与函数分布普查
│   ├── build_silent_benchmark.py      # 120 题多变体表静默错误盲测集构建
│   ├── build_ood_dev.py               # 39 题 Forum OOD 选模验证集构建
│   ├── build_spreadsheetbench_eval.py # SpreadsheetBench v1 多测 OOD 面板构建
│   ├── build_sft_dataset.py           # Plan B 对称双语 SFT 数据集构建（支持 --tag v2/v3）
│   ├── build_v4_explain_dataset.py    # V4 解释+公式消融数据构建
│   ├── self_distill_onpolicy.py       # Thinking -> No-Think On-Policy 自蒸馏
│   ├── train_lora.py                  # BF16 LoRA 训练（Completion-only loss masking）
│   ├── select_checkpoint.py           # 两阶段执行准确率选模与 adapter 导出
│   ├── run_inference.py               # 批量可续跑 Base / LoRA 推理
│   ├── run_verified_inference.py      # 沙盒执行反馈重试与候选优选
│   └── archive/                # 已归档的一次性调研与对比脚本
├── tests/                      # 65 个单元测试（执行器隔离、Prompt、SFT 规则、OOD 与反馈推理）
├── data/
│   ├── raw/                    # 原始上游数据集（.gitignore）
│   ├── cache/                  # 教师 / 翻译 / 解释 API 缓存（.gitignore）
│   └── processed/
│       ├── benchmarks/         # 冻结评测集与审计清单（verified_forep, silent_blind, ood_dev_seed, ssb_v1）
│       ├── sft/                # 按版本归档的 SFT 数据集（v1, v2, v3, v4_explain；大 JSONL 已 .gitignore）
│       └── feasibility/        # 阶段一数据普查、四引擎对照与静默试点快照
├── outputs/                    # 模型推理、评分、对比明细与训练产物（.gitignore）
│   ├── baselines/              # 原生 Ling-3.0-tiny 基线输出
│   ├── sft/lora_r16_{v1,v2,v3,v4_explain}/  # 各版 LoRA 选模、评测、对比与 V3 selected_adapter
│   └── ssb_v1/{base,v3,retry}/ # SpreadsheetBench v1 外部 OOD 评测明细
├── reports/                    # 项目报告（eval / feasibility / notes）
└── docs/references/            # 上游参考资料（FoRep 论文、Excel 函数列表快照）
~~~

## 本机运行与复现

项目位于 `D:\Python\py_projects\ling-formula-repair`。`scripts\run_local.ps1` 自动绑定项目内 `.venv` 与 `.runtime` 便携 Node/LibreOffice 运行时及缓存目录。

~~~powershell
Set-Location 'D:\Python\py_projects\ling-formula-repair'
.\scripts\run_local.ps1 -m pytest -q -p no:cacheprovider
.\scripts\run_local.ps1 -m scripts.download_dataset
.\scripts\run_local.ps1 -m scripts.inspect_dataset
.\scripts\run_local.ps1 -m evaluation.run_benchmark --split pilot --workers 3
.\scripts\run_local.ps1 -m evaluation.run_benchmark --split full --workers 3
~~~

在干净的 Linux / Windows 环境中（需 Python 3.12、Node.js 22.13+，已实测 Node 24.22.3）：

~~~sh
python -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
npm ci --ignore-scripts --no-audit --no-fund
python -m scripts.download_dataset
python -m pytest -q
~~~

### 常用评测与训练命令

~~~powershell
# 评测 FoRepBench 568 冻结集（预测 JSONL 每行 {"id":"forep:0","formula":"=B2*C2"}）
.\scripts\run_local.ps1 -m evaluation.score_predictions --predictions outputs/sft/lora_r16_v3/eval/v3_repair_568.jsonl --out outputs/sft/lora_r16_v3/eval/v3_repair_568.scores.json

# 评测 120 题静默盲测集（3 表多测）
.\scripts\run_local.ps1 -m evaluation.score_predictions --cases data/processed/benchmarks/silent_blind_test.jsonl --predictions outputs/sft/lora_r16_v3/eval/v3_repair_silent120.jsonl --out outputs/sft/lora_r16_v3/eval/v3_repair_silent120.scores.json

# 用随附的三条已知静默错式验证评分口径
.\scripts\run_local.ps1 -m evaluation.score_predictions --cases data/processed/feasibility/silent_cases.jsonl --predictions data/processed/feasibility/silent_faulty_predictions.jsonl --out data/processed/feasibility/silent_scores.json

# 跨引擎对照复现（对照依赖见 requirements-comparison.txt / requirements-lock-windows.txt）
.\scripts\run_local.ps1 -m evaluation.compare_engines --engine hf
.\scripts\run_local.ps1 -m evaluation.compare_engines --engine libreoffice
.\scripts\run_local.ps1 -m evaluation.compare_engines --engine formulas
.\scripts\run_local.ps1 -m evaluation.compare_engines --engine excel --full
.\scripts\run_local.ps1 -m evaluation.audit_results
~~~

## 调用公式执行器

~~~python
from src.formula_executor import execute_formula

table = {"sheets": {"Sheet1": {"cells": {
    "B2": {"t": "n", "v": 1.2},
    "C2": {"t": "n", "v": 10},
}}}}
bad = execute_formula(table, "Sheet1!D2", '=B2*C2+"abc"')
fixed = execute_formula(table, "Sheet1!D2", "=B2*C2")
print(bad.status, bad.error_type)   # excel_error #VALUE!
print(fixed.status, fixed.value)    # ok 12
~~~

第一个参数也支持本地 `.xlsx` 路径；批量评测可使用 `FormulaExecutorPool` 常驻沙盒工作进程池。执行器拦截外部引用、网络函数、易变函数、宏工作簿、出站套接字及超限工作表，并对 Node 采用只读路径许可、192 MiB JS 堆限制与墙钟超时。

## 数据范围与许可

原始数据、API 缓存、大体积 SFT JSONL、模型输出与本地运行时均已纳入 `.gitignore`。上游数据授权状态与源码许可应分别核实（见 [数据调查](reports/feasibility/dataset_analysis.md)）。HyperFormula 使用 GPLv3 模式，对外分发或集成服务时需按实际交付方式确认适用许可（[HyperFormula 许可说明](https://handsontable.com/docs/hyperformula/guide/licensing.html)）。
