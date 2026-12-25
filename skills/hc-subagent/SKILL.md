---
name: hc-subagent
description: Spawn independent sub-agents (agy, pi, claude, codex) via herdr-core (hc) in single-shot review/fix mode or 3-role orchestrate mode (coord driving dev and review iterations), with per-role CLI/model overrides, Herdr desktop visibility, structured handoffs (.hc-runs/ with /tmp/hc-runs/ fallback), and strict worktree/git boundaries. Use when the user asks to delegate a code review, bug fix, second-opinion review, parallel workers, or a coordinated dev-review workflow via hc or Herdr.
---

# hc-subagent

通过 `hc`（`herdr-core`）调度独立、可观测、可接管的子终端，支持单兵快捷模式（`review` / `fix`）与三角色协调模式（`orchestrate`），默认挂载到当前 Herdr 桌面空间，并通过 [scripts/hc-subagent.py](scripts/hc-subagent.py) 封装初始化、拉起、状态巡检与清理。

所有角色的完整 Prompt 模板与交接文件结构见 [references/role-prompts.md](references/role-prompts.md)。

## 1. 模式选型

| 模式 | 适用场景 | 拓扑结构 |
| --- | --- | --- |
| `review` | 单次独立只读评审（diff、PR/MR、指定文件、异构模型二审） | L0 → 1 个只读终端 |
| `fix` | 范围明确、可直接验证的局部缺陷修复或小改动 | L0 → 1 个修复终端 |
| `orchestrate` | 需要「实现 → 评审 → 返修 → 复审」多轮收敛的复杂改动 | L0 → L1（`coord`）→ L2（`dev` + `review`） |

## 2. 三层受控拓扑与权限边界

仅允许 **1 层嵌套**（L0 → L1 → L2），严禁 L2 再拉起子代理：

```mermaid
flowchart LR
    L0["L0 主会话（冻结范围 / 确认 worktree / 把关 Git 写操作）"] --> L1["L1 协调者 coord（唯一可拉起 L2，最多 3 轮）"]
    L1 -->|"1. 派发并等待停稳"| Dev["L2 开发者 dev（可写范围受限）"]
    L1 -->|"2. dev 停稳后串行唤醒"| Rev["L2 评审者 review（严格只读）"]
```

- **L0（主会话）**：人类交互入口与总控。负责冻结 `task.md`（目标、允许修改范围、验收命令）、派发前确定工作区、启动 L1（或单兵 `review`/`fix`）、接收最终汇报，并把关 `git commit`、合并与收尾清理。
- **L1（协调者 `coord`）**：唯一允许拉起 L2 子终端的角色。自主驱动 `dev → review → 修复 → 复审`（默认最多 3 轮）。必须确保 `dev` 停稳并退出运行命令后再唤醒 `review` 访问同一工作区，防止读写竞争。
- **L2（`dev` 与 `review`）**：严禁嵌套拉起子代理；全程禁止 `git commit`、`git push`、`git worktree add` 或任何分支写操作。`review` 严格只读。

### L1 自治边界与升级条件（L1 → L0）

L1 在 `max_rounds` 上限内自主迭代，仅在以下 4 类情况暂停并向 L0 汇报：

- **达标**：`review` 确认无 `P0`/`P1` 阻断项，且 `dev` 的本地验收命令实际跑通；
- **超轮次**：达到轮次上限（默认 3 轮）仍有未收敛的 `P0`/`P1`；
- **阻塞或报错**：任一 L2 进入 `blocked`（需要人工确认/授权）或 `error`；
- **触及边界**：需要扩大修改范围、新建 worktree，或需要执行任何 Git 写操作。

## 3. Git 与 Worktree 边界对齐

遵循仓库的 [worktree-management](../worktree-management/SKILL.md) 与 `git-delivery-governance` 契约：

- **新建 worktree 必须前置确认**：默认直接复用当前干净工作区；若需隔离或当前工作区有冲突改动，必须由 L0 先向用户报告并取得确认后执行 `git worktree add`，再把新路径通过 `--cwd` 传给 L1/L2。L1 与 L2 不得自行创建 worktree。
- **Git 写操作归 L0**：L1/L2 仅负责文件改动、验证与只读评审。`git commit`、推送、合并、删除分支或清理 worktree 均由 L0 在人工授权后执行。

