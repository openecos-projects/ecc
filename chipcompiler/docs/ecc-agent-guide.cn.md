# 面向 Agent 的 ECC CLI 指南

本指南写给替人驱动 `ecc` 的编程 Agent（Codex、Claude Code 等）：运行流程、找出失败原因、修正后再运行。内容包括读哪种输出、每类失败该怎么处理，以及不通读整份工具日志也能往下查的办法。各命令本身的说明见 `ecc doc ug`，下文的节号指该指南。

## 1. 读记录，不读文本

- `run`、`status`、`log`、`check`、`doctor` 的 `--json` 输出是记录数组，`--plain` 把记录按 `key=value` 每行一条输出。`ecc diagnose run --json` 返回单个诊断对象。
- stdout 只有记录，诊断信息在 stderr。不要解析 stderr。
- 退出码也是结果的一部分（§1）：`0` 成功；`1` 业务失败，带错误记录（`kind=error`、`error=<code>`）；`2` 用法错误（改命令行，不要重试）；`6`/`7` 质量门禁失败或无法判断；`20` workspace 正忙；`21` revision 冲突；`22` 运行进程已失效。
- `kind=warning` 的记录是不改变退出码的警告，也要读（第 5 节）。

## 2. 运行流程

```bash
ecc run --json                                    # 新项目：创建 `default` 并按 preset 运行
ecc run --workspace NAME --json                   # 续跑已有 workspace
ecc run --workspace NEW_NAME --from STEP --to STEP --json              # 为一个范围新建 workspace
ecc run --workspace NAME --only STEP --force --json
```

`ecc run` 在运行结束后返回。运行记录有 `status`（`success` 或 `failed`）、`executed_steps`、`run_id` 和 `events`（运行事件流，相对 workspace 的路径，§5.4）。要在另一个进程里跟踪长时间的运行，就自己传 `--run-id <uuid>`，事先知道事件流文件，再用 `ecc log --workspace NAME --events --json` 读取（第 4 节）。

## 3. 运行失败时

失败的运行记录会指出失败的步骤和原因：

| 字段 | 含义 |
|---|---|
| `failed_step` | 第一个没有完成的步骤 |
| `failure_kind` | 失败类型（见下表） |
| `reason` | 一句话：步骤日志结尾处的错误，或 ECC 观察到的情况；`Possible reason:` 表示该错误不一定是原因 |
| `reason_log` | 这一行的位置，`<日志>:<行号>` |
| `failure_code`、`hint` | ECC 识别出原因时：固定错误码和处理办法 |
| `failure` | （`--json`）完整记录，含最多三条证据行 |
| `log_cmd`、`resume_cmd` | 查看该步骤日志、重新运行流程的命令 |

按 `failure_kind` 处理；有 `failure_code` 时先按它的 `hint` 做。`hint` 以 `Likely cause, not certain:` 开头，或 `reason` 里有 `Possible reason:` 时只是线索：先核实，再改设计。

| `failure_kind` | 含义 | 怎么做 |
|---|---|---|
| `input_error` | 设计输入或设置写错（顶层模块名拼错、引用的模块没有任何 RTL 文件定义、RTL 错误、时序文件里的端口名不存在） | 在项目里改正（`ecc project set …`、RTL 或时序文件），然后 `ecc workspace refresh NAME`，再 `ecc run --workspace NAME`。不刷新就续跑只会重复失败：workspace 一直使用创建时的输入。 |
| `missing_tool` | 步骤所需工具没有安装 | 运行 `ecc doctor --json`，把缺什么告诉用户。不要重试。 |
| `gate_blocked` | 前面某一步的检查单拦住了这一步 | 运行 `ecc report checklist --workspace NAME`，按前一步被阻塞的检查项修正。 |
| `cancelled`、`interrupted` | 停下来的是运行，不是设计有问题 | `resume_cmd` 会原样重跑该步骤。 |
| `tool_error`、`tool_crash`、`outputs_missing` | 工具失败，原因未被识别 | 读证据（第 4 节）。`resource.out_of_memory` 表示内存不足：腾出内存，或调小 `[flow] max_parallel_steps`。`step.killed` 表示步骤进程被杀，但没有信息说明是谁杀的；内存不足只是可能的原因，改并行度之前先告诉用户。否则把原因、证据以及你打算改的参数告诉用户。 |
| `engine_error` | ECC 自身无法运行或记录该步骤 | 连同原因一起报告；这不是设计问题。 |

