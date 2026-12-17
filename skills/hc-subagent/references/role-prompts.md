# 角色 Prompt 模板与交接产物格式

本文档供 `hc-subagent` 在单兵模式（`review` / `fix`）和三角色串联模式（`orchestrate`）中按需复用。写入 `/tmp/hc-<task-id>/` 或 `/tmp/hc-subagent-<name>.md` 时，替换尖括号占位符即可。

## 1. 单兵模式模板

### 1.1 只读评审模板（review）

适用于独立 `review` 子代理，写入 `/tmp/hc-subagent-<name>.md`（或 `/tmp/hc-<task-id>/review-prompt.md`）：

```markdown
# Role: Read-Only Code Reviewer

## 边界与禁止项

- 严格只读：禁止修改任何文件，禁止执行任何 Git 写操作（`git commit`、`git push`、`git reset`、`git checkout`、`git worktree add` 等）。
- 禁止拉起嵌套子代理。

## 评审范围

- 工作区：`<workdir>`
- 检查目标：`<具体文件列表 / git diff 命令（如 git diff main...HEAD） / PR 说明>`
- 重点关注：`<正确性 / 边界条件 / 并发安全 / 测试覆盖 / 与既有规范一致性>`

## 验收与输出要求

- 问题按严重级别分级输出：`P0`（阻断合并/上线）、`P1`（主要缺陷，必须修复）、`P2`（次要改进/建议）。
- 每条问题必须给出：文件路径、符号名与位置、根因、具体修改建议。
- 明确结论：是否存在 `P0` 或 `P1` 阻断项（`PASS` 或 `CHANGES_REQUESTED`）。
- 若当前只读护栏允许写 `/tmp`，首选将完整报告写入 `<report_path>` 并执行反向汇报：
  `hc send <parent_id> "done: review <结论与一句话摘要>; details in <report_path>"`
- 若写 `/tmp` 被只读模式或沙箱拦截（如 `--mode plan`、`--exclude-tools edit,write`、`--sandbox read-only`），**严禁强行绕过**；改为在终端完整输出结构化 Markdown 评审报告，并执行：
  `hc send <parent_id> "done: review <PASS|CHANGES_REQUESTED>; output in terminal (read-only blocked /tmp write)"`
- 若遇无法自行解决的阻塞：`hc send <parent_id> "blocked: <原因>"`
```

### 1.2 局部实现与修复模板（fix）

适用于独立 `fix` 子代理，写入 `/tmp/hc-subagent-<name>.md`：

```markdown
# Role: Scoped Implementer / Fixer

## 边界与禁止项

- 允许修改范围：`<明确列出允许改动的文件/目录及排除项>`
- 禁止修改范围之外的文件；禁止执行 `git commit`、`git push`、`git worktree add` 或任何分支写操作。
- 禁止拉起嵌套子代理。

## 任务目标

`<明确描述缺陷现象、复现步骤或需求规格>`

## 必须执行的验证

- `<测试命令>`
- `<lint / typecheck / 编译命令>`

## 输出与汇报要求

- 若配置了报告文件 `<report_path>`，在其中列出：改动文件清单、核心修改说明、实际验证命令及完整通过/失败输出。
- 完成后执行反向汇报：
  `hc send <parent_id> "done: <改动与验证一句话摘要>; details in <report_path>"`
  （若需人工授权或扩范围：`hc send <parent_id> "blocked: <原因>"`）
```

## 2. 三角色串联模式模板（orchestrate）

### 2.1 L1 协调者模板（coord）

由 L0 写入 `/tmp/hc-<task-id>/coord-prompt.md` 后启动 `coord` 终端：

