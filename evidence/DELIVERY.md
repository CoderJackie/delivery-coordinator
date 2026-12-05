# 交付记录（dotq / feat/dot-dispatch-cli）

## 提交

- 主提交（工具代码 + 中文 README + 测试 + 证据）：**`d27437e4482fb5c08b05e8db16c0db1cb9f2499c`**
- 第一笔交付记录：`09fd5600e471bf7c36551da9b6cfc28b7616e307`
- 第二轮（`token_file` 认证 + 真实 PAT 只读核实）：`0401edef9a0e317f979084c87432d7f6a5ba0da2`
- 第三轮记录更新：`4dfa0e80b3d18bfd6a56310504a787b9c357456d`
- **第四轮（按单指定模型 + 模型限量处理）：`00810899badf1f4be0cd5bd630c5c8545e4ac862`**
- **第五轮（按单指定思考等级 `--effort`）：原分支 `2e75bb538b94b6a4b147263b9e1876eb8d300723`；私有仓库 `main` `e3e2a257746358d032006cebd1d6d698d8e8c804`**
- **第六轮（思考等级按单可选、可不填；回执分离请求与确认等级）：原分支 `4b047f2ca91c62562b3efc9141f1008eab116a7f`；私有仓库 `main` `7a62dd7bbe001ab79abdd77237c7249ba7a043f4`**
- 本文件所在提交为上述增量之后的一笔记录更新（两边同为「第六轮交付记录」提交）。
- 分支：`feat/dot-dispatch-cli`；仓库：`CoderJackie/delivery-coordinator`。
- 独立开发目录（worktree）：`E:\Project\dot-dispatch-cli`。
- 另有私有仓库 `CoderJackie/dot-dispatch-cli`（存放工具本身），本机独立 clone 在
  `E:\Project\dot-dispatch-cli-standalone`（分支 `main`）。两边工具文件逐文件 blob 比对一致，
  差异仅为原 worktree 继承的 `SKILL.md`。**该私有仓库不是通知目标**，配置里 `owner/repo/pr_number` 仍为空。
- 未合并 main、未部署、未修改餐饮项目代码；`SKILL.md` 保持原样。

## 离线测试结果

`py -3 tests/run_tests.py` → **61 个用例全部通过，0 失败 / 0 错误**（完整输出见 `evidence/test-results.txt`）。

覆盖：两个执行器各成功/失败/额度阻塞、未登录与权限不足、同 worktree 互斥、不同 worktree 并行、`agy 1.5.25` 的 `--print=<prompt>` 附加式与日志脱敏、超时、`require_commit` 交付核验、取消、进程中断恢复、非零退出不重跑、评论体机器可读性、评论 ID/链接/发送账号、三阶段严格区分、四种终态都发评论、重复评论去重、网络断线补发、响应丢失后查重找回评论 ID、补发不重跑 CLI、未配置目标只留待发送回执、`test-comment` dry-run 零请求、缺 PR/授权即拒绝、配置文件写 Token 被拒绝、`token_file` 认证 7 项。

第四轮新增 10 项模型用例：按单 `--model` 进入命令/台账/回执/评论、无效 ID 被拒、`--fallback-model` 只对支持的 CLI 注入、`models` 只读列清单与额度、`model_quota_exceeded` 独立成态并给出建议模型、默认不自动重跑、`switch-model` 建关联新单且原单保留（命令本身不执行 CLI）、自动切换仅在显式开启时入队且受 `max_auto_switches` 限制、额度解析、401 优先于模型限量。

第五轮新增 8 项思考等级用例：按单 `--effort` 进入命令/台账/回执/评论、配置默认档位也被记录、按执行器拒绝 agy 的 `minimal`（codebuddy 的 `minimal` 放行）、`extra_args` 旧式 `--effort` 去重、`switch-model` 继承与覆盖档位且不执行 CLI、`models`/`doctor` 只读列档位、缺 `effort_flag` 时拒绝、两种 `--help` 档位清单解析。

第六轮把思考等级改为「按任务指定、可不填」并重写判定：新增/改写 17 项用例，覆盖不填不注入、请求与确认分离、原生支持才传原生参数、`agy` 的 `minimal` 明确显示「不支持」且不调用 CLI / 不换模型 / 不改提示词、CLI 回显档位优先、CLI 拒绝参数也算「不支持」、取消与额度阻塞不虚报确认、执行器级默认档位被废弃并报错、CLI `--help` 档位优先于配置声明、缺清单显示「未确认」、`extra_args` 去重、`switch-model` 继承与覆盖、`models`/`doctor` 只读列支持标签。合计 61 项。

测试用 `tests/fake_cli.py` 与 `tests/fake_github_server.py`（本地假 CLI / 假 GitHub REST，仅复刻接口形状，不代表真实服务）。

## 模型支持与限量处理（第四轮）

