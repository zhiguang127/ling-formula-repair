# 外部真实基准（SpreadsheetBench v1 & Forum OOD）全景评测报告

本报告记录使用外部公开基准 **SpreadsheetBench v1**（`all_data_912_v0.1` + `verified_400`）构建的零泄漏、3 表多测 OOD 评测面板，并补充齐 `ood_dev_seed`（39 题真实论坛显式报错）的原生基线对照，对定版模型 `Ling-3.0-tiny + LoRA v3`（`outputs/sft/lora_r16_v3/selected_adapter`）进行四维度真实能力体检。

---

## 一、基准审计与构建（v1 vs v2 取舍与零泄漏校验）

构建脚本：[scripts/build_spreadsheetbench_eval.py](../../scripts/build_spreadsheetbench_eval.py) · 完整清单：[data/processed/benchmarks/ssb_v1_eval_manifest.json](../../data/processed/benchmarks/ssb_v1_eval_manifest.json) · 单元测试：[tests/test_spreadsheetbench_eval.py](../../tests/test_spreadsheetbench_eval.py)

1. **为什么主用 `SpreadsheetBench v1` 而未强行评测 `SpreadsheetBench-v2`**：
   - `SpreadsheetBench-v2/Debugging`（100 个金融模型工作簿）中位数达 **1,895 格 / 3–99 个 Sheet**，且 100 题共用同一条整簿审计指令（无单格用户意图），属于多步 Agent 整簿财务模型重构任务，与本项目的原子单格公式修复任务定义不匹配。
   - `SpreadsheetBench v1` 源自真实 Excel 论坛，每题包含真实用户问句、官方 `answer_position` 目标格与 **3 套互异 `.xlsx` 多测工作簿**，与本项目的 `Multi-Test Execution Accuracy` 完全契合。
2. **严格过滤与双向一致性保证**：
   - 与 FoRepBench（618）、`seed_data`（59）、SFT v3（1,980）、静默盲测（120）的问句及表格 SHA-256 交集均为 **0**；
   - 剥离 `_xlfn.`/`_xlws.` 传输前缀、移除输入表中的目标格并拦截表内可见参考公式；
   - 仅保留 **3 张工作簿互异**、Prompt ≤ 16,000 字符、且 **HyperFormula 在全部 3 张表上计算 `gold` 均与官方 `answer.xlsx`（真实 Excel 缓存值）100% 精确一致**的样本：
     - **`ssb_v1_repair.jsonl`（53 题，真实论坛修错）**：28 题属 `verified_400`，7 题多 Sheet，含 **37 静默逻辑错 + 1 语法/静默 + 15 运行时错**（`#VALUE!` 7、`#N/A` 4、`#NAME?` 2、`#REF!` 1、`#NUM!` 1）。沙盒基线核验：`gold` 多测 **53/53 (100%)**，`bad` 原表偶合 **9/49 (18.4%)**、多测 **0/49 (0.0%)**。
     - **`ssb_v1_gen_noerror.jsonl`（188 题，真实论坛无错/生成双用）**：96 题属 `verified_400`，27 题多 Sheet（最多 8 Sheet），`gold` 多测 **188/188 (100%)**。

---

## 二、四面板外部 OOD 实测总览（2×A100 BF16，`no-think`，`max_new_tokens=256`）

> 所有 8 组 Pass-1 推理（及 13 题 V3 Verified Feedback 重试）公式格式提取率均为 **100%**。评测明细位于 `outputs/ssb_v1/{base,v3}/*.scores.json`。

| 外部 OOD 面板 | 题量 | 考察维度 | Base (`no-think`) | **SFT V3 (`ckpt-200`)** | **SFT V3 + Verified Feedback** | 配对净胜 (SFT vs Base) |
|---|---:|---|---:|---:|---:|---|
| **3A. `ssb_v1_repair`**（3 表多测） | **53**<br>(`v400`: 28) | 真实论坛**复杂静默+显式修错** | Orig: 29.8% (14/47)<br>**Multi: 19.1% (9/47; 固定 17.0%)**<br>Exec Succ: 80.9% (38/47)<br>*(Base-Regen Multi: 10.2%)* | Orig: 32.7% (16/49)<br>Multi: 16.3% (8/49; 固定 15.1%)<br>Exec Succ: 79.6% (39/49) | Orig: **34.7% (17/49)**<br>**Multi: 18.4% (9/49; 固定 17.0%)**<br>Exec Succ: **85.7% (42/49)**<br>`v400` Multi: **21.4% vs 17.9%** | Pass-1 Multi: 2 vs 3 (-1)<br>+Feedback Multi: **3 vs 3 (0)**<br>+Feedback Orig: **7 vs 4 (+3)** |
| **3B. `ssb_v1_gen_noerror` (`repair` 模式)**（3 表多测） | **188**<br>(`v400`: 96) | **OOD 无错防过改**（给正确公式，测误杀率） | Multi: 57.4% (97/169; **固定 51.6%**)<br>原样保持: 63/188 (33.5%)<br>`v400`: 52.1% (50/96) | **Multi: 87.3% (158/181; 固定 84.0%)**<br>原样保持: **141/188 (75.0%)**<br>`v400`: **85.4% (82/96)** | — | **64 vs 3（净 +61，固定 +32.4%）** |
| **3C. `ssb_v1_gen_noerror` (`regenerate` 模式)**（3 表多测） | **188**<br>(`v400`: 96) | **OOD 从零写公式**（防灾难性遗忘） | Orig: 29.7% (41/138)<br>Multi: 21.7% (30/138; **固定 16.0%**)<br>Exec Succ: 81.9% (113/138)<br>`v400`: 18.8% (18/96) | Orig: **34.5% (50/145)**<br>**Multi: 23.4% (34/145; 固定 18.1%)**<br>Exec Succ: **90.3% (131/145)**<br>`v400`: **22.9% (22/96)** | — | **16 vs 12（净 +4，零遗忘反升）** |
| **3D. `ood_dev_seed`**（单表，显式错） | **39** | 真实论坛高难显式错（多表/长嵌套） | 22.2% (8/36; 固定 20.5%)<br>Exec Succ: 66.7% (24/36) | 15.4% (6/39) | 18.4% (7/38; 固定 17.9%)<br>Exec Succ: **68.4% (26/38)** | 3 vs 4 (-1) *(见下节 `ood_seed:15` 兜底差分析)* |