## 4. 默认 CLI、模型策略与安全参数

三个角色（`coord`、`dev`、`review`）默认继承调用方当前 CLI 与模型（若无法从终端元数据或 `HC_CALLER_CLI` 识别，则按 `HC_DEFAULT_CLI` > `config.default_cli` > `agy` 回退，并在 stderr 输出 warning），同时支持按角色独立覆写 `--cli`（`agy`、`pi`、`claude`、`codex`）、`--model`、`--effort`、`--thinking`、`--provider`、`--mode` 与可重复 `--extra-arg`。未知的 `--effort`、`--mode`、`--thinking` 值仅向 stderr 输出 warning 并原样透传给目标 CLI。

### 可选零依赖 JSON 配置文件

`spawn` 支持通过标准库 `json` 加载可选配置文件，路径优先级为：

1. `--config <path>`
2. `$HC_SUBAGENT_CONFIG`（非空时）
3. `~/.config/hc-subagent/config.json`（默认路径不存在时静默忽略）

显式指定路径（`--config` 或 `$HC_SUBAGENT_CONFIG`）不存在或无法读取、JSON 解析失败、顶层非对象或字段类型错误时，脚本直接退出（exit code `2`）。未知顶层键、未知 `template_candidates` 角色键、未知 `cli_overrides` CLI 键及未知 `cli_overrides.<cli>` 子键仅向 `stderr` 输出 warning，不阻断执行。

示例配置：

```json
{
  "default_cli": "codex",
  "no_space": false,
  "template_candidates": {
    "review": ["my-reviewer", "reviewer"],
    "dev": []
  },
  "cli_overrides": {
    "codex": {
      "base_args": ["--no-daemon", "--full-auto"],
      "readonly_args": ["--sandbox", "read-only"]
    },
    "pi": {
      "readonly_args": []
    }
  }
}
```

- `default_cli`（`str`）：仅在未传 `--cli` 且无法从调用方元数据 / `HC_CALLER_CLI` 识别时生效；优先级低于 `HC_DEFAULT_CLI`。
- `no_space`（`bool`）：默认 `true`（省略 `herdr.space` 标签）；设为 `false` 时自动探测并附加 `herdr.space` 标签（优先级：`--no-space` / `--space` > `$HC_SUBAGENT_NO_SPACE` > `config.no_space`，`--space` 与 `--no-space` 不可同时使用）。
- `template_candidates`（`dict[str, list[str]]`）：按角色覆写自动匹配的 `hc` 模板名列表；显式传 `[]` 表示该角色不自动匹配模板。
- `cli_overrides.<cli>.base_args`（`list[str]`）：替换该 CLI 的默认基础参数（`codex` 默认为 `["--no-daemon"]`，其他 CLI 默认为 `[]`）；显式传 `[]` 可清空默认基础参数。
- `cli_overrides.<cli>.readonly_args`（`list[str]`）：仅在 `review` 等只读角色且未显式传 `--mode` 时生效，替换内置只读参数；显式传 `[]` 可清空内置只读参数。

### `--extra-arg` 透传

`spawn` 支持可重复传入 `--extra-arg`，用于向目标 CLI 透传额外参数。建议始终使用 `--extra-arg=--flag`（等号形式），避免 `argparse` 将以 `-` / `--` 开头的值误解析为脚本自身选项：

```bash
python3 ~/.agents/skills/hc-subagent/scripts/hc-subagent.py spawn \
    --role dev --task auth-fix --cli codex \
    --extra-arg=--config --extra-arg=foo=bar \
    --prompt "Fix the bug" --dry-run
```

- `--extra-arg` 计入参数覆写（不会自动匹配 `hc` 模板）。
- 参数会插入到各 CLI 的 `prompt` / `agy -i` / `pi --` 之前。
- 若同时显式传 `--template` 与 `--extra-arg`，会在 `stderr` 输出 warning 提示模板模式下 `--extra-arg` 不生效（不阻断执行）。

启动策略按优先级执行：

