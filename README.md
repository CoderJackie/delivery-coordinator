# dotq — Windows 本地 CLI 派单与完成通知工具

一个只用 **Python 3 标准库 + SQLite** 的轻量命令行工具。Dot 派单，工具在独立 Git worktree 中调用**已安装**的官方 `codebuddy` / `agy` CLI，任务结束后先原子保存本地回执，再通过 **GitHub 私有 PR 评论**把机器可读结果送出去，Dot 由 GitHub 评论事件唤醒并核对结果。

本轮范围只到**发送端**：Dot 的事件触发器、真实回调 URL 均不在本工具内，工具不假设、不查找、不伪造。

## 边界（明确不做）

- 不做界面、不做常驻服务、不做第二套 AI 编排器；`worker` 是一次性命令，领完当前排队任务就退出。
- 不自动登录、不安装/恢复 CLI、不注入 `-y` / `--dangerously-skip-permissions` / `--permission-mode bypassPermissions`（配置里出现会直接报错）。
- 不自动合并 main、不部署 TEST、不改测试数据、不 `git push` 项目代码；工具只跑只读 git 命令，唯一写操作是显式 `--create-worktree` 时的 `git worktree add`。
- 不替 Dot 判断「已收到」：本地回执保存成功、GitHub 返回 201 都不能冒充 Dot 已收到。
- 不在任务、日志、评论、配置文件、Git 里写 Token / 密码 / 环境变量 / 完整日志 / 任务正文 / 本机路径。

## 安装

要求：Windows + Python 3.10+（本机实测 3.13.14）+ Git 2.x。无第三方依赖。

```bat
REM 1) 取到本目录（独立 worktree / 独立分支）
cd /d E:\Project\dot-dispatch-cli

REM 2) 直接用脚本跑（零安装）
py -3 dotq.py doctor --json

REM 3) 可选：把 dotq.cmd 所在目录加入用户 PATH，之后可直接用 dotq
setx PATH "%PATH%;E:\Project\dot-dispatch-cli"
dotq doctor

REM 4) 也可用模块方式
py -3 -m dotq status --json
```

状态目录默认 `~/.dotq`，可用 `--state-dir` 或环境变量 `DOTQ_STATE_DIR` 覆盖；配置文件用 `--config` 或 `DOTQ_CONFIG` 指定。**代码里没有硬编码任何仓库、目录、分支或账号。**

开发分支：`feat/dot-dispatch-cli`（`delivery-coordinator` 仓库），独立目录为 `E:\Project\dot-dispatch-cli` 这个 worktree；未修改餐饮项目代码，未合并、未部署。

## 命令速查

```bat
REM 派单（只入队，不执行）
dotq --config cfg.json submit ^
  --task-id JOB-001 --executor codebuddy ^
  --repo <仓库路径> --branch <目标分支> --base-sha <起点SHA> --worktree <worktree路径> ^
  --spec-file task.md --delivery "{\"require_commit\":true,\"min_commits\":1}" ^
  --model <MODEL_ID> --fallback-model <FALLBACK_ID,可选> --effort high ^
  --timeout 1800 --json

REM 执行当前排队任务（一次性；同 worktree 串行，不同 worktree 可并行）
dotq --config cfg.json worker --max-parallel 2 --json

REM Dot 定时读取（机器可读；含待发送队列与三阶段时间戳）
dotq --config cfg.json status --json
dotq --config cfg.json status --task-id JOB-001 --json

REM 列表 / 取消 / 补发通知（补发绝不重跑 CLI）
dotq --config cfg.json list --json
dotq --config cfg.json cancel --task-id JOB-001 --reason "范围调整" --json
dotq --config cfg.json retry-notify --json
dotq --config cfg.json retry-notify --event-id <EVENT_ID> --json

REM 显式登记「Dot 已收到」（必须是真实外部来源 + 凭据）
dotq --config cfg.json ack --event-id <EVENT_ID> --source dot-reply --proof <Dot回执消息ID> --json

REM 只读列出可用模型、思考等级档位与剩余额度（不调用任何模型、不发评论）
dotq --config cfg.json models --json
dotq --config cfg.json doctor --list-models --json

REM 模型限量中断后，经授权创建一条换模型的关联新单（只入队，不自动执行）
REM 不填 --effort 则继承原单请求的等级；填了则覆盖并重新判定原生支持
dotq --config cfg.json switch-model --task-id JOB-001 --model <NEW_MODEL_ID> ^
  --effort low --authorized-by "Dot/<授权说明>" --json

REM 核本机 CLI 版本、非交互参数与 GitHub 凭据（后者只读 GET /user）
dotq --config cfg.json doctor --json
dotq --config cfg.json doctor --probe-github --json
```