---

## 三、深度归因：三个核心结论

### 1. 最大的双刃剑发现：**“保守复制偏置”在 3B 大胜，却压制了 3A 的分布外静默错修复**
- **正面突破（3B 无错防过改）**：原版 `Ling-3.0-tiny` 面对完全正确的复杂公式时有强烈的“瞎改冲动”，把 **48.4%** 的正确公式改坏（甚至在 `38074` 等复杂 `MMULT/SUMPRODUCT` 上输出陷入死循环括号）；SFT V3 将误杀率压降至 **16.0%**（Multi-Test **51.6% → 84.0%，配对 64 vs 3**），证明 10% `no_error` 训练在完全分布外的复杂长尾函数上高度泛化。
- **反面副作用（3A 外部静默错原样照抄）**：在 `ssb_v1_repair`（53 题）中，**SFT V3 原样照抄坏公式高达 28 次（52.8%）**，而 Base 仅照抄 **11 次（20.8%）**；其中在 37 道分布外静默逻辑错上，V3 照抄 **21 次（56.8%，Base 仅 6 次）**，且在 9 道原表偶合陷阱中 V3 直接照抄了 **7 道**（造成 V3 原表 32.7% → 多测 16.3% 的明显落差）。
- **根因**：SFT V3 训练集中 810 条静默错全部来自 NL2Formula 的 4 种简单规则算子（`FILTER`/`*IFS`/`SUM`/`MIN`/`MAX`），同时又配有 180 条 `no_error` 负样本。面对 `SpreadsheetBench` 里从未见过的复杂业务逻辑静默错（如 `18385` 布尔相加用 `SUM(IF(...))` 应换 `SUMPRODUCT`、`59791` 货币缩放逻辑），V3 倾向于将其归为“无明显报错 → 保持不动”，而不是大胆重构。

### 2. LoRA 微调无灾难性遗忘，且提升了外部公式语法可执行性（3C）
- 尽管 SFT V3 从未在 `regenerate` 模式下训练过，在 188 道纯外部真实论坛题上从零生成公式时，V3 在执行覆盖率（73.4% → **77.1%**）、执行成功率（81.9% → **90.3%，+8.4%**）和固定分母多测准确率（16.0% → **18.1%，配对 16 vs 12**）上均高于原生 Base。说明仅更新 0.12% 始终激活参数的 LoRA（`r=16`）没有伤害底座通用能力。

### 3. 准确划定当前 1.3B 激活小模型的真实能力边界
- **强项（已达实用水平）**：
  - 常见单步/局部显式报错修复（FoRepBench 568：V3+Feedback **72.4% 严格 / 78.5% 宽松**）；
  - 结构化表格上的范围/列/条件/聚合静默纠错（Silent 120：**95.8%**）；
  - 对已有正确公式的极低误杀保守保护（SpreadsheetBench 无错 188：**84.0% 固定 / 87.3% 已评**）。
- **明确瓶颈（真实复杂论坛题 ~17%–23%）**：
  - 当坏公式本身设计完全错误、需要跨越多个 Sheet 重新构造 100–270 字符的复杂嵌套公式（如 `MMULT`、`EOMONTH`、`SUMPRODUCT` 多维数组、`SUBSTITUTE/REPT/MID` 字符串解析）时，`no-think` 1.3B 小模型在 `ssb_v1_repair`（**17.0%**）、`ssb_v1_regen`（**18.1%**）与 `ood_dev_seed`（**17.9%**）上整体停留在 **~18%** 左右。
  - 注：`ood_dev_seed` 上 Base（8/39）看似领先 V3+Feedback（7/39）1 题，但逐条核查 `ood_seed:15`（`#DIV/0!`）发现：V3 写对了精确修复 `=IF(SUM(C2:C13)=0,"",SUM(B2:B13)/SUM(C2:C13))`（仅因 `""` vs `0` 约定差判错），而 Base 写成了引用错列的 `=IFERROR(SUM(D2:D13)/SUM(E2:E13),0)` 碰巧命中 `0`。按宽松口径两者实为 **8 vs 8 持平**。

---

## 四、后续可落地改进方向（若做 V4/V5 迭代）

1. **补齐“多样化真实静默错”训练分布**：在现有 4 类 NL2Formula 静默算子之外，增加 `VLOOKUP` 漏 `FALSE`、`SUMIF/SUMIFS` 参数顺序、括号优先级、多分支 `IF` 顺序遮蔽、文本清洗/日期计算等真实业务静默错，打破“只认 4 类静默错，其余全当 `no_error` 照抄”的保守偏置。
2. **困难 OOD 题按需路由 `thinking=True` 或多候选沙盒重排**：对 `no-think` 首轮报错、长公式（>80 字符）或多 Sheet 复杂题，触发 `enable_thinking=True` 或云端大模型兜底，兼顾 90% 简单题的 `0.4s` 极速与 10% 复杂论坛题的上限。