两个 CLI 都原生支持 `--model`；工具新增按单 `--model` / `--fallback-model`，模型 ID 写入任务台账、本地回执与 PR 评论。`submit` 用 CLI 自己列出的清单校验 ID，拿不到清单则放行、不臆造。

**「模型用到一定量就中断」的三层解法**（前提：CLI 失败不擅自重跑代码任务）：

1. **派单前避开**：`dotq models --json` 只读列出可用模型与 `agy usage` 的按族剩余额度，标出 `low_quota_groups`。
2. **CLI 内部切换（推荐，不产生第二次执行）**：`codebuddy` 原生 `--fallback-model <备用ID>`，在默认模型过载时于**同一次 `--print` 执行内**自动切换；工具只在 `supports_fallback_model=true` 时注入，`agy` 不支持。
3. **事后显式换模型**：输出里出现「模型限量 / 请切换模型」等归为独立阻塞态 `model_quota_exceeded`（区别于账号级 `quota_exceeded`），关键词可配置、不硬编码某个 CLI 的确切报错；只有报错中的 ID 命中已知清单才写 `suggested_model`。任务收口后照常发回执评论，但**默认不重跑**。`switch-model --task-id X --model Y --authorized-by ...` 创建一条关联新单（`parent_task_id`、新 `event_id`）并入队，原任务状态/回执/评论原样保留；命令本身不执行任何 CLI。

`models.auto_switch_on_model_quota` 默认 `false`；显式开启后也只是自动创建一条新的排队任务（配置备用链优先于 CLI 建议模型），受 `max_auto_switches` 限制，每次写 `model_switched` 事件。这是配置授权，不是「擅自重跑」。

## 思考等级：按单可选 + 请求/确认分离（第六轮）

两个 CLI 都原生支持 `--effort`，但档位不完全通用（`--help` 实测）：`codebuddy 2.170.0` 有
`minimal, low, medium, high, xhigh, max` 六档；`agy 1.5.25` 只有后五档、**没有 `minimal`**。

- **只按任务指定、可不填**：`submit --effort <档位>` / `switch-model --effort <档位>`；删掉执行器级
  默认档位，配置里再写 `executors.<name>.effort` 会直接报错，避免悄悄给没填的单注入参数。
  不填时命令里不出现任何相关参数，也不改写任务正文。
- **支持就用 CLI 原生参数**：档位清单优先取 CLI `--help` 实解析（`available_efforts`），拿不到才用配置
  `supported_efforts` 兜底，并要求 `--help` 里确有 `effort_flag`。判定为 `native_supported` 才把
  `--effort <档位>` 注入命令。
- **不支持就明确显示「不支持」**：`submit --json` / `status --json` / 本地回执 / PR 评论都给出
  `effort_label="不支持"`；该单 **worker 不调用 CLI**，收口为 `failed` /
  `effort_unsupported_cli_not_executed`，`confirmed_effort=null`。不换模型、不建换模型新单、
  不往提示词里塞档位、不假装成功。CLI 与配置都拿不到档位清单时标签为「未确认」，同样不执行 CLI。
- **回执分别记录两档**：`requested_effort`（按单请求值，派单即确定）与 `confirmed_effort`
  （实际确认生效值）。后者只在 CLI 跑完、未拒绝原生参数、未被认证/额度/权限/超时阻塞时写入；
  CLI 若回报实际档位则采信回报值，不回显时依据「原生清单 + 参数未被拒绝」确认并在
  `effort_note` 写明。取消、中断、失败、阻塞、不支持一律为 `null`。
  另有 `effort_status` / `effort_label` / `effort_note`；旧字段 `effort` 保留为 `confirmed_effort`
  的兼容别名。`status --json` / `list --json` / PR 评论同样带这一组字段，便于按难度回看历史派单。
- `build_argv` 自动剔除 `extra_args` 里旧式手写的 `--effort`；`switch-model` 不填则继承原单
  **请求的等级**、填了则覆盖并重新判定，命令本身不执行 CLI。
- **边界**：`--effort` 只调推理强度，不能当作绕过模型额度限量的手段（额度按模型族计）；
  工具不会因为调低档位而自动重跑任务。

## 真实验证结果（如实记录）

