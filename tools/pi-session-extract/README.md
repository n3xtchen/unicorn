---
title: pi 会话提取工具
---

从本机 `~/.pi/agent/sessions`（或 `$PI_CODING_AGENT_DIR/sessions`）下的 JSONL 文件只读检索并提取 pi 会话，按 ID / 项目 / 目录 / 时间窗导出用户 Prompt、人机对话、完整轨迹或打包备份，接口与 [agy-session-extract](../agy-session-extract/README.md) 保持一致。零第三方依赖，仅使用 Python 3 标准库。

工具位于本目录：

```text
tools/pi-session-extract/pi_extract.py
tools/pi-session-extract/test_pi_extract.py
```

## 1. 数据来源

工具只读扫描 `<pi_dir>/sessions/*/*.jsonl`，并按 `session` header 中的 `id` 去重（同 ID 保留更新时间最新的文件）：

- `session`：读取会话 ID、`cwd`、启动时间、格式版本与 `parentSession`。
- `session_info`：可选的会话名称（无名称时自动回退首条用户消息摘要）。
- `model_change` / `thinking_level_change`：记录模型与思考档位变更。
- `message`（`user` / `assistant` / `toolResult` / `bashExecution`）：解析轮次对话、工具调用与输出、Token 统计、报错与思考内容。
- `compaction` / `custom_message`：记录上下文压缩节点与自定义展示消息。

## 2. 常用命令

列出最近会话（默认按时间倒序）：

```bash
python3 tools/pi-session-extract/pi_extract.py list --project my-project
```

仅输出匹配会话 ID 列表（每行一个）：

```bash
python3 tools/pi-session-extract/pi_extract.py list --dir . --last 2h --format ids
```

提取用户 Prompt 并附带助手最终回复前 200 字预览：

```bash
python3 tools/pi-session-extract/pi_extract.py extract \
    --id <sid-prefix> \
    --view prompts \
    --reply-preview 200 \
    --out /tmp/pi-prompts.md
```

提取完整人机对话（含工具调用概览、压缩与报错节点）：

```bash
python3 tools/pi-session-extract/pi_extract.py extract \
    --project my-project \
    --view dialogue \
    --out-dir /tmp/pi-dialogue
```

提取完整执行轨迹（含工具参数、工具输出与模型思考过程，输出 JSON）：

```bash
python3 tools/pi-session-extract/pi_extract.py extract \
    --id <sid-prefix> \
    --view full \
    --include-thinking \
    --format json \
    --out /tmp/pi-trace.json
```

一键打包复盘或冷备包（`--out` 以 `.zip` 结尾自动压缩，支持 `--dry-run` 预览）：

```bash
python3 tools/pi-session-extract/pi_extract.py bundle \
    --id <sid-prefix> \
    --preset full \
    --redact-home \
    --out /tmp/pi-session.zip
```

## 3. 子命令与核心参数

| 子命令 | 用途 | 默认排序 |
| --- | --- | --- |
| `list` | 检索并列出匹配会话（支持 `table` / `json` / `ids`） | 时间降序 |
| `extract` | 提取会话内容并输出到 stdout、单文件或目录 | 时间升序 |
| `bundle` | 一键打包导出 `sessions-index.json` / `dialogue/` / `full-trace.json` / `raw/`（支持 `.zip`、`--dry-run`） | 时间升序 |

### 3.1 过滤参数（共用）

| 参数 | 说明 |
| --- | --- |
| `--prefix <str>` | 按会话名称前缀匹配，可重复指定 |
| `--contains <str>` | 按名称或首条消息预览子串匹配，可重复指定 |
| `--regex <pattern>` | 按正则匹配会话名称 |
| `--id <id-prefix>` | 按完整 ID 或前缀定位会话，可重复指定 |
| `--workspace <str>` | 按工作区路径子串过滤 |
| `--project <name>` | 按工作区末级目录名精确匹配 |
| `--dir <path>` | 按目录路径匹配工作区（自动解析绝对路径，支持 `.`） |
| `--since / --until` | 按本地时间边界过滤，支持 `YYYY-MM-DD`、`YYYY-MM-DD HH:MM[:SS]` 或 ISO-8601 |
| `--last <dur>` | 按相对时间窗口过滤（如 `30m`、`2h`、`1d`） |
| `--named-only` | 仅保留有 `session_info` 名称的会话 |
| `--case-sensitive` | 开启大小写敏感匹配 |
| `--sort time\|title\|steps` | 指定排序字段，配合 `--asc` / `--desc` 使用 |

### 3.2 `bundle` 预设（`--preset`）

| 预设 | 包含内容 | 适用场景 |
| --- | --- | --- |
| `review` | `sessions-index.json` + `dialogue/` | 轻量复盘、喂模型提炼 |
| `full`（默认） | `sessions-index.json` + `dialogue/` + `full-trace.json` + `raw/` | 完整案例归档（含原始 `.jsonl`） |
| `raw` | `sessions-index.json` + `raw/` | 纯底层无损冷备 |

全局参数 `--pi-dir` 可指定自定义根目录（默认 `$PI_CODING_AGENT_DIR` 或 `~/.pi/agent`）；`--redact-home` 会将本机家目录前缀替换为 `~`（`bundle` 模式下仅作用于 `dialogue/` 与 `full-trace.json`，不改写 `raw/` 与 `sessions-index.json`）。

## 4. 自测

```bash
python3 -m unittest discover -s tools/pi-session-extract -p "test_*.py" -v
```
