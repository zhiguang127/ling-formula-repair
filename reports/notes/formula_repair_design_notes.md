# Excel 公式修复设计笔记：表格输入、模型诊断与大表扩展

> 本文整理自项目推进过程中的核心技术讨论，供后续复习、撰写 `ling-cookbook` Recipe 文档及技术答辩参考。

---

## 1. 整体架构：模型“改错”与沙盒“判卷”分离

本项目使用轻量级 MoE 模型 **`Ling-3.0-tiny`**（7.9B 总参 / 1.3B 激活参）做上下文感知的 Excel 公式修复。整个流程严格拆分为两个独立阶段：

```text
[推理阶段：纯文本输入，模型不调用 Excel]
表格 (JSON/.xlsx) ──► 坐标+类型序列化 (src/prompts.py)
用户问句 + 目标格  ──► 组装防泄漏 Prompt ──► Ling-3.0-tiny ──► 输出修正公式 (=...)
当前公式 + 可观测错误码(若有)

[评测阶段：确定性沙盒真算]
模型输出公式 + 参考公式 ──► HyperFormula 沙盒 (evaluation/score_predictions.py)
                        ──► 在原表 (+ 静默错的多张变体表) 上真实计算
                        ──► 按类型、数值容差(1e-9)与矩阵形状逐一比对
```

**关键认知**：推理时模型**并不运行 Excel 或计算引擎**，它只看到一段包含表格、问句和原公式的纯文本 Prompt，一次性生成修正后的公式；公式到底能不能跑通、算出来的数对不对，是在评测阶段由 HyperFormula 沙盒（以及离线桌面 Excel 交叉核验）裁决的。

---

## 2. 如何把 Excel 表格喂给模型？

大模型不能直接读取 `.xlsx` 二进制文件，必须把二维表格序列化为文本。实现位于 [prompts.py](../../src/prompts.py)。

### 2.1 为什么选“带坐标的 Markdown 网格”而不是原始 JSON？

| 表示方式 | 优点 | 缺点 | 适用场景 |
|---|---|---|---|
| **原始 JSON**（如 `{"A2": {"t": "s", "v": "Apple"}}`） | 机器解析无损、保留原始字段 | token 膨胀 2～3 倍；行列空间对齐关系被拆散，小模型难看出列对应关系 | 程序间传输/存储 |
| **普通 Markdown 表格** | 预训练语料极丰富、省 token、列对齐清晰 | 缺少 Excel 的 `A/B/C` 列标和 `1/2/3` 行号；无法区分数字 `10` 和文本 `"10"` | 通用表格问答 |
| **带坐标 + 类型标记的 Markdown（本项目方案）** | 保留 Markdown 的易读性与低 token，同时显式给出精确 `A1` 坐标和关键类型提示 | 行数过多时会超长（需配合大表裁剪/摘要策略） | **中小表格的公式生成与修复** |

### 2.2 本项目的类型保真设计

在 [prompts.py](../../src/prompts.py) 的 `_format_cell` 与 `serialize_table` 中：
* **显式坐标**：顶行打印 `| Row | A | B | C | ...`，每行首列打印真实行号 `1, 2, 3, ...`。
* **易混文本显式标注 `[text]`**：如果某个单元格是文本类型（`t == "s"`），且内容看起来像数字、布尔值、公式、错误码或带首尾空格，会专门渲染为 `"10" [text]`、`"=1+2" [text]`，帮助模型直接识别 `#VALUE!` 这类类型冲突。
* **保留公式与错误格**：表内已有公式原样显示（如 `=A1*2`），已有错误格显示为 `<ERROR:#N/A>`，无效的 `"nan"` 数值格留空。

### 2.3 真实喂给模型的 Prompt 样例

**样例 A：显式运行时错误（FoRepBench `forep:7`）**

```text
Table:
Sheet: Sheet1
| Row | A | B | C |
|---:|---|---|---|
| 1 | Product | Price | Stock |
| 2 | Apples | 1.2 | 50 |
| 3 | Oranges | 0.8 | 30 |
| 4 | Bananas | 0.5 | 20 |

User request: I am trying to find the price of Bananas in my product list but I keep getting an error.

Target cell: Z100

Current formula: =VLOOKUP("Pineapples", A2:B4, 2, FALSE)

Observed Excel error: #N/A

Corrected Excel formula:
```