| 项 | 结果 |
|---|---|
| `codebuddy 2.170.0` | 空临时目录、`-p --output-format json --tools "" --max-turns 1 --no-session-persistence`；退出码 0，但 stderr `401 Authentication required` → **未登录**；目录前后均为空。 |
| `agy 1.5.25` | 使用方重装到 `D:\AI\agy-cli` 并置于用户 PATH 首位；`--output-format json --mode plan --print=<prompt>`，退出码 0，`status: SUCCESS` / `response: OK` → **已登录可用**；目录前后均为空。 |
| 参数兼容 | 旧写法 `agy --print --output-format json <prompt>` 在 1.5.25 上退出码 2。工具默认 `prompt_via=attached`，并提供 `argv` / `stdin` 开关。 |
| 工具链路级试单（第六轮复跑） | `evidence/live-agy-dispatch.json`：dotq 自行组装 `agy --output-format json --mode plan --effort low --print=<prompt-omitted>` 调用真实 agy 1.5.25，退出码 0、`succeeded`，任务/回执 `requested_effort=low`、`confirmed_effort=low`、`effort_status=native_supported`、`effort_note` 写明「CLI 未回显档位；依据 CLI --help 原生清单 + 参数未被拒绝确认」。同一脚本第二单 `--effort minimal` 得到 `effort_label=不支持`、`confirmed_effort=null`、`cli_exit_code=null`（CLI 未被调用）、不换模型。两单 worktree 前后文件清单一致、通知停在 `pending`（adapter=null）。 |
| 完整回执样例（第七轮） | `evidence/effort-low-receipt-sample.json`：真实 `agy 1.5.25` 跑一单 `--effort low`，留存完整本地回执（18 字段）、`submit` → `worker` 的请求/确认时序、人读 `status`、`status --json` 三阶段、通知 `pending` 记录与未发送的 PR 评论体预览。退出码 0、`succeeded`、`requested_effort=low` / `confirmed_effort=low`；worktree 前后文件清单一致，`adapter=null` 未外发。生成器 `evidence/effort_low_receipt.py` 默认模式已实跑复验 rc=0；本机临时目录统一脱敏为 `<TEMP_DIR>`，不含凭据、提示词、日志。 |
| GitHub 凭据只读核实 | `evidence/github-auth-probe.json`：本机 `~/.ssh/.github_pat`，`GET /user` **200**，发送账号 **`CoderJackie`**，classic PAT（21 个 scope，宽权限建议收窄）。未创建/修改任何 GitHub 对象，未输出 Token；仓库内真实 PAT 泄漏计数为 0。 |
| **模型与额度只读核实** | `evidence/models-live.json`：`models --json` 只跑 `--help` / `agy models` / `agy usage`。`codebuddy 2.170.0` **17 个模型、支持 `--fallback-model`**；`agy 1.5.25` **20 个模型、不支持 fallback**，且 **Gemini Models 周额度仅剩 4~5%**（低额度告警）、Claude/GPT 周额度 50%。第五轮同时核实思考档位：**codebuddy 6 档（含 `minimal`）/ agy 5 档（无 `minimal`）**。未调用任何模型、未写入任何 GitHub 对象。 |
| 私有仓库 | 已按明确授权创建 `CoderJackie/dot-dispatch-cli`（private）存放工具并推送 `main`；本机 clone 在 `E:\Project\dot-dispatch-cli-standalone`。**该仓库不是通知目标**，仍未创建任何 PR。 |
| 现存开放 PR（只读） | 只有 2 个 2015/2016 年的公开仓库 PR，**没有可用的私有测试 PR**；派单工具运行时不创建仓库或 PR。 |
| 真实 GitHub 评论 | **未发送**：仍未提供明确指定的私有测试 PR 与授权。 |
| Dot 唤醒 | **未验证**：事件触发器由使用方配置。 |

## Dot 需要监听 / 提供（用于真实验证）

1. 监听位置：**私有仓库 `owner/repo` + 固定 PR 编号**。已创建的工具仓库 `CoderJackie/dot-dispatch-cli` 可作为候选，但**仍需明确指定测试 PR 编号**；配置里 `owner/repo/pr_number` 保持为空，不会默认发到任何仓库。
2. 发送账号：**`CoderJackie`**；`auth.method=token_file`，`sender_login` 可不填。
3. 触发器条件建议：评论作者 = `CoderJackie`、正文首行 `[DOT-JOB-RESULT v1]`、解析第二行 JSON、按 `event_id` 去重后核对 `status` / `commit_sha` / `model` / `requested_effort` / `confirmed_effort` / `effort_status`（「不支持」「未确认」时 `confirmed_effort` 为 `null`）。
4. 试发命令：给出私有测试 PR 与授权后运行
   `dotq --config cfg.json test-comment --pr <N> --owner <O> --repo <R> --confirm-live-send --authorized-by "<授权说明>" --json`。
5. **本轮没有试发事件 ID，也没有评论链接**；dry-run 里的 `event_id` 只是渲染值。
6. `codebuddy` 需自行正常登录（当前 401）；工具不自动登录。

## 三阶段口径

`local_receipt_saved_at`（本地回执已保存）→ `github_comment_accepted_at`（GitHub 已收到评论）→ `dot_acked_at`（Dot 已收到，需显式 `ack --source <真实外部来源> --proof <凭据>`）。本地模拟、`null` 适配器、GitHub 201、PAT 只读核实、模型清单核实都**不会**自动写第三项。
