---
name: task-retro
description: 对刚完成的编码、排障或多 Agent 任务做只读复盘蒸馏，输出事实快照、本仓 AGENTS.md / Makefile 规则候选、跨项目或 Skill 反哺建议及可选交付摘要。适用于任意单 Agent 会话收尾手动触发，或 hc-subagent 结束（final.md 之后、cleanup --clean-dir 之前）由 L0 或只读子代理调用。
---

# task-retro

在任务收尾或清理运行目录前，用低噪音、只读、提案驱动的方式把本轮真实踩坑沉淀为可复用资产。

## 1. 收集事实（不靠猜测）

- 若当前仓库存在指定或活跃的 `.hc-runs/<task-id>/`，读取其中的 `meta.json`、`task.md`、`dev-r*.md`、`review-r*.md`、`final.md`、文件时间戳与 `git diff --stat`。
- 若无 `.hc-runs/` 目录，直接基于当前会话记录、`git status --short`、`git diff --stat` 与本轮真实测试/报错输出。
- 提规则建议前，先检查目标仓库现有的 `AGENTS.md`、`Makefile` 或相关文档，避免重复提出已有约定。

## 2. 输出精简提案

只输出以下结构，允许任意建议项写「无」，禁止为了凑数灌水：

1. **事实快照（3–5 行）**：改动规模、迭代轮次与耗时（如有）、关键阻断或返工根因。
2. **本仓规则候选（最多 3 条，无则写无）**：只收可跨任务复用的工程边界、踩坑模式或测试环境兜底；每条附可直接粘贴进 `AGENTS.md` / `Makefile` 的 2–4 行片段，并标明出处（如具体报错或评审编号）。
3. **跨项目 / Skill 反哺候选（最多 2 条，无则写无）**：
    - 跨项目共性发现：标明建议写入 `cross-project-findings-ledger`。
    - 编排或 Prompt 缺陷：指明目标 Skill（如 `hc-subagent`）与具体改法。
4. **交付辅助（按需）**：仅在用户需要时附精简 Commit 草案（对齐 `git-commit-style`）或技术博客复盘锚点（落盘对齐 `markdown-conventions`）。

## 3. 硬边界

- **严格只读、提案驱动**：默认只输出复盘提案，不自动修改 `AGENTS.md`、`Makefile`、`~/.agents/` 或执行任何 Git 写操作；由用户勾选确认后再落盘。
- **单轮顺滑即快速收尾**：若任务一轮通过、无 `P0`/`P1` 且无环境/流程异常，直接给 3 行事实快照并标明「本次无需沉淀新规则」。
