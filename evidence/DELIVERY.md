# 交付记录（dotq / feat/dot-dispatch-cli）

## 提交

- 主提交（代码 + 中文 README + 测试 + 证据）：**`d27437e4482fb5c08b05e8db16c0db1cb9f2499c`**
- 本文件所在提交为该主提交之后的一笔补充记录。
- 分支：`feat/dot-dispatch-cli`；仓库：`CoderJackie/delivery-coordinator`。
- 独立开发目录（worktree）：`E:\Project\dot-dispatch-cli`。
- 未合并 main、未部署、未修改餐饮项目代码；`SKILL.md` 保持原样，README.md 在本分支替换为工具中文文档。

## 离线测试结果

`py -3 tests/run_tests.py` → **27 个用例全部通过，0 失败 / 0 错误**（完整输出见 `evidence/test-results.txt`）。

覆盖：两个执行器各成功/失败/额度阻塞、未登录与权限不足、同 worktree 互斥、不同 worktree 并行、`agy 1.5.25` 的 `--print=<prompt>` 附加式与日志脱敏、超时、`require_commit` 交付核验、取消、进程中断恢复、非零退出不重跑、评论体机器可读性、评论 ID/链接/发送账号、三阶段严格区分、四种终态都发评论、重复评论去重（含别的账号同 event_id 不算本账号已发）、网络断线补发、响应丢失后查重找回评论 ID、补发不重跑 CLI、未配置目标只留待发送回执、`test-comment` dry-run 零请求、缺 PR/授权即拒绝、离线真发一条模拟回执并可去重、配置文件写 Token 被拒绝。

测试用 `tests/fake_cli.py` 与 `tests/fake_github_server.py`（本地假 GitHub REST，仅复刻接口形状，不代表真实 GitHub）。

## 真实验证结果（如实记录）

| 项 | 结果 |
|---|---|
| `codebuddy 2.170.0` | 空临时目录、`-p --output-format json --tools "" --max-turns 1 --no-session-persistence`；退出码 0，但 stderr `401 Authentication required` → **未登录**；目录前后均为空。 |
| `agy 1.5.25` | 使用方重装到 `D:\AI\agy-cli` 并置于用户 PATH 首位；以 `DOTQ_EXTRA_PATH` 显式补路径重测：`--output-format json --mode plan --print=<prompt>`，退出码 0，`status: SUCCESS` / `response: OK` → **已登录可用**；目录前后均为空。 |
| 参数兼容 | 旧写法 `agy --print --output-format json <prompt>` 在 1.5.25 上退出码 2（`--print` 吞掉 `--output-format`）。工具默认已改为 `prompt_via=attached`，并提供 `argv` / `stdin` 开关兼容旧版。 |
| 工具链路级试单 | `evidence/live-agy-dispatch.json`：dotq 自行组装命令调用真实 agy，任务 `succeeded`、退出码 0、worktree 文件前后一致、日志 `--print=<prompt-omitted>`、通知按 `adapter=null` 停在 `pending`。 |
| 真实 GitHub 评论 | **未发送**：未提供明确指定的私有测试 PR 与授权。 |
| Dot 唤醒 | **未验证**：事件触发器由使用方配置。 |

## Dot 需要监听 / 提供（用于真实验证）

1. 监听位置：**私有仓库 `owner/repo` + 固定 PR 编号**（本轮未提供，工具配置里保持为空）。
2. 发送账号：对该 PR 有评论权限的账号 `sender_login`，以及 `auth.method` 能取到的最小权限凭据（`gh_cli` / `git_credential` / `env` / `command`）。本轮未发送，故**没有实际发送账号、试发事件 ID、评论链接**可回报；`evidence/test-comment-dry-run.json` 里的 `event_id` 仅为 dry-run 渲染值，不是真实评论。
3. 触发器条件建议：评论作者 = 发送账号、正文首行 `[DOT-JOB-RESULT v1]`、解析第二行 JSON、按 `event_id` 去重后核对 `status` / `commit_sha`。
4. 试发命令：给出私有测试 PR 与授权后运行
   `dotq --config cfg.json test-comment --pr <N> --owner <O> --repo <R> --confirm-live-send --authorized-by "<授权说明>" --json`，
   用返回的 `event_id`、`github_comment_id`、`github_comment_url` 验证 Dot 是否真能唤醒。
5. `codebuddy` 需自行正常登录（当前 401）；工具不自动登录。

## 三阶段口径

`local_receipt_saved_at`（本地回执已保存）→ `github_comment_accepted_at`（GitHub 已收到评论）→ `dot_acked_at`（Dot 已收到，需显式 `ack --source <真实外部来源> --proof <凭据>`）。本地模拟、`null` 适配器、GitHub 201 都**不会**自动写第三项。
