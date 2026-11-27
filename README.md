# Ling-3.0-tiny Context-Aware Excel Formula Repair

本仓库验证“给定用户意图、表格和错误公式，能否自动判断修复结果”。当前进展是数据调查、公式执行和评测实验。正式集 618 条均已复算；其中 570 条通过 HyperFormula 和桌面 Excel 双向校验，排除两条表内直接出现参考公式的样本后，默认评测名单为 **568 条**。Ling 模型尚未参与实验。

| 要找的内容 | 入口 |
|---|---|
| 项目结论、50 条抽样、全量实验、静默错误与三条模型基线 | [可行性报告](reports/feasibility_report.md) |
| 两个数据集的规模、字段、许可、错误与函数分布 | [数据调查](reports/dataset_analysis.md) |
| 每个数据集五条完整原始样本 | [完整样本](reports/complete_examples.md) |
| 五种执行方案、真实公式对照、平台与部署边界 | [执行引擎比较](reports/executor_comparison.md) |
| 全量逐条值、错误类型、耗时 | [主引擎结果](data/processed/full_rows.json) · [桌面 Excel 结果](data/processed/compare_full_excel.json) |
| 默认评测名单、排除原因及跨引擎差异 | [冻结名单](data/processed/verified_forep.json) |
| 每个参考函数的语料频次及在四个引擎上的观测 | [函数覆盖矩阵](data/processed/function_coverage.json) |

## 本机运行

项目位于 `D:\Python\py_projects\ling-formula-repair`。原始文件位于 `data\raw\forep` 和 `data\raw\nl2formula\dataset`。`scripts\run_local.ps1` 会切换到项目根目录，并使用 D 盘项目内的 Python、Node、依赖、临时目录和缓存。桌面 Excel 对照依赖已安装的 Windows Office。命令从 PowerShell 执行。

~~~powershell
Set-Location 'D:\Python\py_projects\ling-formula-repair'
.\scripts\run_local.ps1 -m scripts.download_dataset
.\scripts\run_local.ps1 -m scripts.inspect_dataset
.\scripts\run_local.ps1 -m pytest -q -p no:cacheprovider
.\scripts\run_local.ps1 -m evaluation.run_benchmark --split pilot --workers 3
.\scripts\run_local.ps1 -m evaluation.run_benchmark --split full --workers 3
~~~

`download_dataset` 按固定 Git 提交下载，逐文件核对 SHA-256。已有的正确副本直接复用。`inspect_dataset` 重建字段普查、函数分布和完整样本。`pilot` 使用种子 20261124，各错误类 10 条。`full` 读取全部正式样本。

薄包装器只服务本机现成环境。移到新的 Linux / Windows 环境时，安装 Python 3.12、Node.js 22.13+ 和 npm，在仓库根目录执行以下命令。实际验证的 Node 版本是 24.22.3。桌面 Excel 交叉核验需要 Windows，主执行器使用 Python 与 Node。此次未在 Linux 主机上实跑。

~~~sh
python -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
npm ci --ignore-scripts --no-audit --no-fund
python -m scripts.download_dataset
python -m scripts.inspect_dataset
python -m pytest -q
python -m evaluation.run_benchmark --split pilot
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

第一个参数也接受本地 `.xlsx` 路径。支持单表或多表的常规单元格、跨表引用、常用标量类型、上下文公式和经过形状核验的数组结果。输入可显式指定原目标格，例如 `'Unit cost'!C3`。两个公开数据集都缺少该字段，本项目在同一表的已用矩形外选取空格；FoRepBench 全量均为 `Sheet1!Z100`。该位置是派生值，位置敏感任务需要补标真实地址。

返回 `status`、`value`、`error_type`、`elapsed_ms`、`engine_ms`、`table_loaded`、`unsupported`、`detail` 等字段。`elapsed_ms` 为单次调用墙钟时间，包含加载和启动子进程。`engine_ms` 记录在内存表中写入、计算及提取目标结果的耗时。Excel 错误单元格和内容刚好是 `"#N/A"` 的文本通过类型区分。二维返回值保留行列和顺序。

每次调用使用新工作簿与独立 Node 进程。宏没有执行入口，输入工作簿只在 Python 中读取，外部关系、外部引用、网络函数、动态外部寻址及易变函数会被拦截。运行器不装载自定义插件，禁用出站套接字与 fetch，对 Node 采用只读路径许可、192 MiB JS 堆限制和墙钟超时。输入接受有限大小的本地 OOXML 文件或结构化数据。命名区域、Excel Table、宏工作簿、1904 日期系统、旧式 `.xls` 等当前会被明确拒绝。测试覆盖原文件不变、连续调用隔离、错误类型、超时和外部关系。

## 复现交叉检查

执行器用固定快照里登记的 Excel 工作表函数名和 HyperFormula 自身的注册表区分“已知函数缺实现”与“未识别名称”。项目离线执行时无需下载此表。[微软工作表函数字母表](https://support.microsoft.com/en-us/office/excel-functions-alphabetical-b3944572-255d-4efb-bb96-c6d90033e188)

以下命令在本机项目根目录运行。其他环境可将 `.\scripts\run_local.ps1` 换成已激活虚拟环境内的 `python`。对照套件另需 `requirements-comparison.txt`，Windows 的已实测完整依赖见 `requirements-lock-windows.txt`。LibreOffice 需要设置 `SOFFICE`，Excel 分支需要桌面 Excel 与 pywin32。四个引擎的对照数据来自相同的 29 个手算探针、100 个 FoRep 公式和 60 个 NL2Formula 参考公式。

~~~powershell
.\scripts\run_local.ps1 -m evaluation.compare_engines --engine hf
.\scripts\run_local.ps1 -m evaluation.compare_engines --engine libreoffice
.\scripts\run_local.ps1 -m evaluation.compare_engines --engine formulas
.\scripts\run_local.ps1 -m evaluation.compare_engines --engine excel
.\scripts\run_local.ps1 -m evaluation.compare_engines --engine excel --full
.\scripts\run_local.ps1 -m evaluation.audit_results
.\scripts\run_local.ps1 -m scripts.nl_feasibility --excel
.\scripts\run_local.ps1 -m scripts.silent_pilot --excel
~~~

## 评测未来的模型输出

每条预测单独一行，例如 `{"id":"forep:0","formula":"=B2*C2"}`。默认使用双引擎验证并剔除表内可直接复制答案的 568 条 ID。`--all-forep` 可重算完整发布集；`--cases` 接受自定义 JSONL（`id, table, target, gold, error`，可附 `variants`）。提交缺失保留在分母，重复 ID 或清单以外的 ID 会报错。多测输入需至少包含原表和两组不同的变体。

下面用随附的三个已知静默错式复现评分口径。该文件内记录的是人为注错公式。

~~~powershell
.\scripts\run_local.ps1 -m evaluation.score_predictions --cases data/processed/silent_cases.jsonl --predictions data/processed/silent_faulty_predictions.jsonl --out data/processed/silent_scores.json
~~~

## 数据和发布范围

原始数据、虚拟环境、便携运行时和依赖目录已列入 `.gitignore`。上游数据授权状态与源代码许可应分别核实，详见数据调查。HyperFormula 此次使用 GPLv3 模式，向外分发或集成服务时需按实际交付方式确认适用许可。[HyperFormula 许可说明](https://handsontable.com/docs/hyperformula/guide/licensing.html)
