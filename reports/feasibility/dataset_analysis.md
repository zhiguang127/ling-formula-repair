# 两个数据集实际提供了什么

FoRepBench 可以评测五类运行时错误的修复。NL2Formula 提供自然语言计算意图和参考公式，适合从可执行子集构造训练对。两套数据都把表格存成 JSON，都缺少逐题独立公布的标准计算值。固定提交、每个文件的字节数和 SHA-256 见[下载清单](../../scripts/sources.json)。

[查看 10 条完整真实样本](complete_examples.md) · [下载同一组原始 JSON 记录](../../data/processed/feasibility/complete_examples.json) · [逐字段及逐函数统计](../../data/processed/feasibility/dataset_stats.json)

## FoRepBench

固定提交为 `8e3349ae8575c2615926b76170b287b6dddb5a73`。上游目录含 `Readme.md`、`dataset/FoRepBenchmarks.json`（1,878,881 字节）、`dataset/seed_data.json`（968,937 字节）。前者是作者生成的 **618 条正式样本**，后者是用于生成数据的 **59 条论坛种子**。两者分开计数。正式集有 595 种不同的完整表格 JSON，每条只有一个名为 Sheet1 的工作表。[固定目录](https://github.com/microsoft/prose-benchmarks/tree/8e3349ae8575c2615926b76170b287b6dddb5a73/FoRepBench)

| 正式集字段 | 实际内容 |
|---|---|
| `data.sheetNames`、`data.sheets.Sheet1.cells` | 工作表清单和按 A1 地址索引的单元格。每格均有 `t`、`v`。表头就是表内的单元格。 |
| `utterance` | 用户描述问题或计算意图。部分问句会直接提到错误。 |
| `faulty_formula`、`correct_formula` | 待修复公式与参考公式。120 条坏公式、123 条参考公式省略前导等号。 |
| `runtime_errors` | 每条有且仅有一个标签。 |
| `explanation`、`validity_explanation` | 修复解释及有效性说明。评测提示词须排除这些字段。 |
| `is_valid`、`confidence_level` | 质量判断和置信度。618 条 `is_valid` 均为字符串 `"True"`，实测仍有参考公式失败。 |
| `difficulty_level_human`、`difficulty_level_LLM` | 两套难度标注。 |

618 条都含上述字段。正式集没有目标地址字段或标准结果字段。种子集另有 `faulty_formula_cell_location`，49/59 非空；`localized_output_values`、`data.target_output_values` 均为 0/59 非空。种子中还出现 `context`、`correct_formula_info`、`faulty_formula_info`、`verdict`、两种不同拼写的 second verdict 等可选字段，具体存在率见统计 JSON。种子表格中的 `f` 可能与缓存值 `v` 同时出现。

| 标签 | 正式集 | 种子 |
|---|---:|---:|
| `#DIV/0!` | 244 | 6 |
| `#NAME?` | 158 | 2 |
| `#N/A` | 140 | 24 |
| `#VALUE!` | 64 | 26 |
| `#REF!` | 12 | 1 |

正式表格共有 7,105 个单元格。`n` 3,816，`s` 3,233，`f` 38，`d` 7，`nan` 7，`e` 4。`n` 中有 **350 个**字符串 `"nan"`，执行时映射为空格；文本类型中同样的拼写仍是文本。日期映射成 Excel 1900 日期系统的序列值。已有公式重算，已有错误保留错误类型。

按“含这个函数的公式条数”统计，参考公式的完整分布为 IF 241、SUM 203、VLOOKUP 142、IFERROR 66、AVERAGE 32、VALUE 20、SUMPRODUCT 17、SUMIF 12、ISNUMBER 9、MATCH 8、INDEX 7、PRODUCT 6、MIN 4、MAX 3、IFNA 3、COUNTIF 2、NA 2；AVERAGEIF、PI、LEN、LEFT、PRICE、FACT、SQRT 各 1。这里的 PRICE 来自一条有问题的参考公式。坏公式中 VLOOKUP 142、SUM 132、SUMM 67，余下包含正确调用和大量故意拼错的名称。全部名称及调用总次数收录在统计 JSON 的 `faulty_functions`、`correct_functions`。

论文使用 Calc.ts，脚注指向微软介绍 Excel 网页版计算引擎的产品页。固定提交未附 FoRepBench 执行程序、可调用的 Calc.ts 包或官方评测脚本，README 将代码发布列作后续工作。[FoRepBench 说明](https://github.com/microsoft/prose-benchmarks/blob/8e3349ae8575c2615926b76170b287b6dddb5a73/FoRepBench/Readme.md) · [论文](https://kdd-eval-workshop.github.io/genai-evaluation-kdd2025/assets/papers/Submission%2033.pdf) · [微软 Calc.ts](https://www.microsoft.com/garage/wall-of-fame/calc-ts-in-excel-for-the-web/)

根目录 LICENSE 按基准名称列出多种许可，没有找到 FoRepBench 条目。根 README 提及宽松许可，同时建议避免再分发。FoRepBench 子目录没有单独的数据许可证，本地下载保留原告知。公开发布数据、衍生训练集或适配器时，应先确认适用授权范围。[根 LICENSE](https://github.com/microsoft/prose-benchmarks/blob/8e3349ae8575c2615926b76170b287b6dddb5a73/LICENSE) · [根 README](https://github.com/microsoft/prose-benchmarks/blob/8e3349ae8575c2615926b76170b287b6dddb5a73/README.md)

## NL2Formula

固定提交为 `bd45ed38dc6bf244366ae8a262055c38217c1d54`。上游 `dataset/` 有三个 JSON 数组，`evaluation/` 有执行评测 notebook、工具和 CSV agent 示例，`model_train/` 有数据加载、模型训练、预测及指标代码。样本单位是一个表记录里的一个问句。一张表可以带多个问句。[固定仓库树](https://github.com/timetub/NL2Formula/tree/bd45ed38dc6bf244366ae8a262055c38217c1d54)

| 分割 | 表记录 | 问句与公式对 | Easy / Medium / Hard / Calculation | 含自定义系列的公式 |
|---|---:|---:|---|---:|
| train | 15,475 | 52,203 | 18,972 / 27,115 / 6,116 / 0 | 6,184 |
| valid | 1,555 | 5,083 | 1,811 / 2,727 / 545 / 0 | 553 |
| test | 3,136 | 10,111 | 3,332 / 4,900 / 1,019 / 860 | 995 |
| 合计 | **20,166** | **67,397** | | **7,732** |

三个发布文件合计 87,913,162 字节。论文摘要报告 21,670 张表、70,799 对，评测分母采用上述文件实数。三份数据之间的表名交集均为零，但二维表完全相同的内容散列，train–valid 有 18 个，train–test 有 35 个，valid–test 有 4 个。拆分和派生注错样本时应按源表内容分组。[论文](https://aclanthology.org/2024.findings-eacl.158/)

| 层次 | 每条实际字段 | 执行含义 |
|---|---|---|
| 表记录 | `TableName`、`Table`、`t5Formulas` | 表格是二维字符串数组。最上行是列字母、最左列是行号；剥掉两条坐标边后，Excel 第 1 行为业务表头。 |
| 问句记录 | `Question`、`Formula`、`Formula2`、`Level`、`Tokens`、`Funcs` | `Formula` 常用表头坐标表示列，`Formula2` 带实际行范围，执行选后者。`Tokens` / `Funcs` 为辅助表示。 |

没有坏公式、错误类型、原目标单元格、原始工作簿或逐题标准输出。执行时保留大小写与前导零标识符，普通十进制数据按数值载入，带百分号、千分位、货币符号等文本保持文本。该类型策略是本项目的决定，和上游代码中将输入小写并按文本写表的做法有差异。

三个分割的 `Formula2` 共检出 39 个不同调用名称。按含该函数的公式条数，前十为 FILTER 57,491、CHOOSECOLS 39,332、UNIQUE 36,141、SUMMARIZE 7,732、SUMX 6,841、LET 6,705、SUM 6,513、SUMIFS 3,413、ROWS 2,973、MIN 1,941。其余名称和逐分割分布可在统计 JSON 查到。SUMMARIZE、SUMX、DCOUNTX、COUNTX、AVERAGEX、MINX、MAXX、MEDIANX 需要特殊定义或其他方言，公开 JSON 没有附相应定义。论文也披露了自定义 Lambda / DAX 公式的执行限制。[论文限制说明](https://aclanthology.org/2024.findings-eacl.158.pdf)

官方 `model_execution_evaluation.ipynb` 使用 xlwings、桌面 Excel、本地 `b1.xlsx` 和结果文件，含可选模型调用。执行部分使用 A30/A31，部分匹配逻辑还会去掉空格和引号。公开仓库没有配齐这些运行输入。`model_train/metrics/nl2formula/nl2formula.py` 另有字符串 Exact Match 与读取已有执行标签的逻辑。当前复现实验没有调用付费模型。[评测目录](https://github.com/timetub/NL2Formula/tree/bd45ed38dc6bf244366ae8a262055c38217c1d54/evaluation) · [训练指标代码](https://github.com/timetub/NL2Formula/blob/bd45ed38dc6bf244366ae8a262055c38217c1d54/model_train/metrics/nl2formula/nl2formula.py)

仓库没有根 LICENSE，未找到对三个数据 JSON 的明确授权声明。数据加载脚本本身有 Apache-2.0 头。不能据此推出原始数据允许任意再分发、训练或发布权重。公开轻训营 Recipe 可先发布代码、固定下载地址、散列与复现命令，再向作者核实计划用途。[数据加载脚本](https://github.com/timetub/NL2Formula/blob/bd45ed38dc6bf244366ae8a262055c38217c1d54/model_train/datasets/nl2formula/nl2formula.py)

## 哪些样本能进入修复任务

FoRepBench 的适用范围是运行时错误。`forep:0` 用价格 1.2 与数量 10 计算总价，坏公式加入文本 `"abc"`，参考公式返回 12，能够直接做双向执行检查。反例见 `forep:179`，参考公式尝试用 VALUE 转换无法解析的文本，桌面 Excel 也报错。

NL2Formula 的用户问句有价值，但能执行的公式仍可能理解错题。`valid[179].t5Formulas[1]` 的英语问句要求 pick # “higher than 13”，`Formula2` 实际筛选 `B2:B12<13`。`valid[45].t5Formulas[1]` 查询 losses > 16，可见表的最大 losses 为 16，FILTER 无命中。这两类情况分别需要意图复核和可执行性筛选。训练语料中派生的坏公式应保留源表、源问句、注错算子和执行证据。

十条例子保留所有原字段和整张表。FoRepBench 每种错误取正式文件中首条，NL2Formula 取五个 split/难度组合中最短的完整单问句表记录。该挑选规则只用于阅读展示。[完整样本附录](complete_examples.md)