`--task-id` 不填会自动生成；`--spec -` 从 stdin 读，`--spec-file` 从文件读。
`--delivery` 支持 `require_commit`、`min_commits`、`commit_message_contains`；`--require-commit` 是 `require_commit=true` 的快捷开关。

### 实测到的 CLI 参数差异（重要）

`agy 1.5.25` 把 `--print` 改成了「会吞掉紧跟的下一个参数当提示词」。原先的
`agy --print --output-format json <prompt>` 会报
`Error: --print took "--output-format" as its prompt`（退出码 2）。实测可用的写法：

```bat
agy --output-format json --print="请只回复 OK"     :: 推荐，工具默认
agy --output-format json --print "请只回复 OK"     :: 也可
```

因此执行器新增 `prompt_via` 配置：`argv`（位置参数，codebuddy 用）、`attached`（`--print=<prompt>`，agy 1.5.25 用）、`stdin`。旧版 agy 若不支持附加式，把 `prompt_via` 改回 `argv` 并用 `doctor` + 一次试单确认。`build_argv` 在附加式下会保证 `--output-format` 排在 `--print=` 之前，日志里也会把提示词替换成 `<prompt-omitted>`。

## 配置

复制 `config.example.json` 为 `cfg.json` 后填写。关键段：

```jsonc
{
  "executors": {
    "codebuddy": {
      "command": "codebuddy",
      "print_flag": "-p",
      "output_format_flag": "--output-format",
      "output_format": "json",
      "extra_args": ["--max-turns", "1", "--no-session-persistence"],
      "prompt_via": "argv",
      "model": null,                    // 执行器默认模型；按单 --model 会覆盖
      "fallback_model": null,
      "supports_fallback_model": true,  // codebuddy 有原生 --fallback-model
      "effort_flag": "--effort",        // 原生参数名；没有执行器级默认档位
      "supported_efforts": ["minimal", "low", "medium", "high", "xhigh", "max"]
    },
    "agy": {
      "command": "agy",
      "print_flag": "--print",
      "output_format_flag": "--output-format",
      "output_format": "json",
      "extra_args": [],
      "prompt_via": "attached",        // 1.5.25 必须用 --print=<prompt>
      "model": null,
      "supports_fallback_model": false,// agy 无 --fallback-model
      "models_command": ["models"],    // agy models：可用模型
      "quota_command": ["usage"],      // agy usage：按模型族剩余额度
      "effort_flag": "--effort",
      "supported_efforts": ["low", "medium", "high", "xhigh", "max"] // 无 minimal
    }
  },
  "models": {
    "auto_switch_on_model_quota": false, // 默认：CLI 失败绝不自动重跑
    "fallback_models": [],               // 显式开启自动切换时的备用模型链
    "max_auto_switches": 1,
    "quota_low_threshold_pct": 20,
    "known_models": []                  // 可选：补上 CLI 列表里没给出的 ID
  },
  "notify": {
    "adapter": "github-pr-comment",
    "auto_send": true,
    "github_pr": {
      "api_base_url": "https://api.github.com",
      "owner": "<owner>",          // 由 Dot 明确提供
      "repo": "<private-repo>",    // 由 Dot 明确提供
      "pr_number": 123,            // 固定私有 PR 编号
      "comment_prefix": "[DOT-JOB-RESULT v1]",
      "auth": {
        "method": "token_file",              // 推荐：token_file | gh_cli | git_credential | env | command
        "token_file": "~/.ssh/.github_pat",  // 只填凭据文件路径，绝不是 Token 明文
        "env_var": "DOTQ_GITHUB_TOKEN",
        "git_remote": "https://github.com",
        "sender_login": null                // 无法调用 /user 时显式填发送账号
      },
      "precheck": true,
      "timeout": 15
    }
  }
}
```

### 通知适配器

| adapter | 行为 | 是否算「GitHub 已收到评论」 |
|---|---|---|
| `null` | 未配置已确认入口，**只留本地待发送队列**，`status --json` 供 Dot 轮询 | 否 |
| `file` | 本地模拟端点，按 event_id 原子落盘 | 否（本地模拟，绝不写成 Dot 已收到） |
| `http` | POST 到明确配置的 URL（需 `notify.http.url`，不猜测） | 否 |
| `exec` | 回执 JSON 走 stdin 交给外部命令 | 否 |
| `github-pr-comment` | 给固定私有 PR 发一条 `[DOT-JOB-RESULT v1]` 评论 | 是（仅指 GitHub 返回 201 / 查重命中） |

### GitHub 认证

`auth.method` 五选一，都是为了**复用已有授权或最小权限凭据**，Token 只存在于内存里的 HTTP 头：

