# 交付记录（dotq / feat/dot-dispatch-cli）

## 提交

- 主提交（工具代码 + 中文 README + 测试 + 证据）：**`d27437e4482fb5c08b05e8db16c0db1cb9f2499c`**
- 第一笔交付记录：`09fd5600e471bf7c36551da9b6cfc28b7616e307`
- **第二轮增量（`token_file` 认证 + 真实 PAT 只读核实）：`0401edef9a0e317f979084c87432d7f6a5ba0da2`**
- 本文件所在提交为上述增量之后的一笔记录更新。
- 分支：`feat/dot-dispatch-cli`；仓库：`CoderJackie/delivery-coordinator`。
- 独立开发目录（worktree）：`E:\Project\dot-dispatch-cli`。
- 未合并 main、未部署、未修改餐饮项目代码；`SKILL.md` 保持原样。

## 离线测试结果

`py -3 tests/run_tests.py` → **34 个用例全部通过，0 失败 / 0 错误**（完整输出见 `evidence/test-results.txt`）。

覆盖：两个执行器各成功/失败/额度阻塞、未登录与权限不足、同 worktree 互斥、不同 worktree 并行、`agy 1.5.25` 的 `--print=<prompt>` 附加式与日志脱敏、超时、`require_commit` 交付核验、取消、进程中断恢复、非零退出不重跑、评论体机器可读性、评论 ID/链接/发送账号、三阶段严格区分、四种终态都发评论、重复评论去重（含别的账号同 event_id 不算本账号已发）、网络断线补发、响应丢失后查重找回评论 ID、补发不重跑 CLI、未配置目标只留待发送回执、`test-comment` dry-run 零请求、缺 PR/授权即拒绝、离线真发一条模拟回执并可去重、配置文件写 Token 被拒绝。

第二轮新增 7 个 `token_file` 用例：带注释行的凭据文件仍能读、Token 不落任何状态/配置/评论文件、凭据文件缺失时只留待发送回执、配置拒绝明文 Token 与缺路径、环境变量展开、`doctor --probe-github` 只读且零写操作、响应丢失后用 `token_file` 补发找回评论且不重跑 CLI。

测试用 `tests/fake_cli.py` 与 `tests/fake_github_server.py`（本地假 GitHub REST，仅复刻接口形状，不代表真实 GitHub）。

## 真实验证结果（如实记录）

| 项 | 结果 |
|---|---|
| `codebuddy 2.170.0` | 空临时目录、`-p --output-format json --tools "" --max-turns 1 --no-session-persistence`；退出码 0，但 stderr `401 Authentication required` → **未登录**；目录前后均为空。 |
| `agy 1.5.25` | 使用方重装到 `D:\AI\agy-cli` 并置于用户 PATH 首位；以 `DOTQ_EXTRA_PATH` 显式补路径重测：`--output-format json --mode plan --print=<prompt>`，退出码 0，`status: SUCCESS` / `response: OK` → **已登录可用**；目录前后均为空。 |
| 参数兼容 | 旧写法 `agy --print --output-format json <prompt>` 在 1.5.25 上退出码 2（`--print` 吞掉 `--output-format`）。工具默认已改为 `prompt_via=attached`，并提供 `argv` / `stdin` 开关兼容旧版。 |
| 工具链路级试单 | `evidence/live-agy-dispatch.json`：dotq 自行组装命令调用真实 agy，任务 `succeeded`、退出码 0、worktree 文件前后一致、日志 `--print=<prompt-omitted>`、通知按 `adapter=null` 停在 `pending`。 |
| **GitHub 凭据只读核实** | `evidence/github-auth-probe.json`（由 `py -3 evidence/github_auth_probe.py` 生成）：使用方提供的本机 `~/.ssh/.github_pat`，`auth.method=token_file`，`doctor --probe-github` 的 `GET /user` 返回 **200**，发送账号 **`CoderJackie`**，classic PAT（21 个 scope）。**只读，未创建/修改任何 GitHub 对象，未输出 Token**；仓库内文件经扫描确认真实 PAT 泄漏计数为 0。 |
| 权限告警 | 该 PAT 含 `repo`、`workflow`、`delete_repo`、`admin:org` 等，远超「发一条 PR 评论」所需。建议换成只对该私有仓库有 `Issues: write` / `Pull requests: write` 的 fine-grained token。工具不修改凭据、不调整权限。 |
| 现存开放 PR（只读） | `GET /search/issues?q=is:pr is:open author:CoderJackie` 只找到 2 个 2015/2016 年的公开仓库 PR，**没有可用的私有测试 PR**。工具未创建仓库或 PR。 |
| 真实 GitHub 评论 | **未发送**：仍未提供明确指定的私有测试 PR 与授权。 |
| Dot 唤醒 | **未验证**：事件触发器由使用方配置。 |

## Dot 需要监听 / 提供（用于真实验证）

1. 监听位置：**私有仓库 `owner/repo` + 固定 PR 编号**（本轮仍未提供，配置里保持为空，不会默认发到餐饮仓库）。
2. 发送账号：**已确定为 `CoderJackie`**；凭据用 `auth.method=token_file` + `auth.token_file=<凭据文件路径>`，`sender_login` 可不填（工具自动用 `GET /user` 解析）。
3. 触发器条件建议：评论作者 = `CoderJackie`、正文首行 `[DOT-JOB-RESULT v1]`、解析第二行 JSON、按 `event_id` 去重后核对 `status` / `commit_sha`。
4. 试发命令：给出私有测试 PR 与授权后运行
   `dotq --config cfg.json test-comment --pr <N> --owner <O> --repo <R> --confirm-live-send --authorized-by "<授权说明>" --json`，
   用返回的 `event_id`、`github_comment_id`、`github_comment_url` 验证 Dot 是否真能唤醒。
5. **本轮没有试发事件 ID，也没有评论链接**：`evidence/test-comment-dry-run.json` 里的 `event_id` 仅为 dry-run 渲染值，不是真实评论。
6. `codebuddy` 需自行正常登录（当前 401）；工具不自动登录。

## 三阶段口径

`local_receipt_saved_at`（本地回执已保存）→ `github_comment_accepted_at`（GitHub 已收到评论）→ `dot_acked_at`（Dot 已收到，需显式 `ack --source <真实外部来源> --proof <凭据>`）。本地模拟、`null` 适配器、GitHub 201、以及「PAT 只读核实通过」都**不会**自动写第三项。
