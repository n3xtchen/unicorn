---
name: markdown-conventions
description: 按用户既有的 markdownlint-cli2 配置写、改 Markdown 与 Obsidian 笔记，并在落笔后自检到 0 报错。覆盖标题层级、表格对齐、围栏语言、列表缩进、裸链接、内联 HTML、frontmatter、代码位置引用、wikilink 与 mermaid 渲染校验。用户要求写或改 .md 文件、整理笔记、生成文档，或修 markdownlint 报错时使用。
---

# Markdown 规范：落笔就照做 + 落笔后自检

Read [rules.md](references/rules.md) for the per-rule detail (trigger → fix, with verified examples).
Read [decision-log.md](references/decision-log.md) before changing this skill or when a rule conflicts with the user's habit.

## 权威配置

不猜规则，以用户的实际配置为准：

| 项 | 值 |
| --- | --- |
| linter | `markdownlint-cli2` v0.22.1 / `markdownlint` v0.40.0 |
| 二进制 | `~/.local/share/nvim/mason/bin/markdownlint-cli2` |
| 配置 | `~/.config/nvim/markdownlint-cli2.yaml` |
| 配置要点 | `default: true`；`MD007.indent: 4`；`MD012: false`；`MD013: false` |
| 用户的 Neovim 格式化链 | `prettier` → `markdownlint-cli2 --fix` → `markdown-toc`（conform） |

`MD013`（行长度）和 `MD012`（连续空行）已关闭，**不要**为了 80 列去拆行。其余规则全部默认开启。

## 落笔就照做的 10 条

1. **表格不要手对齐。** 单元格一律写成 `| a | b |`（单空格），别用空格把竖线怼齐。手对齐的表格在后续编辑单元格时会与表头/分隔行错位，直接触发 MD060。
2. **标题层级不跳级**，且**结尾不带标点**。实测 `.` `,` `;` `:` `!` `。` `，` `；` `：` `！` 都会报 MD026（半角 `?` 例外，但不建议依赖）。
3. **同级标题不重名。** MD024 默认跨全文档检查，不同章节下的同名标题也会报。
4. **围栏必须带语言。** 图（链路、时序、状态、流程）一律用 ` ```mermaid `，`text` 只留给伪代码、字段清单、张量形状这类非图块；日志用 ` ```log `，bash 用 ` ```bash `。画图前先扫一眼同目录既有图用什么，画完的 mermaid 必须真渲染一次（D10）。
5. **加粗不能当标题。** 单独一行的 `**① chronos**` 触发 MD036，要写成 `#### ① chronos`。
6. **列表统一用 `-`**，子项缩进 **4 空格**（用户配置非默认值，2 空格会报 MD007）；列表前后各留一个空行（MD032）。
7. **标题前后（MD022）、围栏前后（MD031）都要留空行。**
8. **不要裸写 URL**，包成 `<https://...>` 或 `[文字](url)`（MD034）。**不要内联 HTML**，含表格里的 `<br>`（MD033）。
9. **一个标题只写一处**：frontmatter 的 `title:` 与正文 H1 不能同时存在（MD025；MD041 也认 frontmatter title）。默认保留 frontmatter `title`、不写 H1，详见 decision-log。
10. **引用本仓库代码位置用符号名，不写裸行号。** 写标识符、函数名、CLI 参数或条款名（`PLACEHOLDER_TAG`、`args["allow-new-tag"]`），不要只写 `:946` / `:1943`——代码一改，行号就漂移。确需行号时与符号名并列。vault 笔记里引用外部材料的 S 编号仍按下面体例带行号，两者不冲突。

## 落笔后自检（必做）

写完或改完 .md 立刻跑一遍，**报告 0 error 才算完成**：

```bash
~/.agents/skills/markdown-conventions/scripts/mdlint.sh <file.md> [more.md ...]
~/.agents/skills/markdown-conventions/scripts/mdlint.sh --fix <file.md>   # 先试自动修
~/.agents/skills/markdown-conventions/scripts/check-links.py <file.md | dir>  # 校验本地相对链接
```

改动表格单元格之后尤其必须重跑：MD060 几乎都是"在已对齐的表格里手改了一个格子"造成的。

## 表格与 prettier 的配合

两种状态都是 clean 的，混用才是错：

| 状态 | 写法 | 说明 |
| --- | --- | --- |
| compact | `\| a \| b \|` | 手写推荐，编辑任意单元格都不会坏 |
| aligned | `\| a   \| b \|` + 分隔行等宽 | prettier 的产物，实测 lint 通过 |

关键结论（实测，勿凭直觉）：

- MD060 **不是**"禁止填充"，而是"同一张表内风格必须一致"。整表 compact、整表 aligned 都合法。
- prettier 对齐后的表格 lint 通过，**不会**重新引入 MD060；`<leader>cf` 是把表格修好的手段，不是弄坏的原因。
- `markdownlint-cli2 --fix` 对 MD060 **没有**修复器，`--fix` 不会动表格。

## Obsidian vault 体例

Vault 根：`<vault>` —— **不要写死绝对路径**。向 Obsidian 索取（`app.vault.adapter.basePath`），换台机器就不同。
技术文档放在 `09-Note4LLM/work/projects/<project>/`，同目录 `README.md` 维护文件索引。

- frontmatter：`id`（`YYYYMMDDHHmm`）/ `title` / `slug` / `created`（`2026-09-17 17:06`）
- 章节用编号：`## 1. 结论摘要`、`### 3.1 三个批次与归属`
- 引用沿用已有 S 编号体系，**一条一引**（文件 + 行号 + commit）
- 关联用 wikilink `[[文件名]]`
- 中文全角标点，代码标识符保留反引号

### 任务行（`- [ ]`）