- `token_file`（本轮新增，推荐本机用法）：`auth.token_file` 只填**凭据文件的路径**（支持 `~` 与环境变量），工具读取第一行非空非注释内容。配置文件里没有 Token 本身，Token 不进任务、日志、评论、Git。
- `gh_cli`：调用 `gh auth token -h <host>`，复用已登录的 GitHub CLI。
- `git_credential`：调用 `git credential fill`，复用系统凭据管理器；已设 `GIT_TERMINAL_PROMPT=0`、`GCM_INTERACTIVE=Never`，不弹登录窗、不自动登录。
- `env`：从 `auth.env_var` 指定的环境变量读取（默认 `DOTQ_GITHUB_TOKEN`）。
- `command`：运行配置里的命令，用其 stdout 作为凭据，便于接自有密钥管理。

配置文件里出现 `token` / `secret` / `password` / `api_key` 等键会被**直接拒绝**；`method=token_file` 却没给 `token_file` 路径也会直接拒绝。`owner` / `repo` / `pr_number` 任一为空时，适配器返回 `deferred_pending`，回执只留在本地队列，**不默认发到餐饮仓库、不发布 PR**。

只读核实凭据与发送账号（**只发一次 `GET /user`，不创建或修改任何 GitHub 对象、不输出 Token**）：

```bat
dotq --config cfg.json doctor --probe-github --json
```

返回 `notify.github_pr.auth_probe`：`token_present` / `http_status` / `login`（发送账号）/ `pat_kind` / `scopes` / `token_length`。这只是「能否发」的核实，**不是**「Dot 已收到」的证据。

> 安全提醒：本机 `~/.ssh/.github_pat` 是**宽权限 classic PAT**（含 `repo`、`workflow`、`delete_repo`、`admin:org` 等）。能用，但远超发一条评论所需。建议换成只对该私有仓库有 `Issues: write` / `Pull requests: write` 的 fine-grained token，并把文件权限限制到当前用户；工具不会替你改凭据或权限。

## 模型指定与限量处理

### 按单指定模型

```bat
dotq --config cfg.json submit ... --model hy4-preview --json
dotq --config cfg.json submit ... --model claude-opus-5-5-high --json
```

`--model` 覆盖 `executors.<name>.model`；`--fallback-model` 覆盖 `executors.<name>.fallback_model`。
模型 ID 会写进任务台账、本地回执和 PR 评论的 `model` 字段，Dot 能看到这单实际用哪个模型跑的。
`submit` 用 CLI 自己列出的清单校验 ID（`codebuddy --help` 的 `--model` 行 / `agy models`）；
**拿不到清单时放行，不臆造 ID**。可在 `models.known_models` 补充自定义 ID。两个 CLI 的 ID 不通用。

只读查看可用模型与额度：

```bat
dotq --config cfg.json models --json
```

`models` 会解析 `agy usage`，给出按模型族的剩余额度与 `low_quota_groups`（低于
`quota_low_threshold_pct`，默认 20%）。本机只读实测（`evidence/models-live.json`）：
`agy 1.5.25` 有 20 个模型，**Gemini Models 周额度只剩 4~5%**（被标为低额度），
Claude/GPT 周额度 50%；`codebuddy 2.170.0` 有 17 个模型，没有额度查询子命令。

### 按单指定思考等级（可不填）

```bat
dotq --config cfg.json submit ... --model <MODEL_ID> --effort high --json
REM 不写 --effort 就不传任何思考等级参数，也不改写任务正文
```

`--effort` **只按任务指定、可以不填**，没有执行器级默认档位（配置里写 `executors.<name>.effort` 会直接报错，避免悄悄给没填的单注入参数）。两个 CLI 都原生支持 `--effort`，但**档位不完全通用**（`--help` 实测）：

| 执行器 | 参数 | 档位 |
|---|---|---|
| `codebuddy 2.170.0` | `--effort <level>` | `minimal, low, medium, high, xhigh, max`（6 档） |
| `agy 1.5.25` | `--effort` | `low, medium, high, xhigh, max`（5 档，**无 `minimal`**） |

**判定顺序**：档位清单优先取 CLI `--help` 的实解析结果（`available_efforts`），拿不到才用配置 `supported_efforts` 声明；同时要求 CLI `--help` 里确实有 `effort_flag`。

| 判定 | 工具行为 |
|---|---|
| `支持（CLI 原生参数）` | 用对应 CLI 的原生参数把档位传进命令；执行后再确认 |
| `不支持` | 在 `submit --json` / `status --json` / 回执 / PR 评论里明确显示「不支持」；**不调用 CLI**、不换模型、不把档位写进提示词、`confirmed_effort` 恒为 `null` |
| `未确认` | CLI 与配置都没给出档位清单时明确显示「未确认」，同样不声称生效、不调用 CLI |
| `未请求` | 没填 `--effort` 时命令里不出现任何相关参数，回执里两档都是 `null` |

