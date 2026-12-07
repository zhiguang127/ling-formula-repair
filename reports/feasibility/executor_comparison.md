# 执行引擎比较

**本阶段主执行引擎选 HyperFormula 3.5.0，使用桌面 Excel 做离线交叉核验。** 选择依据是当前修复任务对错误类型的要求：在同一批 FoRepBench 公式上，HyperFormula 的实际值或错误类型与 Excel 一致 98/100，三个可在 Linux 部署的方案中最高。代价是 NL2Formula 的动态数组覆盖较窄。若下一阶段要把 CHOOSECOLS 等函数纳入训练，LibreOffice 是已经实测过的补充路径。

## 同题实测

每个可运行引擎收到相同的 189 个输入。29 个探针使用可手算的表、预期值、错误类型及数组形状。FoRepBench 抽五类各 10 条，分别执行坏公式、参考公式，共 100 个输入。另从 NL2Formula train 的每个难度按固定种子抽 20 个参考公式，共 60 个。数字为本机 Windows 11、Node 24.22.3、Python 3.12.8 的实测；Linux 部署可行性依据依赖和接口判断，本轮没有 Linux 实机成绩。[逐项汇总](../../data/processed/feasibility/engine_comparison.json) · [可复现对照脚本](../../evaluation/compare_engines.py)

| 方案 | 手算探针通过 / 29 | FoRep 与 Excel 值或错误一致 / 100 | NL 正常值与 Excel 一致 / 60 | 适用场景 |
|---|---:|---:|---:|---|
| FoRepBench / Calc.ts | 无可运行包 | 不适用 | 不适用 | 论文执行工具，公开目录没有独立调用入口 |
| HyperFormula 3.5.0 | 24 | **98** | 18 | 当前主执行器。Node 子进程易隔离，支持 Linux / Web 项目集成 |
| LibreOffice Headless 26.8.3.1 | 26 | 90 | **37** | 动态函数兼容性较好，需要办公套件、独立用户配置、OOXML 读写 |
| Python formulas 1.3.4 | 28 | 94 | 35 | 纯 Python 接入，依赖 NumPy、SciPy、schedula；大范围与数组读回需要控制 |
| Excel 16.0 build 17932 + pywin32 312 | **29** | 99 | **37** | 本机桌面对照，需要 Windows、已安装并获许可的 Excel |

FoRep 列仅计双方都产生同类错误或相同类型的正常值。Excel 自身的 99/100 表示有一条参考公式在写入 `Range.Formula2` 时被拒绝。NL 列只计双方均正常执行且结果相同；Excel 自身只有 37/60 正常，其他 23 条不能用作本表的正常值分母。60 条按难度等额抽取，以上比例不能直接外推到整个语料。按 easy / medium / hard，HyperFormula 与 Excel 的正常值一致数为 16 / 1 / 1，LibreOffice 为 16 / 20 / 1，Python formulas 为 16 / 19 / 0。

覆盖矩阵另按两套数据实际出现的每个参考函数列出频次、命中的探针或真实样本 ID、各引擎状态和一致数。复合公式可能含多个函数；整式差异需定位后才能归因到某一函数。分母为零表示本轮没有该名称的直接执行证据。[按函数查看实测覆盖](../../data/processed/feasibility/function_coverage.json)

### FoRepBench 官方工具