1. **模板优先**：未覆写 CLI/模型/推理参数，且本机 `hc templates` 存在匹配模板（`review` → `reviewer`/`review`，`dev`/`fix` → `implementer`/`dev`/`fix`，`coord` → `coordinator`/`coord`）时优先使用模板。
2. **CLI 安全参数组装**：无匹配模板或指定覆写时，由 `hc-subagent.py spawn` 按 CLI 自动组装交互式参数：
    - `agy`：只读角色自动带 `--mode plan`，支持 `--model`、`--effort`，以 `-i` 传入首条指令。
    - `pi`：默认持久化会话（需临时不落盘时显式传 `--no-session`），只读角色自动带 `--exclude-tools edit,write`，支持 `--provider`、`--model`、`--thinking`，通过 `@file` 附加长指令。
    - `claude`：只读角色自动带 `--permission-mode plan`，支持 `--model`、`--effort`，以交互位置参数启动（禁用 `-p`/`--print` 一次性模式）。
    - `codex`：默认附加 `--no-daemon`（可通过 `cli_overrides.codex.base_args` 覆写，确保命令受 `hc` 管理），只读角色自动带 `--sandbox read-only`，支持 `--model` 与 `--effort`（映射为 `-c model_reasoning_effort=...`）。

## 5. 双向通信与结构化交接协议

### 共享运行目录与产物

所有中间与交付文档统一写入受控运行目录 `<run_dir>`，按优先级自动解析：

1. **显式覆写**：`--run-dir <path>`（或环境变量 `HC_SUBAGENT_RUN_DIR` / `HC_SUBAGENT_RUNS_ROOT`）。
2. **项目内共享目录（默认，Git 仓库内）**：`<主仓根目录>/.hc-runs/<task-id>/`（通过 `git rev-parse --git-common-dir` 解析主仓根，**跨所有 worktree 天然共享**，且将 `.hc-runs/` 写入本机全局 `~/.gitignore_global` 避免污染团队 `.gitignore`）。
3. **统一临时目录（非 Git 目录回退）**：优先读取环境变量 `HC_SUBAGENT_TMP_ROOT`，否则使用 `<tempfile.gettempdir()>/hc-runs/<task-id>/`（如 `/tmp/hc-runs/<task-id>/`，同时在解析既有任务时保留对历史 `/tmp/hc-runs/<task-id>` 与 `/tmp/hc-<task-id>` 的回退）。

| 文件 | 写入方 | 核心内容 |
| --- | --- | --- |
| `meta.json` | 脚本 `init` | 任务元信息（`task_id`、`scope`、`project`、`repo_root`、`workdir`、`created_at`），供 `list` / `prune` 识别归属与生命周期 |
| `task.md` | L0 | 冻结后的任务目标、允许修改范围与排除项、验收命令、最大轮次、约束边界与实际 `runtime_dir` |
| `dev-r<N>.md` | `dev` | 第 N 轮改动文件清单、核心变更说明、实际验证命令与输出 |
| `review-r<N>.md` | `review`（只读拦截时由 `coord` 代写） | 第 N 轮按 `P0`/`P1`/`P2` 分级的发现、上轮问题复核结论、是否放行；只读模式无法写 `<run_dir>` 时由 `review` 在终端输出完整报告，`coord` 通过 `hc read` 采集代写 |
| `final.md` | `coord` | 汇总报告：各轮状态、最终改动清单、验证证据、遗留项与人工决策建议 |

### 反向汇报与等待规则

- **反向汇报**：子终端完成或阻塞时执行 `hc send <parent_id> "<状态与一句话摘要>; details in <文件路径>"`；只读 `review` 若因护栏拦截无法写 `<run_dir>`，不得强行绕过，改为在终端输出完整 Markdown 报告并汇报 `output in terminal (read-only blocked write)`。
- **单次等待规则**：L0/L1 每次工具调用**只执行一次** `hc wait --children any` 或 `hc wait --children all`（禁止 `sleep`、轮询循环或单次调用内多次 wait），以便 `reason: message` 及时送达当前上下文。
- **`hc read` 定位**：仅用于异常诊断、超时检查、`first_message.sent` 恢复，以及只读 `review` 无法写入 `<run_dir>` 时由 `coord`（或 L0）通过 `hc read <review_addr> --lines 300` 采集终端输出并代为落盘，不作为常规写权限子终端的主交接通道。