回执里**分别记录**「请求的等级」与「实际确认的等级」：

- `requested_effort`：按单 `--effort` 的原样值（未填为 `null`）。派单时就确定，不等于已生效。
- `confirmed_effort`：只有 CLI 真的跑完、没有拒绝原生参数、且没有被认证/额度/权限/超时阻塞时才写入。CLI 若回报实际档位就采信 CLI 回报值；CLI 不回显档位时，依据 `--help` 原生清单 + 参数未被拒绝确认，并在 `effort_note` 里写明这一点。取消、中断、失败、阻塞、不支持一律为 `null`。
- `effort_status` / `effort_label` / `effort_note`：机器码、中文标签（`不支持` / `未确认` / `支持（CLI 原生参数）` / `未请求`）与判定依据。
- `effort`：旧字段兼容别名，等于 `confirmed_effort`；不要再把它当成「请求的档位」。

`models --json` / `doctor --list-models` 会给出 `supports_effort`、`effort_support_label`、`effort_levels`、`effort_levels_source` 供派单前核对。`switch-model` 不填 `--effort` 就继承原单**请求的等级**，填了则覆盖并重新判定；命令本身不执行 CLI。**不要再往 `extra_args` 里手写 `--effort`**：工具会自动剔除旧式写法，避免重复注入。

注意：`--effort` 只调推理强度，**不能当作解决「模型限量」的手段**——额度是按模型族计的。遇到限量中断仍应走下面三层，工具不会因为调低档位就自动重跑。真实链路核实见 `evidence/live-agy-dispatch.json`：真实 `agy 1.5.25` 的 `--effort low` 得到 `requested=low / confirmed=low`；`--effort minimal` 得到 `不支持`、CLI 未被调用。

### 「模型用到一定量就中断」怎么处理

前提不变：**CLI 失败不擅自重跑代码任务**。工具提供三层，按推荐顺序：

| 层 | 做法 | 是否产生第二次执行 |
|---|---|---|
| 1. 派单前避开 | `models --json` 看 `low_quota_groups`，选额度充足的模型族 | 否 |
| 2. CLI 内部切换 | `--fallback-model <备用ID>`：`codebuddy` 在默认模型过载时，**同一次 `--print` 执行内**自动切换 | **否（推荐）** |
| 3. 事后显式换模型 | 收口为 `model_quota_exceeded` → 发带 `suggested_model` 的回执评论 → 由你/Dot 决定 → `switch-model` 创建关联新单 | 是，但需明确授权 |

- **识别**：CLI 输出里出现「模型限量 / 请切换模型 / model quota exceeded」等，归为独立阻塞态
  `model_quota_exceeded`（区别于账号级 `quota_exceeded`）。关键词可在
  `models.model_quota_patterns` 配置，**不硬编码某个 CLI 的确切报错**；认证/权限问题优先，不会误判。
- **建议模型**：只有报错里提到的 ID 命中已知清单时才写 `suggested_model`，否则 `null`，绝不编造。
- **默认不重跑**：任务停在该阻塞态，本地回执与 PR 评论照常发送（含 `model`、`suggested_model`），
  CLI 调用轨迹数不变。
- **`switch-model`**：只接受 `model_quota_exceeded` 的原任务，必须给 `--authorized-by`；创建一条
  **新的排队任务**（`parent_task_id` 指向原任务、新 `event_id`），原任务状态/回执/评论原样保留。
  新单只入队，由 `worker` 正常领取；这个命令本身**不执行任何 CLI**。

```bat
dotq --config cfg.json switch-model --task-id JOB-001 --model claude-sonnet-5-5-high ^
  --authorized-by "Dot/2026-12-05 授权换模型" --json
dotq --config cfg.json worker --max-parallel 2 --json
```

- **可选的自动换模型**：`models.auto_switch_on_model_quota` 默认 `false`。设为 `true` 并配置
  `fallback_models` 后，限量收口时**自动创建一条新的排队任务**（同样不立即执行）；优先级是
  「配置备用链 > CLI 建议模型」，`max_auto_switches` 限制链式次数。这是显式配置授权，
  不是「擅自重跑」：每次写 `model_switched` 事件，原任务依然保留。
- `agy` 没有 `--fallback-model`，工具检测到 `supports_fallback_model=false` 就不会注入该参数；
  对 agy 请用第 1 层（选额度充足的模型族）或第 3 层（`switch-model`）。

## 完整链路与三阶段