任何笔记里的任务行都会被 obsidian-tasks 的查询扫到（插件配置 `globalQuery: path does not include 998-template`），所以在项目笔记、调研笔记里写 `- [ ]` 也按这套走：

- **行尾只能是一个 emoji 字段**（`➕` / `🛫` / `⏳` / `📅` / `🔁` / `✅`）。字段正则锚定行尾、从右往左反复剥，行尾挂上 `】`、`-->`、逗号，**全部**日期字段就都解析不出来（库里有现存中招行）。
- **字段顺序固定**：描述 → 行内标签 → 优先级 → `➕` → `🛫` → `⏳` → `📅` → `🔁` → `✅`。乱序会让状态分组与日期查询漏行。
- **一行一个 checkbox**：顶格写 `- [ ]`，子项缩进 4 空格（与本 skill 第 6 条一致），同一个块内不混 Tab。
- 手写的任务行要自己带 `➕ YYYY-MM-DD`，不写就进不了 `(created …)` 这类查询。
- **完成即关闭，不删除**（D11）：任务做完，把状态符改成 `- [x]` 并补 `✅ YYYY-MM-DD`，**原描述保留**；不删行，也不换成新写的一行「…（已完成）」。结论接在 `✅` 之后（`—— <结论>`），与库里既有已关闭任务行同形。

自检（markdownlint 不管这块，这一步只能自己看）：

```bash
rg -n '^\s*- \[[ x?/-]\]' <file.md>        # 逐行确认行尾是 emoji 字段、字段顺序对得上
git diff -- <file.md> | rg '^[-+] *- \['   # 本轮动过待办时：应为勾选与补 ✅，不应出现整行删除
```

本节自足：写任务行只看上面五条，不必先去读别的 skill。真源是库内插件配置（`taskFormat: tasksPluginEmoji`、`setCreatedDate: true`），本节与 [daily-journal 的 vault-conventions.md](../daily-journal/references/vault-conventions.md) 都是它的翻译，按用途分工——写 .md 看本节，跑 daily-journal 的 CLI（状态词表、`jt` 写入闸门、出处链接位置）看它那份。

## mermaid 图

改完 mermaid 必须真渲染一次，语法错在 Obsidian 里只会显示成代码块：

```bash
cd /tmp && mkdir -p mmcheck && cd mmcheck
# 把 mermaid 块抽成 fig1.mmd 后用 npx -y @mermaid-js/mermaid-cli -i fig1.mmd -o fig1.png
```

渲染后读图目视检查：长虚线边容易拉出大片空白、跨画布连线，subgraph 标题容易被裁。

## 正文语气（去 AI 化）

本 skill 也管**正文表述**，不限 Obsidian、不限 vault：任何仓库、任何目录下写出的中文正文都适用。格式之外再过一遍：

- 不写计数式开篇（「本周三件事」「三条主线」），首句直接给判断或状态；
- 不用「不在……而是……」「不是……而是……」对偶句，拆成陈述句；
- 不写「回答了三个问题……」这类问答式总结，改写成「做到了什么、没做到什么」；
- 连续段落不要用同一句型开头；
- 删掉写作动机与元话语（「目的：」「（可分享版）」「本节介绍……」）；
- 收尾不用「综上」「小结」复述前文。

落笔后自检（与 lint 并列，必做）：

```bash
rg -n '三件事|三条主线|两个方面|共同点|综上|小结|赋能|抓手|闭环|沉淀能力|不在.{0,20}而是|不是.{0,25}而是|并非|回答了.{0,6}问题|目的：|（可分享版）' <file.md>
```

Read [de-ai-writing.md](references/de-ai-writing.md) for the six patterns with before/after examples and the full rule set.

## 报错速查

| 报错 | 一句话改法 |
| --- | --- |
| MD060 table-column-style | 表格内风格不统一：整表改单空格，或跑 prettier 重排 |
| MD036 no-emphasis-as-heading | 单独一行的加粗改成 `####` 标题 |
| MD040 fenced-code-language | 围栏补语言，普通文本用 `text` |
| MD025 / MD041 | frontmatter `title` 与 H1 只留一处 |
| MD033 no-inline-html | 去掉内联 HTML（含 `<br>`），或用 `；`、拆行代替 |
| MD034 no-bare-urls | URL 包成 `<...>` |
| MD026 no-trailing-punctuation | 标题结尾删标点 |
| MD007 ul-indent | 无序列表子项缩进 4 空格 |
| MD022 / MD031 / MD032 | 标题、围栏、列表前后补空行 |
| MD024 no-duplicate-heading | 同名标题改写其中一个 |
| MD010 / MD009 | 删硬制表符、删行尾空格 |

## 范围

- **默认格式化（D6，2026-09-20 定）**：本次编辑只要落在某个 `.md` 上，就把它顺手修到**机械层 0 error**，不必先问。用户当轮明确说「别动格式 / 只加内容」时才跳过。
- **机械层 = 默认自动改**（不动语义）：行尾空白、硬制表符、列表缩进 4、列表标记 `-`、标题/围栏/列表前后空行、围栏语言、整表归一 compact。
- **内容层 = 仍按 D1/D2 不动，要改先问**：MD025/MD041 的 H1、MD033 的内联 HTML（含 `<br>`）、MD024 改标题名、MD026 删标题标点、MD029 重编号、MD034 包 URL。
- 范围只限**本次改动的文件**，不要顺手扩大到同目录或同 series 的其他文件（D4：本 skill 管格式与体例，不管结论、事实、术语）。
- 收尾必须报「改前 → 改后」的 error 数，并列出剩下哪几条、为什么留。
- 判断拿不准时先问，不要猜（这条优先于「默认自动」）。