## 6. 终端复用、Herdr 可见性与收尾

- **活终端复用**：多轮迭代中，`dev` 与 `review` 默认通过 `hc send` 复用同一活终端；仅当上轮评审触发大幅返工，或需要异构模型做独立二审时，才新开干净的评审终端。
- **Herdr 可见性与统一标签**：默认省略 `herdr.space` 标签（`no_space: true`）；如需挂载到当前 `herdr.space`，可通过显式 `--space <id>`、`$HC_SUBAGENT_NO_SPACE=0` 或配置文件 `no_space: false` 启用（启用后先查 `hc get "$HC_TERMINAL_ID" --json`，兜底 `herdr-app ls`）。统一附加标签：
    - `herdr.space=<space_id>`
    - `hc.task=<task-id>`
    - `hc.role=coord|dev|review|fix`
    - `hc.parent=<parent_id>`
- **保留优先**：达标汇报 L0 后默认保留活终端，方便人类随时 `hc attach` 接管或追问；仅在 L0/用户确认收尾后，执行 `cleanup` 统一 `hc kill && hc rm` 并清理 `<run_dir>`；日常可通过 `list` 与 `prune --dry-run` 巡检并回收项目内 `.hc-runs/` 及 `/tmp/hc-runs/` 中的孤儿目录。

## 7. Launcher 脚本速查

使用 [scripts/hc-subagent.py](scripts/hc-subagent.py)（零外部依赖，Python 3 标准库）：

```bash
# 1. 初始化任务运行目录（Git 仓内默认 <repo>/.hc-runs/<task-id>/，非 Git 回退 /tmp/hc-runs/<task-id>/）
python3 ~/.agents/skills/hc-subagent/scripts/hc-subagent.py init \
    --task auth-fix \
    --goal "修复 token 刷新竞态并补齐单测" \
    --scope "src/auth/ 及 tests/auth/" \
    --verify "pytest tests/auth/ -q" \
    --workdir "$PWD"

# 2. 预览（--dry-run）或实际拉起 L1 协调者（继承当前 CLI 与模型）
python3 ~/.agents/skills/hc-subagent/scripts/hc-subagent.py spawn \
    --role coord \
    --task auth-fix \
    --cwd "$PWD" \
    --prompt-file .hc-runs/auth-fix/coord-prompt.md \
    --dry-run

# 3. 异构模型拉起只读评审（例：claude 或 pi）
python3 ~/.agents/skills/hc-subagent/scripts/hc-subagent.py spawn \
    --role review \
    --task auth-fix \
    --cwd "$PWD" \
    --cli pi --model anthropic/claude-sonnet-4 --thinking medium \
    --prompt-file .hc-runs/auth-fix/review-prompt-r1.md

# 4. 按 hc.task 查看本任务全部终端与运行目录产物
python3 ~/.agents/skills/hc-subagent/scripts/hc-subagent.py status --task auth-fix

# 5. 用户确认收尾后预览并清理任务终端与运行目录
python3 ~/.agents/skills/hc-subagent/scripts/hc-subagent.py cleanup --task auth-fix --clean-dir --dry-run
python3 ~/.agents/skills/hc-subagent/scripts/hc-subagent.py cleanup --task auth-fix --clean-dir

# 6. 巡检与安全回收项目内 .hc-runs/ 与 /tmp/hc-runs/ 中的孤儿目录
python3 ~/.agents/skills/hc-subagent/scripts/hc-subagent.py list
python3 ~/.agents/skills/hc-subagent/scripts/hc-subagent.py prune --older-than 7 --dry-run
python3 ~/.agents/skills/hc-subagent/scripts/hc-subagent.py prune --older-than 7
```

## 8. 执行流程

### 单兵模式（`review` / `fix`）