```
CLI 停止执行
  -> 判定状态（成功/失败/超时/取消/未登录/额度不足/权限不足/中断）
  -> 原子写本地回执（SQLite 单事务 + receipts/<job_id>.json 临时文件 fsync+replace）
  -> 发一条 PR 评论（POST /repos/O/R/issues/N/comments）
  -> 记录 GitHub 评论 ID / 链接 / 发送账号
  -> Dot 由 GitHub 评论事件唤醒并核对（本工具不参与、不代确认）
```

三个时间戳在 `status --task-id X --json` 里严格分开：

| 字段 | 含义 |
|---|---|
| `local_receipt_saved_at` | 本地回执已保存（原子落盘完成） |
| `github_comment_accepted_at` / `notify_sent_at` | GitHub 已收到评论（201 或查重命中既有评论） |
| `dot_acked_at` | **Dot 已收到**，只能由 `ack --source <真实外部来源> --proof <凭据>` 写入 |

`ack` 会拒绝 `local` / `test` / `mock` / `simulate` / `fake` / `file` 等来源，本地模拟成功无法冒充第三项。

## 回执 JSON 示例

`receipts/<job_id>.json`（也是通知负载，白名单字段）：

```json
{
  "schema_version": 1,
  "event_id": "9f1c0d5e-2a4b-5c6d-8e7f-0a1b2c3d4e5f",
  "task_id": "JOB-001",
  "executor": "codebuddy",
  "branch": "feat/member-read",
  "commit_sha": "3f9a1c2d5e6b7a8c9d0e1f2a3b4c5d6e7f8a9b0c",
  "new_commits": 1,
  "result": "succeeded",
  "ended_at": "2026-12-05T22:40:11+08:00",
  "reason": "delivery_verified",
  "model": "hy4-preview",
  "suggested_model": null,
  "requested_effort": "high",
  "confirmed_effort": "high",
  "effort_status": "native_supported",
  "effort_label": "支持（CLI 原生参数）",
  "effort_note": "CLI 未回显档位；依据 CLI --help 原生清单 + 参数未被拒绝确认；未改提示词、未换模型",
  "effort": "high"
}
```

没有新增提交时 `commit_sha` 为 `null`、`new_commits` 为 0；**退出码为 0 但 `require_commit` 未满足时结果为 `failed` / `no_delivery_commit:*`，不会写成已交付**。回执不含任务正文、日志、Token、环境变量或本机路径（原因字段会做路径/凭据脱敏）。`status --json` / `list --json` 的任务对象也带同一组思考等级字段，便于按难度回看历史派单。

## PR 评论格式（机器可读）

固定前缀一行，紧跟一行压缩 JSON：

```
[DOT-JOB-RESULT v1]
{"branch":"feat/member-read","commit_sha":null,"confirmed_effort":null,"effort":null,"effort_label":"不支持","effort_note":"档位 minimal 不在原生档位清单（low, medium, high, xhigh, max）里；不换模型、不改提示词","effort_status":"unsupported","ended_at":"2026-12-05T22:40:11+08:00","event_id":"9f1c...","executor":"agy","job_id":"JOB-002","model":null,"reason":"effort_unsupported_cli_not_executed","requested_effort":"minimal","schema_version":1,"status":"failed","suggested_model":null}
```

字段：`event_id`、`job_id`、`executor`、`status`、`branch`、`commit_sha`（无则 `null`）、`ended_at`、`reason`、`model`、`suggested_model`、`schema_version`，以及思考等级五元组 `requested_effort` / `confirmed_effort` / `effort_status` / `effort_label` / `effort_note` 与兼容别名 `effort`。上例就是「不支持」的样子：`requested_effort=minimal`、`confirmed_effort=null`、标签「不支持」，且 CLI 根本没被调用。`model` 是本单实际使用的模型（未指定为 `null`），`suggested_model` 只在模型限量阻塞且能确认候选 ID 时非空。
`status` 覆盖成功、失败、超时、取消、中断、未登录、额度不足、权限不足、执行器缺失——**所有终态都发**。
不发原始日志、提示词、凭证、机器路径。试发评论额外带 `"test": true`。

Dot 侧建议的触发条件：评论作者 = 发送账号、正文首行等于 `[DOT-JOB-RESULT v1]`、解析第二行 JSON、按 `event_id` 去重后核对 `status` / `commit_sha`。

## 补发与去重

- `event_id` 由 `uuid5("dotq/v1/execution_finished/<task_id>")` 确定性生成，同一任务恒定；`notifications.event_id` 是主键，重复收口不会产生第二条通知。
- 每次 POST 之前（`precheck: true`），先 `GET` 同一 PR 的评论列表，筛**同一发送账号**且正文前缀匹配、`event_id` 相同的评论；命中就直接复用其评论 ID / 链接并标记发送成功，不再 POST。
- 网络中断、5xx、或「GitHub 已写入但响应丢失」都记为 `failed`，不臆造评论 ID；`retry-notify` 补发时先查重再决定是否 POST。
- 查重本身失败（如 GET 不通）时**不 POST**，避免制造重复评论；等下次补发。
- `retry-notify` 只碰通知队列，**绝不重新执行代码任务**（测试里用 CLI 调用轨迹数验证）。