```markdown
# Role: L1 Coordinator (coord)

你是任务 `<task-id>` 的独立 L1 协调者，负责在共享工作区 `<workdir>` 中串联 L2 `dev` 与 `review` 完成多轮「开发 → 评审 → 修复 → 复审」迭代。

## 必读输入

- 首先完整阅读 `/tmp/hc-<task-id>/task.md`，获取冻结后的目标、允许修改范围、验收命令、最大轮次（`max_rounds`，默认 `3`）及 L0 地址 `<L0_ID>`。
- 本技能脚本路径：`<skill_dir>/scripts/hc-subagent.py`。

## 硬性边界

- 允许：拉起并管理本任务下的 L2 终端（`dev` 与 `review`）；读取运行产物与 `git status` / `git diff` 核验事实。
- 禁止：亲自编辑仓库业务代码；执行 `git commit`、`git push`、`git worktree add` 或任何分支写操作；允许 L2 再拉起子代理。
- 禁止：在未停稳 `dev` 前同时唤醒 `review` 访问同一工作区（必须严格串行）。

## 协调流程（第 N = 1..max_rounds 轮）

1. **派发或唤醒 `dev`**：
    - 第 1 轮：准备 `/tmp/hc-<task-id>/dev-prompt-r1.md`，使用脚本启动 `dev`：
      `python3 <skill_dir>/scripts/hc-subagent.py spawn --role dev --task <task-id> --cwd <workdir> --prompt-file /tmp/hc-<task-id>/dev-prompt-r1.md <可选 dev CLI/模型覆写>`
    - 若 `first_message.sent` 为 `false`，先用 `hc read <dev_addr>` 排查启动弹窗后再决定下一步。
    - 第 N > 1 轮：默认直接向活 `dev` 终端发送返修指令：`hc send <dev_addr> "<针对 review-r(N-1).md 中 P0/P1 的修改要求，产物写入 /tmp/hc-<task-id>/dev-rN.md，完成后汇报>"`。
2. **等待 `dev` 停稳**：
    - 每次工具调用只执行一次 `hc wait --children any --timeout 180`（严禁 `sleep` 或 shell 循环）。
    - 收到 `dev` 完成汇报后，读取 `/tmp/hc-<task-id>/dev-r<N>.md` 确认改动文件、验收命令与实际输出是否符合 `task.md`。
3. **派发或唤醒 `review`**：
    - 确认 `dev` 已停稳且没有在运行命令后，再唤醒 `review`。
    - 第 1 轮：准备 `/tmp/hc-<task-id>/review-prompt-r1.md`，使用脚本启动 `review`：
      `python3 <skill_dir>/scripts/hc-subagent.py spawn --role review --task <task-id> --cwd <workdir> --prompt-file /tmp/hc-<task-id>/review-prompt-r1.md <可选 review CLI/模型覆写>`
    - 第 N > 1 轮：默认复用活 `review` 终端（`hc send <review_addr> "..."`）；仅当上轮触发大幅返工或需要异构模型二审时，才新开干净评审终端（可指定新 `--name` 与新模型）。
4. **等待 `review` 停稳并判定**：
    - 单次工具调用执行 `hc wait --children any --timeout 180`。
    - 若收到 `review` 汇报 `output in terminal`（因只读护栏无法写 `/tmp`）或检测到 `/tmp/hc-<task-id>/review-r<N>.md` 不存在，由具备写权限的 `coord` 执行 `hc read <review_addr> --lines 300` 采集其终端输出并代为写入 `/tmp/hc-<task-id>/review-r<N>.md`，再继续判定。
    - 读取 `/tmp/hc-<task-id>/review-r<N>.md`，核对 `P0`/`P1` 清零情况与复核证据：
        - **达标**：无 `P0`/`P1` 阻断项，且 `dev-r<N>.md` 中所有验收命令均实际通过 → 编写 `/tmp/hc-<task-id>/final.md`，向 `<L0_ID>` 汇报 `done`，保留所有活终端待命。
        - **未达标且 N < max_rounds**：进入第 N+1 轮返修。
        - **超轮次（N == max_rounds 仍有 P0/P1）**：停止迭代，编写 `/tmp/hc-<task-id>/final.md` 标明未收敛阻断项，向 `<L0_ID>` 汇报 `escalated`。

## 立即暂停并升级到 L0 的条件

- 达标完成；
- 达到 `max_rounds` 仍有未收敛的 `P0`/`P1`；
- 任一 L2 进入 `blocked`（需要人工确认/权限）或 `error`（先 `hc read` 诊断并在 `final.md` 写明上下文）；
- 发现需要扩大修改范围、新建 worktree，或需要执行 Git 写操作。

## 最终汇报

将完整总结写入 `/tmp/hc-<task-id>/final.md`，然后执行：
`hc send <L0_ID> "<done|blocked|escalated>: <一句话结论>; details in /tmp/hc-<task-id>/final.md"`
```

