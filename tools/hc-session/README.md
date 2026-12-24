# hc-session

在 Herdr 的 `hc` (herdr-core) 终端中运行 `agy` (Antigravity CLI) 或 `pi` 时，记录当前终端对应的 session id，并提供按终端 ID 查询的命令 `hc-session get <终端ID> [--wait 秒] [--socket 路径]`。

## 组成

- [agy-hook.sh](./agy-hook.sh)：POSIX `sh` hook，注册在 `~/.gemini/config/hooks.json` 的独立 `hc-session` 分组（`SessionStart`、`PreInvocation`）。任何情况下 stdout 只输出 `{}` 并以 0 退出。
- [pi-hc-session.ts](./pi-hc-session.ts)：`pi` TypeScript 扩展，监听 `session_start`（覆盖启动、重载、`/new`、`/resume`、`/fork`），读取 `ctx.sessionManager.getSessionId()`。
- [hc_session.py](./hc_session.py)：Python 3 标准库实现的查询命令 `hc-session get <终端ID> [--wait 秒] [--socket 路径]`。
- [install.sh](./install.sh)：可重复执行的部署脚本，支持 `--dry-run`，预检 `hooks.json` 后原子安装，保留已有分组与文件权限/软链接，修改前备份。
- [uninstall.sh](./uninstall.sh)：可重复执行的卸载脚本，先清理 `hooks.json` 分组再删除脚本文件（避免悬空 hook），修改前备份，默认保留缓存目录 `~/.cache/hc-session/`。
- [test_hc_session.py](./test_hc_session.py)：自动化测试（伪造 stdin、环境变量、mock `hc` 与 `node` 实跑 `pi` 扩展）。

## 默认安装位置

执行 `install.sh` 后写入：

| 用途 | 默认路径 | 覆盖环境变量 |
| :--- | :--- | :--- |
| 查询命令 | `~/.local/bin/hc-session` | `HC_SESSION_BIN_DIR` |
| `agy` hook 脚本 | `~/.gemini/config/hooks/hc-session-agy.sh` | `HC_SESSION_HOOKS_DIR` |
| `agy` hooks 配置 | `~/.gemini/config/hooks.json` | `HC_SESSION_HOOKS_CONFIG` |
| `pi` 扩展 | `~/.pi/agent/extensions/hc-session.ts` | `HC_SESSION_PI_EXT_DIR` |

> 若 `~/.local/bin` 不在 `PATH` 中，请将其加入 shell 配置。

## 统一记录格式

原子写入（同目录临时文件 + `rename`）到 `~/.cache/hc-session/<sock_hash>__<terminal_id>.json`（可通过 `HC_SESSION_CACHE_DIR` 覆盖）：

```json
{
  "agent": "agy",
  "session_id": "conversation-or-session-id",
  "terminal_id": "t14c",
  "pid": 76186,
  "cwd": "/path/to/repo",
  "updated_at": "2026-12-24T09:00:00Z"
}
```

- **socket 解析顺序（三端完全一致）**：
  1. `HC_TERMINAL_SOCKET`（`hc` 终端内自动注入）
  2. `HC_SOCKET`
  3. `${XDG_RUNTIME_DIR:-${XDG_STATE_HOME:-~/.local/state}}/herdr-core/${HC_SESSION:-default}/default.sock`
- `sock_hash` 为上述 socket 路径的 SHA-256 前 16 位 hex，避免不同 `hc` 实例串号。
- `pid` 为 agent 进程 PID（`agy` 通过 `hooks.json` 中的 `HC_SESSION_AGENT_PID="$PPID"` 传入，`pi` 直接使用 `process.pid`）。

## 部署与卸载

先预演：

```sh
./tools/hc-session/install.sh --dry-run
```

确认后正式部署：

```sh
./tools/hc-session/install.sh
```

卸载（默认保留 `~/.cache/hc-session/` 缓存与日志）：

```sh
./tools/hc-session/uninstall.sh --dry-run
./tools/hc-session/uninstall.sh
```

## 查询

```sh
hc-session get t14c
hc-session get t14c --wait 5
hc-session get t14c --socket /path/to/other.sock
```

- 从 `hc` 终端外部查询非默认实例时，可传 `--socket` 或设置 `HC_SOCKET`。
- 校验记录里的 `pid` 是否存活，并在 `hc` 可用时调用 `hc get --json -- <终端ID>` 校验终端为 `live` 且 `record.pid` 与 `foreground.pid` 匹配（或为其祖先）。
- 若 `hc` 不在 `PATH` 中，降级为仅校验记录 `pid` 存活；若 `hc` 存在但返回错误、或无 `foreground` 字段且 `record.pid` 不在终端根 shell 进程树内，均视为过期并返回非 0。
- 超时、查不到、进程已退出或前台进程对不上时，返回非 0 退出码，绝不猜“最近的会话”。

## 运行测试

```sh
python3 -m unittest -v tools/hc-session/test_hc_session.py
```

## 边界处理

- 无 `HC_TERMINAL_ID` 时静默跳过。
- `agy` 缺少 `cwd` 时优先取 `workspacePaths[0]`，仍为空则置空字符串（不回退 `$(pwd)`，避免误记 `~/.gemini/config`）。
- 嵌套调用保护：若已有记录的 `pid` 仍存活且当前进程是其后代，子进程不会覆盖父会话记录；`pi` 扩展同时忽略非 `tui` 模式（`print`/`json`/`rpc`；无 `ctx.mode` 时回退 `ctx.hasUI === false`）。
- hook 出错时写入 `~/.cache/hc-session/error.log`，不影响 agent 本身。
- `agy` 在发出第一条消息前可能没有 `conversationId`，hook 会静默跳过。
