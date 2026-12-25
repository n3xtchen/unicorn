# hc-run-bundle

将一次 `hc`（`herdr-core`）多终端/多角色运行沉淀为可复盘、可归档、可脱敏展示的案例包（目录或 `.zip`），零第三方依赖（仅 Python 3 标准库）。

## 组成与复用关系

- [hc_run_bundle.py](./hc_run_bundle.py)：主 CLI（`bind` / `inspect` / `pack`）。
- [test_hc_run_bundle.py](./test_hc_run_bundle.py)：单元测试与端到端打包测试（覆盖 `agy` + `pi` 混合编排、`showcase` 脱敏、`--with-diff` 与 `--dry-run`）。
- 复用现有组件：
  - [hc-session](../hc-session/README.md)：实时查询 `terminal_id -> {agent, session_id, pid, cwd}`。
  - [agy-session-extract](../agy-session-extract/README.md)：导出 `agy` 会话（`dialogue.md` / `full-trace.json` / `raw/`）。
  - [pi-session-extract](../pi-session-extract/README.md)：导出 `pi` 会话（`dialogue.md` / `full-trace.json` / `raw/`）。
  - [hc-subagent](../../skills/hc-subagent/SKILL.md) 运行目录：读取 `<repo>/.hc-runs/<task-id>/`（或 `/tmp/hc-runs/<task-id>/`）交接产物与 `hc.task` / `hc.role` / `hc.parent` 标签。

## 为什么分两步（`bind` → `pack`）

`hc-session get <终端ID>` 只在终端与 agent 进程存活时有效；一旦执行 `cleanup` 或进程退出，会因 PID 失效拒绝返回。因此：

1. **运行期 `bind`**：把活跃终端的 `terminal_id → session_id` 追加去重写入 `<run_dir>/sessions.json`（保留多轮替换/重开的历史）。
2. **打包期 `pack`**：合并 `<run_dir>/` 交接文档 + `sessions.json`（默认先补查一次活终端）+ 各 agent 会话轨迹 + 可选 Git 快照。

## 常用命令

```bash
# 1. 运行期持久化绑定（按 hc.task 自动发现全部终端）
python3 tools/hc-run-bundle/hc_run_bundle.py bind --task demo-task --wait 5

# 2. 查看已绑定的会话与运行目录产物
python3 tools/hc-run-bundle/hc_run_bundle.py inspect --task demo-task

# 3. 预览打包计划
python3 tools/hc-run-bundle/hc_run_bundle.py pack \
    --task demo-task \
    --preset full \
    --with-diff \
    --dry-run

# 4. 打包完整归档（.zip 自动压缩）
python3 tools/hc-run-bundle/hc_run_bundle.py pack \
    --task demo-task \
    --preset full \
    --with-diff \
    --out /tmp/demo-task-full.zip

# 5. 对外展示脱敏包（自动开启 --redact-home 与 --with-diff，不含 raw/ 与 full-trace.json）
python3 tools/hc-run-bundle/hc_run_bundle.py pack \
    --task demo-task \
    --preset showcase \
    --out /tmp/demo-task-showcase.zip

# 6. 单终端兜底打包（不依赖 .hc-runs/<task>/）
python3 tools/hc-run-bundle/hc_run_bundle.py pack \
    --terminal t14c \
    --preset review \
    --out /tmp/t14c.zip
```

## 预设（`--preset`）

| 预设 | 包含内容 | 适用场景 |
| --- | --- | --- |
| `review` | `case.json` + `artifacts/` + `sessions/*/dialogue.md` | 轻量复盘、喂模型提炼 |
| `full`（默认） | `case.json` + `artifacts/` + `sessions/*/{dialogue.md,full-trace.json,raw/}` | 完整案例归档 |
| `raw` | `case.json` + `artifacts/` + `sessions/*/raw/` | 纯底层无损冷备 |
| `showcase` | `case.json` + `artifacts/` + `sessions/*/dialogue.md` + `code/`（自动脱敏 `~`） | 对外分享案例 |

## 产物结构

```text
<case-name>/
├── case.json                  # 总索引与每个角色的采集状态
├── artifacts/                 # <run_dir>/ 下的 task.md、sessions.json、dev-r*.md、review-r*.md、final.md 等
├── sessions/
│   └── <role>__<tid>__<sid8>/
│       ├── dialogue.md
│       ├── full-trace.json    # preset=full
│       └── raw/               # preset=full|raw
└── code/                      # --with-diff 或 preset=showcase
    ├── git-status.txt
    └── changes.patch
```

## 边界说明

- **默认自动收录父终端（L0）**：`bind` / `pack` 指定 `--task` 时，会自动从 `meta.json` 的 `parent_id` 与任务终端的 `hc.parent` 追踪触发 `coord` 的上游父终端（若该终端未带 `hc.role` 标签，默认记为 `role: "parent"`）；如不需要收录，可传 `--no-parent`。
- **`pi` 显式传 `--no-session` 时无会话文件**：若启动 `pi` 时显式指定了 `--no-session`，本机不会生成 `.jsonl` 会话文件；`pack` 会在 `case.json` 中显式标记 `status: "no_session_flag"`。
- **活终端已退出**：若前期已执行过 `bind`，可用 `--no-live-bind` 直接依据 `<run_dir>/sessions.json` 完成打包。
- **自定义目录**：可通过 `--gemini-dir` 覆盖 `~/.gemini`，通过 `--pi-dir`（或 `PI_CODING_AGENT_DIR`）覆盖 `~/.pi/agent`。

## 运行测试

```bash
python3 -m unittest -v tools/hc-run-bundle/test_hc_run_bundle.py
```
