---
title: Antigravity 会话提取工具
---

从本机 `~/.gemini` 下的 Antigravity 数据目录只读检索并提取会话，按命名标题前缀批量导出用户 Prompt、人机对话或完整执行轨迹，供后续复盘与经验沉淀。零第三方依赖，直接运行 Python 3 标准库。

工具位于本目录：

```text
tools/agy-session-extract/agy_extract.py
tools/agy-session-extract/test_agy_extract.py
```

## 1. 数据读取与合并规则

工具按 `antigravity-cli` → `antigravity` → `antigravity-ide` 的顺序只读扫描以下来源，并按 `conversation_id` 合并去重：

- `annotations/*.pbtxt`：用户手动重命名标题的最高优先级真源（兼容 protobuf text 的八进制 UTF-8 转义）。后台索引有时会把 DB 中的 `title` 覆盖回自动生成的英文摘要，工具始终优先采信 `annotations/*.pbtxt` 中的标题。
- `conversation_summaries.db`：读取 `conversation_summaries` 表的次级标题、预览、步数、工作区、最后修改时间与 `app_data_dir`；使用 SQLite 只读模式（WAL 冲突时自动回退 `immutable=1`），绝不写盘。
- `brain/<id>/.system_generated/logs/`：优先读取完整版 `transcript_full.jsonl`（传 `--compact` 切到 `transcript.jsonl`）。若历史会话没有 transcript 文件，自动回退读取 `conversations_fts` 还原对话并标明来源为 `fts_fallback`。

标题匹配默认执行 `.strip()` 忽略首尾空格，避免手动重命名时误敲前导空格导致漏检；需要严格匹配时加 `--strict-whitespace`。

## 2. 常用命令

先查看当前有哪些命名前缀分组：

```bash
python3 tools/agy-session-extract/agy_extract.py prefixes
```

按前缀检索会话列表（默认按时间倒序）：

```bash
python3 tools/agy-session-extract/agy_extract.py list --prefix "model-emsembling:"
```

按时间演进顺序批量提取该前缀下全部用户 Prompt，合并为一份汇总 Markdown，并附带助手最终回复前 200 字预览（便于判断下一轮是推进还是纠偏）：

```bash
python3 tools/agy-session-extract/agy_extract.py extract \
    --prefix "model-emsembling:" \
    --view prompts \
    --reply-preview 200 \
    --out /tmp/model-emsembling-prompts.md
```

提取人机完整对话（过滤冗长工具输出，适合直接喂给模型做深度复盘），按会话拆文件输出到目录并生成 `index.md`：

```bash
python3 tools/agy-session-extract/agy_extract.py extract \
    --prefix "model-emsembling:" \
    --view dialogue \
    --out-dir /tmp/model-emsembling-dialogue
```

提取单个会话的完整执行轨迹（含模型思考过程与工具调用，输出 JSON 便于二次统计）：

```bash
python3 tools/agy-session-extract/agy_extract.py extract \
    --id f41af98f \
    --view full \
    --include-thinking \
    --format json \
    --out /tmp/f41af98f.json
```

## 3. 子命令与核心参数

| 子命令 | 用途 | 默认排序 |
| --- | --- | --- |
| `prefixes` | 按分隔符优先级（默认 `:：/-`）聚合并统计已命名会话的前缀 | 数量降序 |
| `list` | 检索并列出匹配会话（支持 `table` / `json`） | 时间降序 |
| `extract` | 提取会话内容并输出到 stdout、单文件或目录 | 时间升序 |

### 3.1 过滤参数（`list` 与 `extract` 共用）

| 参数 | 说明 |
| --- | --- |
| `--prefix <str>` | 按标题前缀匹配，可重复指定（OR 关系） |
| `--contains <str>` | 按标题或预览子串匹配，可重复指定 |
| `--regex <pattern>` | 按正则匹配标题 |
| `--id <uuid-prefix>` | 按完整 ID 或前缀定位会话，可重复指定 |
| `--workspace <str>` | 按工作区路径子串过滤 |
| `--since / --until` | 按本地日期范围过滤（`YYYY-MM-DD`） |
| `--named-only` | 仅保留有标题的会话 |
| `--manual-only` | 仅保留通过 `annotations/*.pbtxt` 手动命名的会话 |
| `--case-sensitive` | 开启大小写敏感匹配 |
| `--strict-whitespace` | 保留标题首尾空白进行严格匹配 |
| `--sort time\|title\|steps` | 指定排序字段，配合 `--asc` / `--desc` 使用 |

### 3.2 提取视图（`extract --view`）

| 视图 | 包含内容 | 适用场景 |
| --- | --- | --- |
| `prompts` | 剥离 `<USER_REQUEST>` 标签后的纯净用户 Prompt、轮次间隔、模型变更、附件、工具统计、压缩与报错计数（可选 `--reply-preview`） | 复盘提问方式、追问节奏与纠偏模式 |
| `dialogue` | 用户 Prompt + 工具调用概览 + 压缩/报错节点 + 助手完整回复 | 喂给模型做跨会话交互复盘与经验提炼 |
| `full` | 完整轨迹，额外包含工具调用参数、工具输出（`--max-tool-chars` 控制截断）与可选 `--include-thinking` | 排查 Agent 走偏原因与工具链瓶颈 |

全局参数 `--source all|cli|app|ide` 可限定数据目录，`--gemini-dir` 可指定自定义根目录，`extract --redact-home` 会将本机家目录前缀替换为 `~`。

## 4. 自测

```bash
python3 -m unittest discover -s tools/agy-session-extract -p "test_*.py" -v
```