1. 明确范围与验收命令，执行 `init --task <task-id>` 初始化 `<run_dir>`（或直接写入 `.hc-runs/<name>/prompt.md` / `/tmp/hc-runs/<name>/prompt.md`），按 [references/role-prompts.md](references/role-prompts.md) 第 1 节填写指令。
2. 调用 `hc-subagent.py spawn --role review|fix ...` 拉起子终端，确认 `first_message.sent` 不为 `false`。
3. 在下一次工具调用中运行一次 `hc wait <addr> --timeout 180`（或 `hc wait --children any`）。
4. 收到汇报后读取报告文件（若只读 `review` 因护栏拦截改在终端输出，则用 `hc read <addr> --lines 300` 采集）；若为 `fix`，额外核查 `git status --short`、`git diff` 与真实测试结果。
5. 向用户交付结论；用户确认收尾后再清理终端与运行目录。

### 三角色串联模式（`orchestrate`）

1. **L0 冻结与建档**：确认工作区路径（如需新建 worktree 先请示用户），优先读取目标仓 `Makefile` / `AGENTS.md` 的测试入口并做最小化探活确认验收命令在本机可执行，再运行 `hc-subagent.py init --task <task-id> ...` 获取 `<run_dir>`（默认 `<主仓根目录>/.hc-runs/<task-id>`，非 Git 回退 `/tmp/hc-runs/<task-id>`）并补全 `<run_dir>/task.md`。
2. **L0 启动 L1**：按 [references/role-prompts.md](references/role-prompts.md) 第 2.1 节写入 `<run_dir>/coord-prompt.md`，运行 `hc-subagent.py spawn --role coord --task <task-id> ...`。
3. **L1 自主串联 L2**：L1 读取 `<run_dir>/task.md`，严格串行驱动 `dev`（写入 `dev-r<N>.md` 并跑通验收命令）→ 停稳后唤醒 `review`（写入 `review-r<N>.md` 分级评审；若只读拦截无法写 `<run_dir>`，则终端输出并由 `coord` 通过 `hc read` 采集代写）→ 未清零 `P0`/`P1` 则先落盘 `*-prompt-r<N>.md` 再复用终端返修与复审（默认最多 3 轮）。
4. **L1 升级或交付 L0**：满足达标、超轮次、阻塞/报错或触及边界时，L1 写入 `<run_dir>/final.md` 并 `hc send <L0_ID>` 汇报，保留 L2 活终端。
5. **L0 复核与收尾**：L0 阅读 `final.md` 并抽检仓库 `git diff` 与验证证据；若本轮出现多轮返修、`P0` 缺陷或环境契约偏差，可在清理前按需调用 [task-retro](../task-retro/SKILL.md) Skill 蒸馏规则提案；经用户确认后依次处理 Git 提交/合并及 `hc-subagent.py cleanup --task <task-id> --clean-dir`。

## 9. Gotchas

- **禁止嵌套 `tmux`**：`hc` 原生持久化终端并支持 `hc attach`，不要在子终端外再套 `tmux`。
- **禁止 `sleep` 轮询与同调多等**：始终使用 `hc wait`；每次工具调用只执行一次 `hc wait`，避免阻塞 `reason: message` 投递。
- **校验 `first_message.sent`**：带首条任务启动时若 `first_message.sent` 为 `false`，先用 `hc read <t>` 检查信任/权限弹窗并处理，不要盲目重发。
- **生命周期状态不等于验收通过**：`idle` / `done` 仅代表轮次静默或上报信号；L1/L0 必须以产物报告、`git diff` 与实际命令输出为准。
- **子终端生命周期**：子终端默认随父终端退出而结束；仅在需要脱离父进程存活时显式传入 `--outlive-parent`。
- **`hc send` 首次权限弹窗（`agy`）**：`agy` 子终端首次向父终端执行 `hc send <parent_id>` 时，可能触发 `blocked (permission)` 权限确认弹窗；建议在首次弹窗中持久化放行 `hc` 前缀，避免多轮 `orchestrate` 每次反向汇报都被打断。
- **保持 `OSC 7501` 状态上报**：使用交互式 CLI 启动（避免 `pi -p`、`claude -p`），确保 `hc wait` 与 Herdr 桌面能准确识别 `working`、`blocked`、`done`、`error`。