**样例 B：静默逻辑错误（`silent:valid:384:2`）**
* 表头为 `A: # | B: Player | C: Country | D: Points | E: Events | F: Reset Points`
* `User request: What is the highest reset points where the events is 23?`
* `Current formula: =MIN(FILTER(F2:F10, E2:E10=23))`
* `Observed Excel error: None (runs without an Excel error, check logic against the user request)`

**样例 C：对照基线 `Regenerate` 模式**
* 与 `Repair` 使用完全相同的表格、问句、目标格与输出约束，仅删去 `Current formula` 与 `Observed Excel error` 两行，用于检验“看到错公式究竟是帮了模型，还是带偏了模型”。

### 2.4 防泄题（Anti-Leakage）红线
* `correct_formula`、`explanation`、`validity_explanation`、`is_valid` 等标注字段**严禁**进入任何推理 Prompt。
* 对于静默错误，内部评测分类标签（如 `silent_aggregate`、`silent_range`、`silent_condition`）**绝不能**传给模型，只能告知模型“未报 Excel 错误，请对照用户需求检查逻辑”。

---

## 3. 模型不跑 Excel，是怎么知道公式错了的？

分两类场景，靠的都是“显式线索 + 表格上下文/语义对账”：

1. **显式运行时错误（`#DIV/0!`、`#N/A`、`#NAME?`、`#VALUE!`、`#REF!`）**
   * Prompt 里的 `Observed Excel error` 是真实 Excel 界面中用户本来就能看到的错误码（合法输入）。
   * 模型把错误码和表格内容对照，就能推出病因：
     * `#DIV/0!`：扫一眼表发现分母单元格（如 `B2`）的值就是 `0`；
     * `#N/A`：对照 `A2:A4` 发现表里根本没有 `"Pineapples"`，而用户问的是 `"Bananas"`；
     * `#REF!`：数一下 `A1:D5` 只有 4 列，但 `VLOOKUP` 的列索引写了 `5`；
     * `#VALUE!`：发现参与算术运算的单元格是文本或公式里混入了字符串字面量（如 `+ "abc"`）；
     * `#NAME?`：发现函数名拼写错误（如 `SUMM` 应为 `SUM`）。
2. **静默逻辑错误（公式能正常算出一个值，但逻辑违背题意）**
   * 没有任何 Excel 报错码，模型必须把 **用户需求（问句）↔ 表格表头与行列坐标 ↔ 当前公式** 三方逐项核对：
     * 聚合函数错：问 `highest` 却写了 `MIN`；
     * 筛选条件错：问 `frequency MHz of 94.9` 却写了 `B2:B7=92.3`；
     * 范围偏移错：表数据在 `2~11` 行，却把求和列错移成了 `E3:E12`。
   * **为什么静默错必须用“多张变体表”评测？** 例如 `silent:valid:384:2` 原表里只有 1 位选手满足 `Events=23`，因此 `MAX` 和 `MIN` 碰巧都算出 `99,000`；只有修改表中数据造出 ≥2 张变体表（让另一位选手的 `Events` 也变为 `23`），两条公式的结果才会分开。这就是 `Multi-Test Execution Accuracy` 的意义。

---

## 4. 为什么要先跑原生双基线？（路线 A 第 1 步核心结论）

在冻结的 **568 题 FoRepBench** 上，未微调的 `Ling-3.0-tiny`（BF16，`enable_thinking=False`，`temperature=0`）实测结果如下：

| 指标 / 错误类 | Base-Regenerate（无错公式） | Base-Direct-Repair（有错公式） | 差值 (Repair - Regen) | 核心诊断 |
|---|---:|---:|---:|---|
| **Exact Match** | 9.86% (56/568) | **25.18%** (143/568) | +15.32% | — |
| **Execution Accuracy（总）** | 35.23% (198/562) | **50.70%** (288/568) | +15.47% | 总体上错公式有定位帮助，但提升空间大 |
| `#DIV/0!` (231 题) | 14.41% | **48.05%** | +33.64% | 52 题仅差 `0` vs `""` 兜底约定，52 题真算错 |
| `#NAME?` (147 题) | 62.50% | **77.55%** | +15.05% | 拼写纠错较强，但仍有 33 题出错 |
| `#REF!` (11 题) | 72.73% | **81.82%** | +9.09% | 样本少，原生较稳 |
| **`#N/A` (134 题)** | **39.85%** | **32.84%** | **-7.01%** | **反向掉分！43 题原样照抄错公式**，37 题兜底文本差异 |
| **`#VALUE!` (45 题)** | **31.11%** | **22.22%** | **-8.89%** | **反向掉分！** 22 题过改/乱改（如把单行错改 `SUMPRODUCT`），8 题仍报错 |