能省下运行次数的规则：

- 不要原样续跑一个失败。只有 `cancelled` 和 `interrupted` 能原样重跑；`ecc diagnose run --json` 按顺序列出 `next_actions`，也只在这两种情况下给出 `--resume`。
- 在已有 workspace 上改参数，用 `ecc param set [STEP:]KEY VALUE --workspace NAME`：它把读取该参数的步骤及其后续步骤标记为需要重跑，`ecc run --workspace NAME` 会从那里继续。`ecc run --set …` 只在本次运行新建 workspace 时生效。
- 改设计输入（顶层、RTL、时序文件、PDK）需要 `ecc workspace refresh NAME`，或者新建一个 workspace。

识别出的错误码列在 §5.4。

## 4. 不通读整份日志也能往下查

步骤日志动辄几千行。只取需要的部分：

```bash
ecc status --workspace NAME --json                      # 每个步骤的状态、失败记录、提醒
ecc log STEP --workspace NAME --errors --json --limit 20                 # 失败步骤先给记录的原因，再给步骤日志里带行号的错误、崩溃和警告行
ecc log --workspace NAME --events --json --level warning                 # 最近一次运行里出错或需要注意的事件
ecc log STEP --workspace NAME --events --json --type step.finished,step.notice
ecc log --workspace NAME --events --json --run-id ID --limit 5           # 某次运行的最后几条事件
ecc diagnose run --workspace NAME --json                # 流程、检查单、QoR 状态，附 next_actions
```

只有这些都解释不了失败时，才读整份日志（`ecc log STEP`），而且从 `reason_log` 和 `--errors` 指出的行附近读起。

## 5. 步骤成功了也可能需要注意

- 运行记录之后的 `kind=warning` 记录是提醒：步骤的工具自行做出的决定，例如 `place.target_density_ignored`（`place.target_density` 低于设计利用率，DreamPlace 改按利用率布局）。记录里有 `steps`（提醒内容相同的步骤合成一条）、`warning` 里的代码，`reason` 说明发生了什么、该改什么。设置保持默认值时不会有这条记录：没有什么要改。`ecc status` 在每个步骤上用 `notices` 列出提醒代码。
- `ecc log --workspace NAME --events --json --type step.metrics` 给出每个完成步骤的指标，`--type step.parameters` 给出不是默认值的参数。
- 宣布流程完成之前先看签核状态：必需门禁失败时 `ecc signoff check` 退出码为 6，无法判断时为 7；必需门禁失败时 `ecc diagnose run` 退出码为 6。

## 6. 会修改或删除内容的命令

执行会丢弃成果的命令前，先问用户：

- `ecc run --overwrite` 删除并重建 workspace；
- `ecc workspace delete NAME` 移除工作区登记，加 `--delete-directory` 会删除其目录。`ecc workspace reset-flow NAME` 清理运行产物并重置流程状态，以便从头运行；
- `ecc workspace refresh` 替换 workspace 的输入、配置、状态和产物；加 `--force` 时还会丢弃被改过的步骤配置。

`ecc project set`、`ecc param set` 和 `ecc run` 修改项目或 workspace，但不丢弃结果；要说明你改了什么。workspace 正在运行时，针对它的其他修改命令会等待运行结束；加 `--no-wait` 时则直接返回 `workspace_busy`（退出码 20）。不要为了绕过它而停止运行。