## 试发命令（可指定测试 PR）

```bat
REM 默认 dry-run：只渲染评论正文，零网络请求，零副作用
dotq --config cfg.json test-comment --pr 123 --owner <owner> --repo <private-repo> --json

REM 真发一条模拟回执：必须同时给全以下四项，缺一即拒绝
dotq --config cfg.json test-comment ^
  --pr 123 --owner <owner> --repo <private-repo> ^
  --confirm-live-send --authorized-by "Dot/<授权说明>" --json
```

真发会走与真实任务相同的链路（先本地原子回执，再发一条评论），返回 `event_id`、`github_comment_id`、`github_comment_url`、`github_sender`，`dot_acked_at` 恒为 `null`。
工具**不会创建仓库或 PR**；没有明确指定的私有测试 PR 和授权时，一律停在离线验证。

## 状态机

| 类别 | 状态 |
|---|---|
| 非终态 | `queued`、`running` |
| 终态 | `succeeded`、`failed`、`timeout`、`cancelled`、`interrupted` |
| 阻塞态 | `not_logged_in`、`quota_exceeded`、`model_quota_exceeded`、`permission_denied`、`executor_missing` |

- 同一个 worktree 用 `worktree_locks` 主键 + `BEGIN IMMEDIATE` 互斥；不同 worktree 可并行（`--max-parallel`）。
- worker 有租约 + 心跳；启动先做中断恢复：租约过期的 `running` 收口为 `interrupted`，**不自动重跑**代码任务。
- `cancel` 对排队/执行中的任务生效，执行中的会终止 CLI 进程树（Windows `taskkill /T /F`）。
- CLI 失败不自动重跑；认证/额度/权限从输出分类（含「退出码 0 但报 401」这种情形）。

## 验收证据

全部在 `evidence/` 与 `tests/`，可复跑：

```bat
py -3 tests\run_tests.py
py -3 evidence\github_auth_probe.py    :: 真实 PAT 只读核实 GET /user
REM 若当前终端尚未刷新用户 PATH，用 DOTQ_EXTRA_PATH 显式补上新装的 agy 目录
set DOTQ_EXTRA_PATH=D:\AI\agy-cli
py -3 evidence\real_cli_trial.py
py -3 evidence\live_agy_dispatch.py
py -3 evidence\effort_low_receipt.py    :: 生成 --effort low 的完整回执样例
REM 只想留存某次已有结果、不重跑 CLI：加 --from-raw <原始输出.json>
```

- `evidence/test-results.txt`：**61 个离线用例全部通过**（0 失败 / 0 错误）。覆盖：
  - CodeBuddy 与 agy 各三种情形（成功 / 非零退出失败 / 额度阻塞），另含未登录、权限不足；
  - 同 worktree 互斥（轨迹无时间重叠）、不同 worktree 并行（轨迹重叠）；
  - `agy 1.5.25` 的 `--print=<prompt>` 附加式命令形状与「任务正文不写进日志」；
  - 超时、`--require-commit` 交付核验、取消、进程中断恢复、非零退出不重跑；
  - 评论体机器可读性、评论 ID/链接/发送账号、三阶段严格区分、模拟成功不能冒充 Dot 已收到；
  - 四种终态都发评论、重复评论去重（含「别的账号发的同 event_id 不算本账号已发」）、网络断线补发、
    「响应丢失后查重找回评论 ID」、补发不重跑 CLI、未配置目标只留待发送回执；
  - `test-comment` dry-run 零请求、缺 PR/授权即拒绝、离线真发一条模拟回执并可去重；
  - 配置文件里写 Token 会被拒绝；
  - `token_file` 认证：凭据文件带注释行仍能读、Token 不落任何状态/配置/评论文件、缺失时只留待发送回执、
    配置拒绝明文 Token 与缺路径、环境变量展开、`doctor --probe-github` 只读且零写操作、
    响应丢失后用 `token_file` 补发找回评论且不重跑 CLI；
    按单 `--model` 进入命令/台账/回执/评论、无效 ID 被拒、`--fallback-model` 只对支持的 CLI 注入、
    `models` 只读列清单与额度、`model_quota_exceeded` 独立成态并给出建议模型、默认不自动重跑、
    `switch-model` 建关联新单且原单保留、自动切换仅在显式开启时入队且受次数限制、
    额度解析与「401 优先于模型限量」；
    思考等级按单可选：不填不注入、原生支持才用原生参数、请求与确认分开记录、
    `agy` 的 `minimal` 明确显示「不支持」且不调用 CLI/不换模型/不改提示词、CLI 回显档位优先、
    CLI 拒绝参数也算「不支持」、取消与阻塞不虚报确认、配置默认档位被废弃并报错、
    CLI `--help` 档位优先于配置声明、缺档位清单显示「未确认」、`extra_args` 去重、
    `switch-model` 继承与覆盖、`models`/`doctor` 只读列原生支持标签。
  测试用的是 `tests/fake_cli.py` 与 `tests/fake_github_server.py`（本地假 GitHub REST，仅复刻接口形状，不代表真实 GitHub）。