**由此确定的后续路线（为什么这样规划第 2 步）**：
1. **50 题 `enable_thinking=True` 小对照**：摸清原生模型“慢思考换精度”的代价，后续可与“微调后不开思考的快且准专用模型”做延迟-精度对比。
2. **构建 120～150 题独立静默错误盲测集（过 HyperFormula + 桌面 Excel 双向核验）**：弥补 FoRepBench 只有运行时报错且含兜底值歧义的局限，专门检验模型克服“盲抄锚定”的真实逻辑修复能力。
3. **定向构造 1,500～2,000 条高质量 SFT 训练集并做 A100 BF16 LoRA 微调**：严格按源表哈希与测试集零重叠，重点覆盖 `#N/A` 查表核对、`#VALUE!` 类型感知局部修复、静默逻辑纠错及 10% 无错防过改样本。

---

## 5. 之前工作怎么做？超大表格怎么办？

### 5.1 已有基准/论文的表格表示做法
* **NL2Formula**：原始数据在二维表外缘加了 `A/B/C` 与 `1/2/3` 坐标边栏（见 [nl2formula.py](../../data/raw/nl2formula/model_train/datasets/nl2formula/nl2formula.py)），训练时直接线性化为带坐标文本。
* **FoRepBench / fxBench**：均属于局部/中小表格上下文，常见做法就是把表格连同坐标、目标格位置与出错公式转为 Markdown 或结构化网格文本喂给 LLM。

### 5.2 面向真实“超大表格”（数千行、上百列、多 Sheet）的 4 种扩展方案

当真实工作簿无法整表塞进上下文窗口时，学术界与工业界主要有 4 层次解法：

1. **公式引用定向切片（Reference-Guided Slicing —— 公式修复最契合）**
   * 与开放式表格问答不同，**坏公式本身已经点明了它访问的区域**（如 `=VLOOKUP("Pear", A2:C5000, 5, FALSE)` 或 `=B120/C120`）。
   * 只需向模型提供：**工作表边界元信息（如 `A1:G5000`）+ 表头行 + 公式直接引用的列/目标格邻域 + 异常触发行**（例如触发 `#DIV/0!` 的 `0` 值行、触发 `#VALUE!` 的文本行、与查找键最相近的候选行），即可将 5,000 行压缩到 20 行内精准定位问题。
2. **结构压缩编码（代表工作：微软 `SpreadsheetLLM` / `SheetCompressor`）**
   * 针对大型异构表，通过三步平均实现 **25 倍压缩（节省约 96% token）**：
     * **结构锚点裁剪**：识别表头、汇总行、空行分界等异质锚点，裁剪中间成千上万行同质数据；
     * **倒排索引压缩**：将重复值与大块空白合并为区域范围（如 `空: D2:D5000`）；
     * **数据格式聚合**：将连续同类型/同格式单元格聚合成块级摘要。
3. **头尾截断 + 列级 Schema 统计摘要**
   * 本项目 [prompts.py](../../src/prompts.py) 已内置基础头尾截断（超过 40 行保留表头 + 前 30 行 + `...` + 后 10 行，保留真实行号）。
   * 面向超大表时，可在表格上方追加列级 Schema（如 `B列 Price (B2:B5000): 数值型, min=0, max=9980, 含12个0值与2个文本单元格`），模型无需浏览全表即可写对完整范围与容错逻辑。
4. **Agent 工具按需查表（生产级终极方案）**
   * 先给模型看工作簿大纲（Sheet 清单、表头与维度），由模型主动调用 `read_range`、`search_value`、`inspect_types`、`eval_formula` 等工具按需检索局部格子并结合执行反馈迭代修复。

### 5.3 本项目的定位边界
* FoRepBench（中位数 11 格、最多 25 格）与 NL2Formula（多数 5～30 行）均为中小表，因此采用**无损的带坐标 + 类型标记 Markdown 网格**是当前最优解；
* 上述大表扩展方案适合沉淀进最终 `ling-cookbook` Recipe 文档的 **“架构边界与大表扩展方向”** 小节，清晰交代当前适用范围与面向生产级工作簿的演进路径。