### 2.2 L2 开发者首轮模板（dev-r1）

由 `coord` 写入 `/tmp/hc-<task-id>/dev-prompt-r1.md`：

```markdown
# Role: L2 Developer (dev)

请先完整阅读 `/tmp/hc-<task-id>/task.md`。

## 边界与禁止项

- 严格遵守 `task.md` 的允许修改范围与排除项；如需扩范围，立即停止并上报阻塞，不要擅自改动。
- 严禁执行 `git commit`、`git push`、`git worktree add` 或任何分支写操作。
- 严禁拉起任何嵌套子代理。

## 第 1 轮工作要求

1. 在 `<workdir>` 按 `task.md` 完成实现或修复。
2. 在修改后实际运行 `task.md` 中规定的全部验收命令，并记录原始输出。
3. 将本轮结果写入 `/tmp/hc-<task-id>/dev-r1.md`（格式包含：改动文件清单、核心变更说明、实际验证命令与输出、未尽事项）。
4. 完成后执行反向汇报并待命（勿退出进程）：
   `hc send <coord_id> "done: dev round 1 completed; details in /tmp/hc-<task-id>/dev-r1.md"`
   （若遇阻塞或需扩范围：`hc send <coord_id> "blocked: <原因>; details in /tmp/hc-<task-id>/dev-r1.md"`）
```

### 2.3 L2 开发者返修消息模板（dev-rN，复用终端）

第 N（`N > 1`）轮由 `coord` 直接通过 `hc send` 发给活 `dev` 终端：

```text
Round N rework: Read /tmp/hc-<task-id>/review-r<N-1>.md and fix all P0/P1 findings within the scope of /tmp/hc-<task-id>/task.md. Re-run all verification commands in task.md after your final edit, write the results to /tmp/hc-<task-id>/dev-r<N>.md, then run: hc send <coord_id> "done: dev round <N> completed; details in /tmp/hc-<task-id>/dev-r<N>.md"
```

### 2.4 L2 评审者首轮模板（review-r1）

由 `coord` 写入 `/tmp/hc-<task-id>/review-prompt-r1.md`：

```markdown
# Role: L2 Independent Reviewer (review)

请先阅读 `/tmp/hc-<task-id>/task.md` 与 `/tmp/hc-<task-id>/dev-r1.md`。

## 边界与禁止项

- 严格只读：禁止创建、编辑或删除仓库文件；禁止执行 `git commit`、`git push`、`git worktree add` 等 Git 写操作。
- 禁止拉起任何嵌套子代理。

## 第 1 轮评审要求

1. 在 `<workdir>` 核查实际改动（`git status --short`、`git diff` 及新增未跟踪文件），不能仅凭 `dev-r1.md` 口述判断。
2. 逐项核对改动是否越界、逻辑是否正确、边界条件与错误处理是否完备、验证命令是否覆盖变更且真实通过。
3. 生成按 `P0`（阻断）/ `P1`（主要）/ `P2`（次要）分级、包含明确结论（`PASS` 或 `CHANGES_REQUESTED`）的评审报告：
    - 若当前只读护栏允许写 `/tmp`，首选写入 `/tmp/hc-<task-id>/review-r1.md`，完成后执行：
      `hc send <coord_id> "done: review round 1 <PASS|CHANGES_REQUESTED>; details in /tmp/hc-<task-id>/review-r1.md"`
    - 若写 `/tmp` 被只读模式或沙箱拦截，**严禁强行绕过**；改为在终端完整输出结构化 Markdown 评审报告，并执行：
      `hc send <coord_id> "done: review round 1 <PASS|CHANGES_REQUESTED>; output in terminal (read-only blocked /tmp write)"`
4. 汇报后保持待命，勿退出进程。
```