- `evidence/github-auth-probe.json`：真实 PAT 的**只读**核实结果（发送账号、HTTP 200、PAT 类型、scope 数量与超权限告警）；不含 Token、不含本机绝对路径，`github_comment_sent: false`。
- `evidence/models-live.json`：真实 CLI 的模型清单、思考等级档位与额度**只读**核实——`codebuddy 2.170.0` 17 个模型、6 档（含 `minimal`）且支持 `--fallback-model`；`agy 1.5.25` 20 个模型、5 档（无 `minimal`）、Gemini 周额度仅 4~5%（低额度告警）、Claude/GPT 50%。未调用任何模型、未发评论。
- `evidence/test-comment-dry-run.json`：可指定测试 PR 的试发命令输出（dry-run，`sent: false`）。
- `evidence/real-cli-trial.json`：两个官方 CLI 的真实试单记录（版本、参数、退出码、脱敏输出、空目录前后清单）。
- `evidence/live-agy-dispatch.json`：**工具链路级**真实 agy 试单（第六轮复跑）——dotq 自己组装 `agy --output-format json --mode plan --effort low --print=<prompt-omitted>` 调用真实 `agy 1.5.25`，结果 `succeeded`、退出码 0，任务与回执 `requested_effort=low` / `confirmed_effort=low` / `effort_status=native_supported`；同一脚本再用 `--effort minimal` 得到「不支持」、`confirmed_effort=null`、**CLI 未被调用**。两单 worktree 文件清单前后一致、提示词已脱敏、通知按 `adapter=null` 停在 `pending`。
- `evidence/effort-low-receipt-sample.json`：真实 `agy --effort low` 单的**完整回执样例**（本机临时目录已脱敏成 `<TEMP_DIR>`）。含 `submit`（`requested_effort=low` / `confirmed_effort=null`）、`worker` 收口后的 18 字段本地回执（`confirmed_effort=low`、`effort_status=native_supported`、`effort_note` 写明确认依据）、人读 `status`、`status --json` 的三阶段与 `pending` 通知记录、以及**仅预览未发送**的 PR 评论体。由 `evidence/effort_low_receipt.py` 生成：默认真实复跑一单，`--from-raw` 可把已有原始输出转成样例而保留原 `event_id` / 时间戳。

### 真实试单结论（如实记录，未补造）

| 项 | 结果 |
|---|---|
| `codebuddy` | 2.170.0，`-p --output-format json --tools "" --max-turns 1 --no-session-persistence`，空临时目录，退出码 **0**，但 stderr `401 Authentication required` → **未登录**（`blocked_state=not_logged_in`）。试单目录前后均为空，未读项目、未改文件。 |
| `agy` | 会话开始探测到 1.5.18，22:50 左右从 PATH 消失；使用方 22:55 重装到 `D:\AI\agy-cli` 并置于用户 PATH 首位后，以 `DOTQ_EXTRA_PATH` 显式补路径重测：**1.5.25 已登录且可用**。`--output-format json --mode plan --print=<prompt>`，退出码 0，返回 `status: SUCCESS` / `response: OK`；试单目录前后均为空。 |
| agy 参数不兼容 | 旧写法 `agy --print --output-format json <prompt>` 在 1.5.25 上退出码 2（`--print` 吞掉 `--output-format`）。已把工具默认改为 `prompt_via=attached` 并加配置开关。 |
| 工具链路级试单（第六轮） | `evidence/live_agy_dispatch.py`：dotq 自己按 `--effort low` 组装命令调用真实 `agy 1.5.25`，实跑 `agy --output-format json --mode plan --effort low --print=<prompt-omitted>`；任务 `succeeded`、退出码 0，任务/回执 `requested_effort=low` / `confirmed_effort=low`。第二单 `--effort minimal` 判为「不支持」，回执 `confirmed_effort=null`、CLI 退出码为 `null`（根本没调用）、不换模型。worktree 前后文件清单一致、通知停在 `pending`（`adapter=null`）。 |
| GitHub 凭据只读核实 | `evidence/github-auth-probe.json`：`token_file` 指向本机 `~/.ssh/.github_pat`，`doctor --probe-github` 的 `GET /user` 返回 **200**、发送账号 **CoderJackie**、classic PAT（宽权限，建议收窄）。只读，未创建/修改任何 GitHub 对象，未输出 Token。 |
| 模型、思考档位与额度只读核实 | `evidence/models-live.json`：`models --json` 只跑 `--help` / `agy models` / `agy usage`，得到 17 / 20 个模型 ID、codebuddy 6 档 / agy 5 档思考等级与按族剩余额度；未调用任何模型、未写入 GitHub 对象。另外 `agy 1.5.25` 用 `--effort low` 在空临时目录 `plan` 模式试单返回 rc=0 / `SUCCESS`。 |
| 真实 GitHub 评论 | **未发送**：仍没有明确指定的私有测试 PR 与授权。 |
| Dot 唤醒 | **未验证**：事件触发器由使用方配置。 |