作者论文用 Calc.ts 检查数据，脚注指向 Microsoft Garage 的 Excel 网页版产品说明。已核对固定提交的目录和 README；FoRepBench 子树只有说明与两个 JSON 文件，没有发布该执行器或官方评测脚本，无法给它填入实测准确率。[FoRepBench 固定版本](https://github.com/microsoft/prose-benchmarks/tree/8e3349ae8575c2615926b76170b287b6dddb5a73/FoRepBench) · [论文](https://kdd-eval-workshop.github.io/genai-evaluation-kdd2025/assets/papers/Submission%2033.pdf) · [微软 Calc.ts](https://www.microsoft.com/garage/wall-of-fame/calc-ts-in-excel-for-the-web/)

### HyperFormula

结构化表格写入内存工作表，每次运行使用全新的引擎实例和进程。`SUM`、`IF`、`VLOOKUP`、`IFERROR`、`SUMPRODUCT` 等覆盖了正式修复集最常见的函数。实际试跑发现 Excel 的裸 `FALSE` 会被默认语法解释为未定义名称，因此显式注册了 Excel 的 TRUE/FALSE 常量，并通过了精确 VLOOKUP 对照。数字、布尔、错误、文本和数组按类型比较。数组以引擎读出的实际形状核验每个落地单元格，防止把首格值或预留空格当成整个结果。[逐条输出](../../data/processed/feasibility/compare_hf.json)

CHOOSECOLS、LET、TAKE 和自定义 SUMX 探针均返回 `unsupported`。空 FILTER 在 Excel 是 `#CALC!`，在该引擎是 `#N/A`；执行器保留观测错误码并标记兼容性差异。全量还有日期文本条件、空字符串参与算术、查找失败与列越界同时发生时的错误优先次序差异。由此决定在正式评测前冻结双引擎一致的样本。运行时包采用 GPLv3 配置，厂商另提供专有许可。[Excel 兼容说明](https://handsontable.com/docs/hyperformula/guide/compatibility-with-microsoft-excel.html) · [许可](https://handsontable.com/docs/hyperformula/guide/licensing.html)

### LibreOffice Headless

在本机实际运行 LibreOffice 的 headless 二进制。每个公式使用单独的无宏 XLSX，批次使用独立 profile。首次单纯 `--convert-to` 实验中，126/189 个结果仍保留了专门设置的陈旧缓存哨兵。最终适配器使用 `OOXMLRecalcMode=0` 强制重新计算，`Link=1` 禁用链接更新，禁用宏，并检查哨兵。动态结果先用该引擎计算 ROWS/COLUMNS，再在它测出的区域内重算、读回完整矩阵。此次得到与 Excel 一致的 37 个 NL 正常值。探针差异包括越界 VLOOKUP 的 `#VALUE!`、空 FILTER 的 `#N/A`，以及适配器无法确认一个 LET 表达式的形状。[逐条输出](../../data/processed/feasibility/compare_libreoffice.json) · [Calc 配置定义](https://github.com/LibreOffice/core/blob/master/officecfg/registry/schema/org/openoffice/Office/Calc.xcs) · [命令行说明](https://help.libreoffice.org/latest/en-US/text/shared/guide/start_parameters.html)

### Python formulas

用 `ExcelModel.loads(...).finish().calculate()` 计算临时工作簿。库在读取只声明单格的数组公式时可能只返回左上格。对可能溢出的表达式，再调用库自己的 `Parser` 编译公式，传入工作簿已经计算出的引用区域并核验首格；比较时保留原生矩阵形状。29 个手算探针通过 28 个，空 FILTER 返回 `#VALUE!`。两个整列查找样本的好、坏公式共四次按该适配器的内存边界记为 `resource_limit`。这四次没有被计入公式错误。[逐条输出](../../data/processed/feasibility/compare_formulas.json) · [官方文档](https://formulas.readthedocs.io/en/stable/)

### 桌面 Excel + pywin32

通过 `DispatchEx` 创建隐藏 Excel 实例，为每个公式新建工作簿，用 `Formula2` 写入，再调用工作表 Calculate。用 `Value2`、`ISERROR` 和实际溢出范围读取结果，保持空字符串与错误文本的区别。只把经检查的本地结构化单元格写入全新工作簿，关闭事件、宏、提醒与链接更新。在 618 条上额外完成 1,236 次独立重放，提供错误类型与结果差异的定位依据。该程序依赖桌面 Office，Linux 服务端使用主引擎即可。[全量 Excel 重放](../../data/processed/feasibility/compare_full_excel.json) · [Office 自动化宏设置](https://learn.microsoft.com/en-us/office/vba/api/excel.application.automationsecurity)

## 训练范围的实际代价

训练集 52,203 条问句与参考公式中，按 Excel 及主引擎都登记的函数筛出 19,695 条；再去除与 valid/test 表内容完全相同的来源，余 **19,563 条候选**。固定种子抽取其中 100 条，HyperFormula 的 73 条正常值全部经 Excel 确认，Excel 自身正常 75 条。25 条遇到空 FILTER，另外 2 条 Excel 能算而主引擎返回 `#VALUE!`。19,563 是静态候选规模；目前双算验证的是抽样中的 73 条。这次抽样没有验证问句与公式的语义一致性。[100 条原始观测](../../data/processed/feasibility/nl_train_pilot.json)

对于当前的运行时修复评测，默认使用主引擎和已冻结的核验名单。对于超出该函数范围的预测，评分器单列未裁决并给出固定面板上下界。若扩大训练集，可离线使用 LibreOffice 生成候选，再由 Excel 抽查或逐条复核；切换引擎时应重新冻结题集和报告分母。