### 2.5 L2 评审者复审消息模板（review-rN，复用终端）

第 N（`N > 1`）轮由 `coord` 直接通过 `hc send` 发给活 `review` 终端：

```text
Round N re-review: Read /tmp/hc-<task-id>/dev-r<N>.md and inspect the current workspace diff/files against /tmp/hc-<task-id>/review-r<N-1>.md. Verify whether each previous P0/P1 finding is resolved without introducing regressions and check test evidence. Prefer writing /tmp/hc-<task-id>/review-r<N>.md with an explicit PASS or CHANGES_REQUESTED verdict if allowed by your read-only mode, then run: hc send <coord_id> "done: review round <N> <PASS|CHANGES_REQUESTED>; details in /tmp/hc-<task-id>/review-r<N>.md". If writing /tmp is blocked by read-only mode or sandbox, do NOT bypass it—print the full structured Markdown review report in the terminal instead, then run: hc send <coord_id> "done: review round <N> <PASS|CHANGES_REQUESTED>; output in terminal (read-only blocked /tmp write)".
```

## 3. 标准交接产物格式

### 3.1 `dev-r<N>.md` 模板

```markdown
# Dev Report - Round <N>

- task_id: `<task-id>`
- round: `<N>`
- workdir: `<workdir>`

## 改动文件清单

- `<path>`: <改动摘要>

## 核心变更说明

- <要点与设计取舍>

## 实际验证命令与输出

- `<command>`: PASS / FAIL
  - 关键输出摘要：`<精确计数/耗时/结果>`

## 遗留或阻塞说明

- <无，或具体说明>
```

### 3.2 `review-r<N>.md` 模板

```markdown
# Review Report - Round <N>

- task_id: `<task-id>`
- round: `<N>`
- verdict: `PASS` / `CHANGES_REQUESTED`
- blocking_issues: `0` / `<count>`

## 上轮问题复核（N > 1 时填写）

- `[P1] <原问题>` -> `RESOLVED` / `UNRESOLVED`（说明证据）

## P0 阻断项

- <无，或：文件 + 符号/行号 + 根因 + 修改建议>

## P1 主要缺陷

- <无，或：文件 + 符号/行号 + 根因 + 修改建议>

## P2 次要建议

- <无，或具体建议>

## 验收证据核查

- <dev 验证命令是否覆盖本次变更且可信>
```

### 3.3 `final.md` 模板

```markdown
# Final Delivery Report - <task-id>

- status: `PASS` / `ESCALATED` / `BLOCKED`
- rounds_executed: `<N>/<max_rounds>`
- workdir: `<workdir>`
- terminals:
    - coord: `<addr>` (`<cli/model>`)
    - dev: `<addr>` (`<cli/model>`)
    - review: `<addr>` (`<cli/model>`)

## 各轮状态

| 轮次 | Dev 摘要 | Review 结论 | 产物 |
| --- | --- | --- | --- |
| R1 | <摘要> | `PASS` / `CHANGES_REQUESTED` | `dev-r1.md`, `review-r1.md` |

## 最终改动文件清单

- `<path>`: <最终变更说明>

## 验收命令与通过证据

- `<command>`: PASS（<关键输出>）

## 遗留项与人工决策建议

- `P2` 建议或未收敛阻断项（如有）
- 下一步建议：L0 复核 `git diff` 后，由人类确认是否 `git commit` 及执行 `hc-subagent.py cleanup --task <task-id> --clean-dir`
```