真实试单只做连通性验证，未让 CLI 读取任何项目目录、未修改任何项目文件。未替使用方安装/恢复软件、未自动登录。

## Dot 需要做什么

要接通真实链路，请提供/配置：

1. **监听位置**：私有仓库 `owner/repo` 与固定 PR 编号；把这两个值填进 `notify.github_pr.owner` / `repo` / `pr_number`。
2. **发送账号**：已只读核实为 `CoderJackie`（本机 `~/.ssh/.github_pat`，`auth.method=token_file`，`GET /user` 200，见 `evidence/github-auth-probe.json`）。`sender_login` 可不填，工具会自动用 `/user` 解析。长期使用建议换成只对该 PR 有评论权限的 fine-grained token。
3. **触发器**：在 GitHub 上按「评论作者 = 发送账号 + 首行 `[DOT-JOB-RESULT v1]`」配置事件触发，解析第二行 JSON，按 `event_id` 去重；核对 `status` 与 `commit_sha`，需要按难度统计时再核对 `requested_effort` / `confirmed_effort` / `effort_status`（「不支持」或「未确认」时 `confirmed_effort` 为 `null`）。**工具不代 Dot 确认收到**。
4. **试发授权**：给出明确的私有测试 PR 编号和一句授权，然后跑一次 `test-comment --confirm-live-send --authorized-by ...`，用返回的事件 ID 与评论链接验证触发器是否真能唤醒 Dot。
5. **登录态**：当前 `codebuddy` 是 401 未登录（工具不会自动登录，请自行用其正常登录方式处理）；`agy 1.5.25` 已验证可用。工具会按执行器分别判定阻塞，不把 401 写成成功。

未接通前，工具保持 `adapter: null` 或空 `owner/repo/pr_number`，只维护本地待发送队列，Dot 用 `status --json` 定时读取即可。

只读核实 `GET /search/issues?q=is:pr is:open author:CoderJackie` 只找到 2 个 2015/2016 年的公开仓库 PR，**没有可用的私有测试 PR**。已按明确授权创建私有仓库 `CoderJackie/dot-dispatch-cli` 存放工具本身，但**这不是通知目标**：派单工具运行时不会自行创建仓库或 PR，也不会默认把回执发到任何仓库。必须明确指定一个私有测试 PR（`owner/repo` + 编号）并给出授权，才会真发一条模拟回执。

## 已知限制

- 「Dot 已收到」只能在有真实外部确认时由 `ack` 写入；本工具没有能力、也不会去推断 Dot 是否被唤醒。
- 阻塞分类基于 CLI 输出的关键词/HTTP 码，属于启发式；不同 CLI 版本措辞变化时可在 `executors.py` 的 `BLOCK_PATTERNS` 调整。
- `github-pr-comment` 的查重会扫描 PR 评论（默认最多 10 页 × 100 条）；评论极多时需调大 `max_scan_pages`。
- 模型 ID 校验只在能拿到 CLI 清单时生效；清单为空或 CLI 未安装时放行，不臆造 ID。`codebuddy` 没有额度查询子命令，无法像 `agy usage` 那样提前预检额度。
- 思考档位优先按 CLI `--help` 实解析，配置 `supported_efforts` 只是兜底；CLI 若升级改了档位，`models --json` 的 `effort_levels` / `available_efforts` 可核对。CLI 不回显实际档位时，`confirmed_effort` 依据「原生清单 + 参数未被拒绝」确认，`effort_note` 会写明，不会假装有回显证据。**降低 `--effort` 不等于绕过额度限量**：额度是按模型族计的，限量仍走上面三层处理；工具也不会因为调低档位就自动重跑任务。
- 工具不创建 worktree（除非显式 `--create-worktree`），由派单方提供隔离工作树；也不会自动合并或推送任务分支。
