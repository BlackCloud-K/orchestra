# Orchestra 技术方案

> **阅读说明。** 本文是开发过程中的设计记录。文中的 T-编号（如 T-168）是内部工作包编号，用来追溯每个决定的来历；提到的 `tasks/`、`notes/`、`probes/`、`docs/plan.md`、`docs/probe-results.md` 是内部过程材料，公开仓库不包含它们，出现处只作出处，不影响理解行为与接口。当前用法以仓库根目录的 README 为准。

| 项 | 内容 |
|---|---|
| 文档编号 | ORC-ARCH |
| 版本 | 1.4（统一原生委托施工基线，并入基础探针决定） |
| 日期 | 2026-12-12 |
| 关联文档 | [design.md](design.md) · [requirements.md](requirements.md) · plan.md |

本轮技术契约见第 1、6、8 节，按[需求 1.9](requirements.md)验收。1.4 并入 2026-12-12 用户对基础探针的决定（探针结果第 8、9 节）：个人服务独立运行、等待上限、防递归、型号报告与接手方权限，涉及第 1.2～1.4、3.10、6.2、6.3、8 节。流程和探针见计划第 0 节。个人入口不依赖项目、席位、工程插件或窗口。旧工程组件继续维护。本文描述待实现目标。

---

## 1. 架构总览

### 1.1 两条入口路径，共享驱动

```text
原生 CLI / App / 托管根会话 → 一个 orchestra MCP ┐
直接 CLI / 个人 Console → 本机客户端 ───────────┴→ 个人服务 → 轻量队列 → 官方驱动
已启用项目的工程工具 ───────────────────────────→ 项目服务 → 工单调度 → 官方驱动
```

个人群聊页另走 ConsoleService 直接驱动成员会话，只有成员主动委派时才进入轻量队列，见第 13 节。

同一代码库、相同驱动实现，各实例使用自己的状态目录与进程。用户无需打开窗口。个人服务显式定位 `%LOCALAPPDATA%\Orchestra\personal`，不能参与唯一项目推断。托管成员发起互调走同一代理，项目界面只展示已有 ToolStep，不订阅个人事件。

### 1.2 B 包只切换启动路径

在 [run_kernel](../src/orchestra/kernel/server.py#L172) 增加 `personal: bool = False`，原项目默认不变。个人入口显式置真，共享 Kernel.open、单写锁、计时、健康检查、目录、驱动及额度读取。

**个人服务独立运行（COOP-22）。** 基础路径是用户运行 `orchestra serve --personal`。MCP 代理和直接 CLI 只按 `kernel.json` 与 `/health` 发现并连接，找不到时返回启动命令，不负责拉起。P0-2 实测：Codex 的 MCP 子进程在禁止脱离的 `KILL_ON_JOB_CLOSE` Job 里，MCP 一退出子孙进程全部结束；agy 优雅关窗时清理整棵进程树；Claude 允许脱离。WMI 创建的进程在三家都存活，但脱离用户会话的进程树，完整功能未验证，暂不作默认。C 在安装时可选当前用户的登录自动启动，另提供立即启动、状态、停止和精准卸载，不需要管理员权限。Job 检测只作诊断。代理断开仅结束等待。

| 情况 | 行为 | 提示 |
|---|---|---|
| 发起窗口关闭 | 个人服务和已受理的接手进程不受影响，结果照常落盘 | 无需操作，之后按编号或 `ask list` 取件 |
| 个人服务退出 | 各驱动的 Job 关闭，运行中的接手进程随之结束。正常停止删除 `kernel.json`，强杀留下的登记由客户端识别为过期，下次启动覆盖 | 停止前列出仍在运行的项。之后代理与 CLI 提示服务未运行和启动命令。重启后这些项记 `interrupted`，不重派 |
| 系统重启 | 全部进程结束。装了登录自启则登录后启动，否则等用户手动启动 | 同上，启动后可列出记为 `interrupted` 的项 |

| 边界 | 个人路径 | 必测 |
|---|---|---|
| server.py | 不创建工程 JobManager，不从 cwd 推导项目 | 双启动只留一个服务，未指定不写当前目录 |
| [effects/runtime.py](../src/orchestra/kernel/effects/runtime.py#L125) | 跳过工程 live_effects。只提取必要计时与额度刷新，不启动 GitOps、EffectRunner 或工单恢复 | 工程构造函数设为调用即失败，启动、配额、停机仍正常 |
| [api.py](../src/orchestra/kernel/api.py#L384) | 关闭缺省创建 JobManager 的分支，不注册工程写入口。仅传入 None 不够 | 实际走 HTTP 建应用、读状态和拒绝工程写入，不依赖菜单隐藏 |

不引入通用装配框架。D1、D2、E 依次把原生互调、长任务与异常处理、个人 Console 加入同一隔离测试（终端讨论已移出首版）。反向验证停掉个人服务仍可运行旧工单和原有无人值守计划。

### 1.3 轻量调用的生命周期

1. 入口按第 6 节校验 FrozenModel。先持久化批次、来源、请求键和编号，再按单个内核的并发与额度逐项启动。每条命令一个事件。复用事件和快照，旧快照缺省空，不让 TaskSpec 的 Mission 变为可选。
2. 复用三家驱动。每项委托使用独立目标会话，内核不分类任务，不套用起名 bare 配置或工程预批准。保留任务原文与用户限制，允许使用目标自己的原生能力。按需指定工作目录，材料和成果原地交接，不传二进制。路径不授予权限，并行写入由发起方分开位置。取消不删除文件。确有必要才在同一驱动内增加短进程适配。M1 由个人服务持有真实接手进程，不使用 Codex queue 或 daemon、Claude `--bg`、agy 远程模式。重启后按 `thread/resume`、`--resume`、`session/load` 恢复会话，结果不明不重派。
3. `queued → running → succeeded / partial / failed / cancelled / interrupted`。拒绝单个动作先记可观测的摘要，能继续就完成独立步骤。有可用结果但必要步骤未完成返回 `partial`。无成果且明确失败用 `failed`。拒绝记录与终态分开判断，非必要动作被拒而任务完成仍为 `succeeded`。拒绝后无输出时按已有成果判定，不把空回复当成功。执行结果未知用 `interrupted`，不自动重派。停止获证实才写 `cancelled`。终态只发布一次，迟到用量不重复结算。
4. 先持久化编号再等待，等待时长见 6.2，代理允许并发取消。断开或取消等待仅停止观察，不取消任务。父会话结束不承诺唤醒。工程的 `orchestra wait`、待办和早报不参与个人取件。时间与状态仍遵循 ADR-04/08。

### 1.4 会话、递归与后台权限

- **归属。** 先取厂商元数据或托管绑定。仅在已证实独占的代理上允许进程期会话号。共享且来源不明时不猜归属，可在原请求返回结果或编号，后续走已认证 CLI 或个人 Console。按会话隔离 MCP 查询、取消、游标与请求键。信任边界见第 8 节。
- **递归。** 能按名屏蔽时在接手会话中按实际注册名或插件别名仅屏蔽 Orchestra 派发：Codex 线程级 `{"enabled": false}`，Claude 每次启动和续接都带 `--disallowedTools`。agy 会话注入的同名服务与用户注册的共存，无法屏蔽，所以沿用用户默认配置目录，Orchestra 工具可见。三家都向接手子进程传 `ORCHESTRA_DELEGATED=1`，代理与 CLI 遇标记拒绝新派发并说明原因，含工程派单。Codex 共享 app-server，标记只写线程级 `shell_environment_policy.set` 和 MCP `env`，不放进程环境，否则会泄给同进程所有线程。接手子进程环境按 NFR-11 的个人规则显式构造，作为参数传给驱动，不跨 await 修改全局环境。不清空其他 MCP、Skills 或全局配置。标记不构成安全隔离。无法阻止正常 MCP 或 Shell 路径递归的组合暂停开放。
- **预授权（COOP-16，A0 后定稿）。** 由 Orchestra 配置 `delegates.permissions` 决定，包括级别 `off`、`basic`、`extended`，额外目录，以及用户授权的 MCP 工具（`server/tool`）。各驱动在每次新建和续接时，从同一个纯函数生成原生参数：
  - **Claude：** 在会话目录写临时 `--settings`，包含 allow、deny 和 `additionalDirectories`。允许的是授权目录与额外目录内的 Edit 和 Write、WebSearch、WebFetch、Skill、子代理、授权的 MCP 工具。`extended` 加开发命令前缀。拒绝的是 `git push`、递归删除、写入厂商配置目录。用户与项目层的 deny 和 ask 天然优先。
  - **Codex：** 线程级 `config.sandbox_workspace_write` 设置 `writable_roots`，`extended` 再加 `network_access`；授权的 MCP 工具设 `mcp_servers.<s>.tools.<t>.approval_mode="approve"`。先读 `config/read`，用户已设置的更严值（只读沙箱、`untrusted`、关网、显式审批模式）不覆盖。不写项目信任记录。授权目录固定在 `thread/start` 时，回合不传 `cwd`。
  - **agy：** `agy acp --app-data-dir <相对 gemini_dir 的 Orchestra 目录>`，该目录下的 `settings.json` 由用户原有设置合并 Orchestra 的 allow 和 deny 生成，用户的 deny 和 ask 保留；外加 `--add-dir` 额外目录、deny `mcp(orchestra/*)`。路径无法相对化时退回原生行为并记录警告。
- 授权目录是 ask 的 `cwd`：默认继承发起方的当前目录。MCP 入口下，模型给出的 `cwd` 必须位于代理进程的目录或配置的额外目录之内。续接沿用原目录。
- **会话续接（COOP-24）。** `ask(continue_from=Q-id)` 复用驱动已有的 `resume`（Claude `--resume`，Codex `thread/resume`，agy `session/load`），会话号取自已记录的 `AskRecord.session`。续接与新建共用同一份 `SessionSpec` 构造，每次重传权限、沙箱、屏蔽与标记。续接前提：原请求本会话可见，已经终态且不是 `interrupted`，有会话号，是该会话链的最新一项，该会话没有残留的活动回合（`DelegateObservation.turn_active`）。同一会话号同时只允许一个排队或运行的请求。续接失败直接报告失败，绝不改为 `open`。
- **权限。** 原生父端由厂商负责。托管根会话沿用 CHT-13/14。后台接手方按已有权限与用户预授权运行，其余额外授权默认拒绝。可复用 [PermissionBroker](../src/orchestra/kernel/tool_permissions.py#L250) 的纯判断与摘要，不伪造聊天线程、等待窗口、创建卡片或永久批准。各家做法见 3.10 的接手方表。拒绝未获授权的动作，继续独立工作，不静默改成跳过权限。实测要求见计划第 0 节。
- **回执。** 记录调用编号、可观察的拒绝动作与原因，摘要脱敏。若厂商拒绝后结束回合，返回已有结果。未观测到原因要说明，不根据退出码或自述推断所有动作成功。发起方决定是否接受或询问用户，不能借其他入口规避明确拒绝。

### 1.5 已有工程内核（保留维护）

下图描述项目组件。第 3～5 节的工单、权限、历史演进和工程专属消息仍适用于原项目。普通协作只复用其中所需的基础模块。

```
┌────────────────────────── 入口层 ──────────────────────────┐
│  控制台（桌面窗口 + 本地网页）   原生会话（Claude Code / agy / Codex）│
│        │ HTTP + WebSocket              │ MCP（stdio）  │ CLI  │ hook │
└────────┼───────────────────────────────┼───────────────┼──────┼──────┘
         │                               ▼               ▼      ▼
         │                    orchestra mcp（会话归属按 P0-6 验证）
         │                               │ HTTP（本机，带令牌）
         ▼                               ▼
┌──────────────────────────── 内核（单进程，asyncio）────────────────────────────┐
│  API 层：命令校验 → 写事件 → 回执                                                │
│  ┌──────────┐  ┌──────────────────────────────────────────────────────────┐   │
│  │ 事件存储  │→ │ 状态投影：任务 · 席位 · 分支 · 工单 · 决策 · 审批 · 作业 · 额度 · 群聊 │   │
│  │ JSONL    │  └──────────────────────────────────────────────────────────┘   │
│  └──────────┘        ▲ 事件                         │ 状态                     │
│       ▲              │                              ▼                          │
│       │   副作用处理器（先记事件，后执行）    调度器 · 路由器 · 额度服务 · 定时器   │
│       │   worktree · 驱动调用 · 验收 · 合并 · 通知                              │
│       └──────────── 结果作为新事件写回 ───────────────────────────────────────┘ │
│  大脑托管（群聊里的 Claude / Gemini / Codex 常驻会话）   作业监管（长时间实验）           │
└────────────────────────────────┬──────────────────────────────────────────────┘
                                 │ 驱动层（统一接口 + 能力表）
              ┌──────────────────┼──────────────────┐
              ▼                  ▼                  ▼
      codex app-server     claude（stream-json）  agy（stream-json）
              │                  │                  │
              └──────── git worktree（每个工单一个）─────┘
```

核心思路：

1. **一个内核，多个入口。** 所有状态和决定都在内核里；控制台、MCP、CLI 只是不同的客户端，调用同一套 API（AUT、MCP-01/02）。
2. **事件溯源。** 每个状态变化先写成事件，再由事件推导出当前状态；重启就是重放（NFR-01）。
3. **先记事件，后做副作用。** 启动进程、建 worktree、发通知等外部动作，都在对应事件落盘之后由副作用处理器执行，结果再写成新事件。崩溃时不会出现"做了但没记"。
4. **调度回路里没有模型。** 调度、路由、群聊接收者选择、红线判定全是确定性代码（G2、NFR-14）。
5. **驱动官方 CLI，不复刻 harness。** 模型的 skill、connector、记忆由各家 harness 原生提供。

---

## 2. 关键架构决策（ADR）

| 编号 | 决策 | 理由 | 放弃的方案 |
|---|---|---|---|
| ADR-01 | 自建薄内核 | 现有开源项目都不完全匹配（见 code-reading-findings.md）；薄内核可控、可测 | 在 Bernstein 上改（65 万行、面向 API key）；用 orch（无许可证） |
| ADR-02 | Python 3.12 + asyncio | 可复用 groupchat（MIT）的 CLI 驱动代码和用户旧项目的桌面外壳代码；子进程和 JSON-RPC 处理成熟 | TypeScript（orch 的语言，但无许可证不能复用） |
| ADR-03 | 事件溯源，存储为每个项目一个 JSONL 文件 + 定期快照 | 单一事实来源；可回放、可审计、可调试；人类可读；与 design.md 4.3 一致 | SQLite（可作为以后的优化，不改变事件模型） |
| ADR-04 | 一条命令只产生一个事件（复合内容放在事件负载里） | 一行写入即原子；无需多事件事务 | 多事件批次 + 提交标记 |
| ADR-05 | 内核是本机 HTTP 服务，MCP 为轻量代理 | 由宿主启动，按元数据或已验证的独占关系区分会话。状态由对应内核单写 | 让 MCP 直接写状态，或假设一个进程永远对应一个对话 |
| ADR-06 | 大脑常驻会话，工单默认新开会话 | 保住大脑的提示缓存；工单上下文干净、可复现（TSK-09） | 每轮起新进程再续接（错过缓存，groupchat 实测） |
| ADR-07 | 前端不用聊天框架。工程页与旧个人页不用构建工具：单个 HTML + 固定版本的渲染库（个人 V2 页见 ADR-15） | 用户旧项目里 Chainlit 的坑；我们的数据模型（多方、多路、后台事件）与聊天框架不合 | Chainlit、Streamlit、React 全家桶 |
| ADR-08 | 时间也作为事件 | 定时器触发写成 `timer.fired` 事件，回放时不读系统时钟，调度可完全复现（TSK-04） | 调度器直接读系统时钟 |
| ADR-09 | 共享上下文用开放标准（AGENTS.md、MCP、Agent Skills、Agent Plugin） | 三家都能读；与行业方向一致（design.md 3.5） | 自定义格式 |
| ADR-10 | worktree 放在 `%LOCALAPPDATA%\Orchestra\wt\` 下的短路径 | 避开 Windows 路径长度问题（阅读 Bernstein 时实际踩到） | 放在项目目录内 |
| ADR-11 | 验收命令由内核执行 | "已验证"不能依赖模型自述（REV-01） | 信任执行者报告 |
| ADR-12 | 受管工程的推送和合并由内核独占 | 推送分级可被强制执行（REV-03） | 让执行者自行推送 |
| ADR-13 | 个人调用与工程工单共享驱动，启动时区分路径 | 普通协作无需项目或 Git，旧工程保持可用 | 通用装配框架、复制驱动、要求先建 Mission |
| ADR-14 | 本机服务认证与会话归属分开 | 同账号 Shell 能运行相同 CLI。会话编号防误读，不能证明人工批准 | 每项请求额外签发和持久化秘密凭据 |
| ADR-15 | 个人 V2 页用 Vue 3 + TypeScript + Vite，发布包预构建。开发与打包需要 Node，最终用户运行不需要 | 多会话并发状态跨区域联动；运行时仍是本地静态文件 | 继续手写 DOM；React、Svelte（无决定性收益） |
| ADR-16 | 个人群聊直接驱动原生会话，正文放私有存储，事件只记元数据 | 要能追加、停止、审批；沿用个人记录的私密边界 | 发言做成后台 ask；复用工程 `chat.*` 事件与 `BrainHost` |

---

## 3. 组件说明

### 3.1 事件存储（EventStore）

- 每个项目一个 `.orchestra/events.jsonl`；内核是唯一写者。
- 写入：单独一个提交协程，逐行追加，`flush` + `fsync` 后才回执。
- 读取：启动时读最近的快照，再重放快照之后的事件；末尾不完整的一行被忽略并记日志（NFR-04）。
- 快照：每 1000 个事件或每 10 分钟写一次 `snapshot.json`（含快照对应的序号）。
- 全局事件（额度、厂商暂停）写在 `%LOCALAPPDATA%\Orchestra\global.jsonl`。

### 3.2 状态投影（Projections）

纯函数 reducer：`state' = reduce(state, event)`。不做任何输入输出，便于测试和回放。投影包括：任务、席位、分支、工单、决策、审批、作业、额度、群聊游标、计分板（M1 实现前七个，代码在 `kernel/reducers/`）。

- **校验与应用是同一份逻辑**：`apply(state, event, seq)` 先校验负载（`schemas/payloads.py` 的类型化模型）和业务规则，再返回新状态；不合法时抛出 `InvalidEventError(code, reason, hint)`，状态不变。命令层用 `check(state, draft)`（以 `state.seq + 1` 试算），重放用 `reduce(state, event)`（另外检查序号连续），两者都调用 `apply`，所以通过校验的草稿重放时一定得到同一状态。命令层把异常转成 `command.rejected`（`code`、`reason`、`hint`）。
- **复合变化放在一个事件里**（ADR-04）：取代级联、放弃任务时取消未完成工单、依赖满足后下游变为就绪、审批结果放行或取消被拦工单，都在同一事件的 reducer 里完成。
- **指挥类操作的权限**（AUT-02）也在 reducer 里按事件的 `actor` 判断：用户和内核总是允许；大脑会话须是该分支的负责者（默认是席位持有者，分支移交后是新负责者）。席位令牌的核对属于命令层（令牌不进日志，日志只存其 SHA-256）。
- **快照**：`snapshot.json` = `{format, state_version, seq, state}`，先写临时文件再改名替换。启动时读快照并重放其后的事件；快照缺失、损坏、格式或状态版本不符、序号超过日志末尾时丢弃快照，从头重放。状态结构变化时手动把 `STATE_VERSION` 加一。

### 3.3 命令处理（API 层）

每个 API 调用是一条命令：

1. 校验格式（pydantic schema）。
2. 校验权限（席位、角色）。
3. 校验业务规则（状态机、决策版本、白名单、红线）。
4. 通过则生成**一个**事件并写入；不通过则写一条 `command.rejected` 事件（含原因）并返回错误。

拒绝信息必须包含原因和下一步建议（NFR-20），例如：`席位由 Claude Code 会话 a1b2 持有；如需转移，请用户在控制台操作或明确同意转移`。

### 3.4 副作用处理器（Effects）

监听已提交的事件，执行外部动作，把结果写成新事件。每个处理器都是幂等的：通过事件编号去重，重放时不重复执行已有结果的副作用。

| 触发事件 | 副作用 | 结果事件 |
|---|---|---|
| `task.dispatched` | 建 worktree、组装 `context.md`、启动驱动会话 | `task.accepted` / `task.dispatch_failed` |
| `task.reported` | 在 worktree 执行验收命令 | `task.checks_completed` |
| `review.requested`（总指挥或用户请求，T-063） | 创建参考评审工单（最便宜的一档） | `task.submitted` |
| `integration.requested` | 在集成 worktree 合并 | `integration.merged` / `integration.conflict` |
| `decision.superseded`、`task.cancelled` | 结束被取消工单的执行进程（状态已在事件里变为 `cancelled`，见 4.6） | 无状态事件；结束结果记入该工单的运行日志 |
| `vendor.paused` | 设定恢复定时器 | `timer.fired` → `vendor.resumed` |
| `approval.requested` 等 | 发 Windows 通知、推送到群聊 | `notify.sent` |

### 3.5 调度器（Scheduler）

由事件触发（不轮询），每次触发执行一轮：

1. 取当前活跃任务中所有"就绪"工单：依赖已验证、来源决策版本有效、未被审批阻塞。
2. 排序：用户插队 → 优先级 → （L2 决策后的窗口期内）预计消耗升序 → 提交序号。
3. 对每个工单：调用路由器得到（厂商、模型、思考强度）或"延后 + 原因"；检查并发上限、额度池可用额度、任务预算、红线（预计 > 周额度 20% 则先发审批请求）。
4. 通过则写 `task.dispatched`（含路由结果和理由）；否则写 `task.deferred`（含原因），原因变化时才写，避免刷屏。

### 3.6 路由器（Router）

输入：工单（类型、角色、规模、指定厂商 / 最低档位 / 最高档位）、模式、额度状态、计分板统计。输出：组合或延后原因。纯函数。

```
1. 硬约束过滤：模型白名单与上限（QTA-07）→ 暂停中的厂商 → 评审者优先选不同于作者的厂商（找不到才用作者的厂商，T-063）
2. 角色默认：按 routing.yaml 的 roles 取首选和备选
3. 起始档位：地基类 = 最高档且不降级；探索类 = 最低档；实验类 = 中档
4. 升级：同一工单链第 n 次失败 → 档位上移 n 级（不超上限）
5. 额度感知：首选池可用额度 < 预计消耗 → 依次尝试备选；都不行 → 延后到最早重置时间
6. 学习性探索（P1）：hash(工单编号) mod 100 < 10 且非地基类 → 在合格组合中换一个
```

### 3.7 额度服务（QuotaService）

- 读取：
  - Claude：内核持有一个专门的常驻 `claude` stream-json 进程，只发 `get_usage` 控制请求，不发对话。
  - Codex：共享的 `codex app-server` 上调用 `account/rateLimits/read`，并订阅 `account/rateLimits/updated` 推送。
  - Google：运行 `agy -p /usage --output-format json`。
- 频率：空闲每 10 分钟；大工单派发前；每个工单结束后（QTA-01）。
- 可用额度：对每个窗口 `可用 = (100 − 已用%) − 余量%`，池的可用额度取两个窗口中较小者（QTA-03）。
- 归因（QTA-02）：工单消耗一律按 CLI 报告的 token 用量记账，分输入、缓存命中、输出三项：Claude 取 `result.usage`，Codex 取 `thread/tokenUsage/updated`，agy 取 `result.usage`。不用额度读数的前后差值：Codex 只给整数百分比，单个小工单常常不到 1%；agy 的剩余比例有滞后和噪声（M0 实测项 1、11）。
- 换算：每个池维护"token → 额度百分比"的换算系数，用一段时间内的额度读数变化除以同期 token 总量估算（缓存命中按厂商的折算权重计），随新样本滑动更新。工单的额度消耗 = token 用量 × 换算系数，标注为估计值。
- 预计消耗：初期用配置表（按规模 S/M/L × 厂商 × 档位）；同类样本达到 5 个后改用计分板中位数。
- 退化：读取失败时按 15 分钟分桶自记账估算，并标注为"估算"（QTA-09）。
- `GET /quota` 按厂商枚举顺序返回调度用的最新窗口。成功读取时在 `quota.snapshot.read_at` 记下时间。估算不会覆盖最近的成功读取时间，本次内核启动后还没有成功读到时返回空。限额暂停和达到 `quota.pause_at_used_pct` 阈值分别报告。

### 3.8 席位与权限（Authority）

- 席位记录：`{mission, holder: {entry, harness, session_key}, token, claimed_at}`。
- `session_key`：取 harness 自己的会话编号，不由模型自报（AUT-01，M0 实测项 9）：

| harness | 来源 | 取值时机 |
|---|---|---|
| Claude | MCP 代理进程的环境变量 `CLAUDE_CODE_SESSION_ID` | 进程启动时，一个代理进程对应一个会话 |
| Codex | 每次 `tools/call` 的 `_meta.x-codex-turn-metadata.session_id`（另有 `thread_id`、`turn_id`） | 每次调用 |
| agy | 每次 `tools/call` 的 `_meta["antigravity.google/conversation_id"]` | 每次调用 |

  Codex 和 agy 的一个 MCP 代理进程可能服务多个会话，所以代理按每次调用的 `session_key` 分别保存席位令牌。拿不到会话编号的调用一律按"未知会话"处理，不能执行指挥类操作。
- 指挥类操作的请求都带席位令牌；令牌由 MCP 代理保存并自动附带，模型不需要处理令牌。
- 会话恢复后若 `session_key` 变了：走"重新领取"流程，需要用户明确同意（与转移同规则）。
- 分支负责者记录在分支投影里；移交事件带用户原话（AUT-04/05）。
- **令牌的校验在 API 层**（`kernel/identity.py`、`api.py` 的 `actor_for`）：令牌只在 `seat:claim` 的响应里出现一次，事件日志里只存它的 SHA-256（`seat.claimed.token_sha256`）。席位持有者会话的命令必须带有效令牌，否则 API 层写 `command.rejected` 并返回 409；`BrainActor.seat` 在令牌通过时才填任务编号。reducer 看到的授权依据是 actor 的会话是否等于席位持有者（或分支负责者），不接触令牌。没有会话编号的 `mcp` 请求（`UNKNOWN_SESSION`）可以查询和提议。指挥类请求被拒时，错误会说明内核拿不到会话编号，并提示检查 harness 是否把编号传给 MCP 服务。
- **托管的群聊大脑不需要令牌**（T-045）：请求带 `X-Orchestra-Brain-Entry: chat`、会话编号是内核自己记录的 `brain.session_started`、且席位持有者的入口是 `chat` 时，内核不再要求令牌（`resolve_brain(..., hosted=True)`）。令牌只存在于该会话 `orchestra mcp` 进程的内存里，进程一换（内核重启后 harness 恢复会话、Claude 进程重启、席位随 `brain.session_started` 或 `seat.transferred` 转到新会话）令牌就丢，而日志里席位仍属于它，于是每次都是"命令被拒 → seat_claim → 重试"。原生会话没有这层担保，仍要令牌。
- `seat:claim` 是唯一不要求令牌的指挥类入口（令牌就是它发的）：席位空着时领取成功；当前持有者再次领取时：能出示有效令牌（或是内核自己托管的群聊大脑，见下）→ 什么都不写，返回 `already_held`（T-045，避免每轮重复认领刷日志）；拿不出令牌（代理进程换过）→ 重发令牌；别的会话领取已被占用的席位 → 409。转移走 `seat:transfer`，需要用户同意：控制台点击（`consent.channel = console`，只接受来自控制台入口的请求），或原生会话里的问答（`channel = native`，必须带问题原文和回答原文）。接收方之后用 `seat:claim` 拿自己的令牌。
- 原话转交（AUT-06）：`relay.forwarded` 的 `text` 原样保存，不去空白、不改写。收件人是该分支的负责者；分支没移交过时就是席位持有者。

### 3.9 决策、审批与打断

- 决策事件：`decision.recorded`（新）、`decision.superseded`（含处置清单）。决策 Markdown 由事件渲染到 `missions/<M>/decisions/D-xxxx.md`。
- 红线识别（DEC-03/04）：

| 红线 | 机械识别方式 |
|---|---|
| 修改或删除已有指标 | 指标在 `mission.yaml` 的 `metrics` 中声明；对已有项的修改或删除只能通过 `mission_update` 命令，命令处理器识别并转为审批 |
| 更换主指标 | 同上，`primary_metric` 字段变化 |
| 删除数据 | 内核本身不删数据；工单规格中声明的删除操作转审批 |
| 合并到 main | 内核自己的合并目标只有 `orchestra/<M>/integration`（`gitops.integration_branch()` 在目标落到受保护分支时报错）。合并到用户的主线只有一条路：总指挥发起 `merge_main` 审批并写明 `merge_mission`，用户批准后，总指挥调 `integration_request(approval_id)`，内核执行 `mainline.*`（见下"合并到主线"）；没有已批准的审批就拒绝 |
| 对外操作 | 内核没有对外操作的命令；规格中声明的对外操作转审批 |
| 单工单 > 周额度 20% | 调度时按工单规模的周额度预估（`routing.yaml` 的 `cost_estimates`）判断，阈值是 `config.yaml: quota.task_redline_pct`（初值 20） |
| 超出任务预算 | 调度时按任务已归属的消耗（没有归属时按预估）+ 本工单预估，对比 `mission.yaml` 的 `budget` |

- 审批：`approval.requested`（类型、对象、问题原文）→ 待决 → `approval.resolved`（渠道 = 控制台 / 原生会话；原生会话须带问题原文和回答原文）。有 hook 时附带"旁证"字段，仅供参考，不影响结果（DEC-05/06）。
- 红线落点（`kernel/redlines.py`，纯函数）：任务说明的指标变化在 `PATCH /missions/{id}`（`commands.update_mission`）；其余都在调度器（`scheduler.schedule`）派发之前判断。命中红线时调度器不派发，而是写 `approval.requested`（编号 `A-xxxx`，`task` 指向该工单），reducer 把工单置为 `blocked` 并记 `blocked_by_approval`（DEC-07）；批准后工单回到 `ready` 且同类红线对该工单不再询问，拒绝则取消工单。其他工单照常调度。
- 指标变更的审批带 `mission_update`（新的任务说明）：批准时由 reducer 一并应用，拒绝则任务说明不变。只加指标不算红线；删除或改名已有指标、改动主指标（已有主指标被替换、方向改变或清空）才转审批。
- 审批的授权：`approval.requested` 只有总指挥或内核能写；`approval.resolved` 的 `consent.channel = console` 只接受控制台入口，`native` 必须逐字复述问题原文并带非空回答原文。T-064 起 `night_plan`、`mission_proposal`、`seat_transfer`、`repo_init` 也能由大脑带着用户原话（native）登记，不再只限控制台和命令行：能登记的是提出它的会话、座席转移的双方、或该任务的总指挥（项目级审批为任一活跃任务的总指挥）；以控制台渠道自称的大脑一律拒绝。托管大脑（`BrainActor` 的会话在 `brain.session_started` 里）登记时，命令层（`Commands._vet_words`，纯函数在 `kernel/consent.py`）再核对回答原文是该对话（线程）里用户最近 6 条消息之一的整条原文（忽略大小写和空白；只截一部分不算，因为"同意"是"不同意"的一部分），对不上返回 `not_authorized` 并写明下一步；原生会话仍靠 hook 的旁证（`utterance_seq`，项目级审批也算）。
- 决策 Markdown：`decisions/D-xxxx.md` 永远是最新版本；被取代的旧版本保存为 `D-xxxx.v<N>.md`，内容末尾注明被哪一版取代。文件由事件渲染，内核启动时按日志补齐缺的文件（`effects/commander.py` 的 `sync`）。
- 转向（INT-05，`task.steered`）：`queued` 由命令处理器根据当时情况定——工单有正在进行的回合且驱动支持转向（`caps.steer`）就是 `false`，副作用处理器立刻把话送进回合；否则是 `true`，话记在工单的 `pending_steers` 里，下一个回合的第一条消息以"Notes from the commander since your last turn"开头带上它们，`task.accepted.steers_delivered` 记下带走了几条（reducer 据此清掉这几条）。实时送达失败时退回为下一回合带上。已报告、阻塞或结束的工单不接受转向。
- 用户命令优先（INT-04）：唯一的写入者用优先级锁（`core.PriorityLock`）；用户和大脑的命令排在内核和执行者事件之前，正在进行的那一次写入不被打断。
- 打断级联（INT-02）：`decision.superseded` 的负载列出受影响工单的处置；运行中工单未列出的默认"跑完"。reducer 一次性完成状态更新，副作用处理器再对"停止"的工单发中断。

#### 工程型任务的需求审阅（PRJ-06）

- 需求规格放在项目的 `.orchestra/missions/<M>/requirements.md`，用 UTF-8（LF）Markdown 保存。文件只由内核写（T-070）：总指挥把正文放进 `approval_request(kind=requirements_review, requirements=<全文>)` 交给内核，内核写文件后发起审阅；托管大脑没有 `Write`/`Edit` 和 `.orchestra/` 的读权限，也不需要。只有持有该任务指挥席位的会话能带正文，正文为空或用在其他审批类型上会被拒绝并附下一步。省略 `requirements` 时，针对已有的文件发起审阅（用户自己写的文件）。改写需求就是再次带正文发起审阅：文件被覆盖，旧批准的摘要不再相符，自然失效。控制台的审批卡片（`GET /approvals/{id}` 的 `requirements_text`，仅当文件仍与审阅的摘要相符时给出）带可折叠的全文，用户看完再批准。审阅针对整份任务规格，申请时省略工单编号。内核读取原始字节并在 `approval.requested.requirements_sha256` 记录 SHA-256。
- 用户可以在控制台批准，也可以在总指挥的原生会话明确同意，由总指挥提交问答原文。批准时复查文件摘要。文件发生变化、被移除、为空或无法读取时，必须重新发起审阅。已批准的记录只对同一任务、同一字节内容有效。
- 当任务的 profile 含 `engineering` 时，内核拒绝提交未审阅规格的 `implement`、`fix` 工单，并给出审阅步骤。已入队或由内核生成的工单在实际派发前也要通过检查，等待期间保留待派发状态和原因。审批落盘后，调度器按最新规格重新判断。`explore`、`research` 照常派发。
- 文件读取发生在命令和调度副作用层。调度函数接收已读出的摘要，提交派发事件前内核在写锁内复查。重放只使用日志里的审批记录，不读取规格文件。

### 3.10 驱动层（Drivers）

统一接口（EXE-01）：

```python
class Driver(Protocol):
    vendor: Vendor
    caps: Capabilities            # 能力表，初值见下表，CLI 升级后由契约测试复核
    async def open(self, spec: SessionSpec) -> Session
    async def resume(self, session_id: str, spec: SessionSpec) -> Session
    async def send(self, s: Session, inp: TurnInput) -> Turn
    async def steer(self, s: Session, t: Turn, inp: TurnInput) -> bool   # 不支持时返回 False
    async def interrupt(self, s: Session, t: Turn) -> None
    async def close(self, s: Session) -> None
    async def read_quota(self) -> QuotaReading
    def events(self, s: Session) -> AsyncIterator[DriverEvent]
```

`DriverEvent`：`session.started`、`turn.started`、`progress`（文本）、`tool_step`（名称、摘要）、`turn.completed`（最终文本、用量）、`error`（类型：限额 + 重置时间 / 瞬时 / 致命，附原始内容）、`quota.updated`。

| 厂商 | 进程模型 | 关键调用 | 插话 |
|---|---|---|---|
| Codex | 一个共享的 `codex app-server` 进程，按 threadId 区分会话 | `thread/start`（cwd = worktree，`approvalPolicy: never`，`sandbox: workspace-write`，developerInstructions = 执行者契约）、`thread/resume`、`turn/start`（model、effort）、`turn/steer`（expectedTurnId）、`turn/interrupt`、`account/rateLimits/read` | 支持 |
| Claude | 大脑：常驻 stream-json 进程（`--session-id` / `--resume`）；工单：每个工单一个进程 | `--input-format stream-json --output-format stream-json --verbose --model <id> --effort <e> --append-system-prompt-file <契约文件>`；额度用 `get_usage` 控制请求 | 支持（在工具调用之间并入当前轮） |
| agy | 每个会话一个 stream-json 进程，跨轮常驻 | `--input-format stream-json --output-format stream-json --model gemini-4-hydrogen-<effort> --dangerously-skip-permissions [--conversation <id>]`；额度 `agy -p /usage --output-format json` | 不支持，排到下一轮 |

能力表初值（EXE-05，来自 M0 实测）：

| 能力 | Claude | Codex | agy |
|---|---|---|---|
| 中途插话 | ✅ 在工具调用之间并入当前轮 | ✅ `turn/steer` | ❌ 排到下一轮 |
| 不调用模型读取额度 | ✅ `get_usage`，一位小数 | ✅ `account/rateLimits/read`，整数 | ✅ `/usage`，有噪声 |
| 原生会话可被后台命令唤醒 | ✅ | ❌ 桌面应用不行（12-12 实测：后台进程随工具调用结束，不会开新回合）；改用 Codex 定时任务回来查看。托管 Codex 由内核 `turn/start` 唤醒，可行 | ✅（Antigravity 桌面应用） |
| hook（用户原话） | ✅ | ✅ | ❌ |
| MCP 能拿到会话编号 | ✅ 环境变量 | ✅ `_meta` | ✅ `_meta` |
| 读 AGENTS.md | ✅（内置插件） | ✅ | ✅ |
| 项目技能目录 | `.claude/skills/` | `.agents/skills/`、`.codex/skills/` | `.agents/skills/`、`.agent/skills/` |
| 沙盒 | 未用 | ✅ `workspace-write`（Windows 沙盒真实生效） | 未用 |
| 并发上限初值 | 1 | 2 | 2 |

权限：无界面模式下，需要用户确认的工具调用会被直接拒绝，因此工单会话默认以"不弹确认"的方式运行（Claude 的权限模式、Codex 的 `approvalPolicy: never`、agy 的 `--dangerously-skip-permissions`）。Codex 的范围靠沙盒控制：`workspace-write` 下工作目录外不能读写、默认断网；工单需要的额外路径通过可写根目录放行，需要联网的工单在规格里声明，驱动再打开网络访问（NFR-13）。Claude 和 agy 的范围靠 worktree 和路径约束检查，不是安全边界。

执行者精简模式（EXE-08）：程序启动的会话默认会加载用户的全部配置（M0 实测：Claude 基础上下文约 46k token，含 119 个 skill、17 个插件；Codex 每个线程启动用户的全部 13 个 MCP 服务），执行者会话必须精简：

| 厂商 | 做法 |
|---|---|
| Claude | `--strict-mcp-config --mcp-config <只含内核 MCP 的文件>`；关闭用户 skill 和插件的具体参数在 WP2.3 实测确定〔实测〕 |
| Codex | `thread/start` 时按线程传入配置，只启用内核 MCP；技能同理〔实测：按线程关闭用户 MCP 的写法〕 |
| agy | 每个会话一个独立的 `--gemini_dir`（位于 `%LOCALAPPDATA%\Orchestra\agy\<会话>`），其中只配置内核 MCP；登录状态仍然有效 |

精简后项目的 AGENTS.md 必须仍在指令来源中（Codex 可从 `thread/start` 返回的 `instructionSources` 核对）。`orchestra doctor` 报告精简与完整两种模式的基础上下文 token 数。

内核 MCP 的批准：Codex 在 `approvalPolicy: never` 下会直接拒绝 MCP 工具调用，而且被拒后模型仍可能声称调用成功（M0 实测项 9）。驱动给内核 MCP 服务设置 `default_tools_approval_mode = "approve"`；内核以自己实际收到的调用为准，不采信模型自述（EXE-10）。

Codex 进程与协议：
- 直接启动原生 `codex.exe`，并设置 npm 包装脚本会设的 `CODEX_MANAGED_PACKAGE_ROOT`、`CODEX_MANAGED_BY_NPM`，避免 node 父进程常驻（参考 `probes/_common.py`）。
- 每个 JSON-RPC 请求都有超时；超时后重启 app-server，重新 `thread/resume` 受影响的会话。不调用 `plugin/list`（本机实测超过 4 分钟不返回，并卡住同一进程上之后的所有请求）。
- 数据结构以 `codex app-server generate-json-schema` 导出的官方 schema 为准；CLI 升级时先对比 schema 差异（WP2.2）。

agy：输入消息用 `{"event": "user", "message": {"content": ...}}`（字段名是 `event`，不是 `type`）。agy 另有 `agy acp`（Agent Client Protocol）模式，带取消请求，WP2.4 开工前评估是否改用。

限额识别（EXE-09）：先看结构化错误；再用正则 `rate.?limit|usage limit|limit reached|hit your .{0,20}limit|quota|\b429\b|too many requests`；Claude 报错末尾的 `|<unix 秒>` 解析为重置时间；用一张数据驱动的规则表区分"可重试"和"长期限额"（参考 Bernstein 的做法）。

进程管理（EXE-06/07）：所有 CLI 子进程放在一个 `KILL_ON_JOB_CLOSE` 的 Windows Job Object 里；`CREATE_NO_WINDOW`；环境变量 `PYTHONUTF8=1`，工单执行者按白名单传递，个人接手方按 NFR-11 以用户正常环境为基准、清理父 Agent 与 Orchestra 内部变量后再注入防递归标记；提示词写入文件后通过 stdin 或 `--*-file` 参数传入。

**个人接手方（互调 M1）。** 与工单执行者共用驱动，不套用上面的精简模式和跳过权限的参数。依据见探针结果第 8、9 节。

| 厂商 | 权限与拒绝（COOP-16/17） | 防递归（COOP-07） | 型号（COOP-23） | 续接 |
|---|---|---|---|---|
| Codex | 线程用 `on-request` + `workspace-write`。命令与文件审批回 `decline`，MCP 工具的 `mcpServer/elicitation/request` 回 `{"action":"decline"}`，未知服务端请求同样拒绝，都记入 `denied_actions` | 线程级关闭 `orchestra`，标记写线程级配置 | 以回合后 `thread/read.model` 为准，`thread/start` 回显不算。`modelNotFound` 回合立即失败，报原因并提示重选，后续回合用有效型号重设 | `thread/resume` 重传审批、沙箱和 MCP `config`，否则沙箱退回只读、覆盖丢失 |
| Claude | 沿用用户权限模式，加 `--permission-prompts none`。被拒时 `result` 仍为成功、退出码 0，以 `permission_denied` 系统消息和 `result.permission_denials` 为准 | `--disallowedTools` 屏蔽 `mcp__orchestra__*` 及插件别名 | `system/init.model` | `--resume` 每次重传屏蔽参数 |
| agy | 沿用用户默认配置目录，不传独立 `--gemini_dir`。拒绝 `session/request_permission`。拒绝一次后同轮后续动作可能全部失败且无说明，按已有成果判定并附被拒动作 | Orchestra 工具可见，靠标记由代理拒绝 | 取会话报告的当前型号，不能确认时报未知 | `session/load` 重传会话参数 |

三家结果都分开记录请求型号、配置解析型号和厂商可观测型号。

### 3.11 大脑托管（BrainHost）

代码在 `kernel/brains.py`（托管与回合）、`kernel/brain_wake.py`（唤醒规则，纯函数）、`kernel/brain_drivers.py`（真实驱动的配置）、`kernel/brains_api.py`（HTTP）。

- **常驻会话**（CHT-01）：群聊里的 Claude（`Vendor.CLAUDE`）、Gemini（`Vendor.AGY`）和 Codex（`Vendor.CODEX`，T-083）是内核托管的会话，每个大脑一个后台任务，随 `orchestra serve` 启停（`chat.enabled` 初值 true；`--fake` 用假驱动）。**按需启动**：第一次有包要递送时才打开会话，空闲不消耗额度；会话 id 写进 `brain.session_started`，内核重启后用驱动的 `resume` 续接，续接失败时开新会话并在群聊里说明上下文没有带过来。新会话顶替旧会话时，旧会话以群聊会话身份持有的指挥席位由同一条 `brain.session_started` 转给新会话（reducer 完成，令牌摘要不变，新会话重新 claim 即拿到自己的令牌），群聊里写一条系统报告说明。
- **一轮**：`next_delivery(member)` 给出包 → `driver.send` → 驱动发出 `TurnStarted` 后才写 `chat.delivered`（游标前进）→ 读事件流：`Progress` 文本用 `split_progress` 逐条找出完整的 `<progress>` 写成 `chat.progress`（流式，同一条不重复写），其余文字和 `ToolStep` 收进工作笔记（`kind=notes`），`TurnCompleted` 后 `hand_back` 交回最终回答。只认本回合的驱动事件：`turn` 为空的错误（CLI 空闲时退出留下的）和其他回合的事件一律忽略；`send` 成功但回合在 `TurnStarted` 之前失败时，下一次的包标为"可能重复"。重启时若某成员已递送却没有回答（回合被打断），续接（或新开）会话后用 `resend` 重发这一轮发给它的原文（从这一轮的开头消息起，含插话），包首是"可能重复"的提示，再加一行"系统事件"说明回合被打断。交回时跳过这一轮里该成员已经写过的同样的进展和笔记（交回中途崩溃后再交回不重复）。
- **出错**：驱动报错（含限流）、会话开不起来、发送失败、`timeouts.stall_minutes` 内没有任何输出（中断该回合，按出错处理）都不自动重试：群聊里写一条系统报告（原因加下一步），成员状态显示"出错"直到下一个成功的回合。已开始的回合由内核用 `close_round` 写一条占位回答收尾（actor 是内核；这一轮之前的回合已给出回答、因插话补发的回合失败时，占位就是那个回答），轮次继续往下走；还没开始的包保持不动，等用户再给**这个成员**发消息（给另一个成员的轮次不算）或在顶栏重新选择模型时再试。例外是"两人都答"的轮次：另一方在等它，所以启动失败（或发送失败）的一方也由内核写占位关闭它的部分，轮次照常往下走，盲答照常公开。用户追加了、但大脑没收到的插话留在游标之后，系统报告里说明，下次给它发消息时一起送过去。
- **插话**（CHT-08）：Claude 或 Codex 答题时，`take_interjections` 取出给它的插话，用 `driver.steer` 送进当前回合并确认递送；回合刚结束、或正在交回时才来的插话，`hand_back` 会拒绝写回答（进展和笔记照写）并给出插话包，作为同一轮里的一个单独回合发送，前一回合的回答并入笔记，最终回答只有一条。Codex 用 `turn/steer`（`STEERABLE_MEMBERS`）。Gemini 不支持转向，插话排到它的下一轮（群聊内核已排队）。
- **唤醒**（CHT-10）：活跃任务的席位持有者是群聊会话（`seat.holder.entry == "chat"`，由 `orchestra mcp --entry chat` 声明、且只对内核自己启动的会话生效）时，空闲的它被唤醒：相关事件的判定与 `orchestra wait` 相同（`kernel/pending.py` 的 `relevant_events`），但时机是托管大脑自己的规则（T-045，降低 token 消耗）：事件分两类——需要它行动的（`WAKE_TYPES`：`task.verified`、`task.failed`、`task.blocked`、`task.interrupted`、`approval.requested`、`approval.resolved`、`integration.conflict`、`integration.merged`、`relay.forwarded`、`vendor.paused`（额度告警）、`review.completed`、`job.finished`、`proposal.made`）和只供参考的（`INFORMATIONAL_TYPES`：`branch.handed_over`、`seat.transferred`、`decision.superseded`、`mission.completed`、`mission.abandoned`）。只供参考的事件自己从不唤醒，只随下一次唤醒或用户消息一起带上。需要行动的事件在"最新一条已经安静了 `chat.wake_settle_seconds`（5 秒）"后合并成**一次**唤醒（所有相关事件按顺序都在里面）；最老的一条最多拖 `chat.wake_max_hold_seconds`（30 秒），免得持续不断的事件让唤醒永远等下去。时间只来自注入的 `Clock`。用户在等待期间发消息：立刻回答用户，待发的事件放在同一轮里一起交给它（用户消息之前），游标照常前移。`wake_batch_seconds` 现在只管 `orchestra wait` 和 `GET /pending`。唤醒是一轮"系统事件"包（事件摘要，标明来自内核而不是用户），回答写在轮次外（`round=0`）。每个任务各有一个游标，首次看到时从席位声明处算起，不早于托管开始时的日志末尾；唤醒后游标移到这一批读到的最后一个事件。游标写进 `brain.wake_moved`（唤醒回合开始时，以及首次看到或不再持有某个任务的席位时），状态在 `BrainRecord.wake_cursors`，重启后从这里接着算：合并窗口里还没唤醒的事件不会丢，已唤醒的不会重来。
- **MCP 与权限**：大脑配了 Orchestra 的 MCP 工具，用同一套指挥工具（CHT-05），启动命令取自 `resolve_orchestra_command()`，参数 `mcp --harness <厂商> --entry chat --config-dir <目录>`，身份是 `SessionIdentity(entry="chat", harness, session_key=<驱动会话 id>)`。2026-12-11（T-079）起大脑的权限放开到接近单独使用的 CLI，模型、规则和审批流程见 3.9 之后的"大脑权限模型与工具审批（T-079）"；Claude 的 MCP 配置里该服务带 `"alwaysLoad": true`（工具从第一轮起就在提示词里，不经 `ToolSearch` 延迟加载，T-045），并另加 `permission_prompt` 工具（只给 `--entry chat` 的会话，不在 `TOOL_SPECS` 里，所以不占每轮工具定义的字符上限）。
- **已知限制**：大脑有了 shell 以后，对 `.orchestra/` 和 Orchestra 状态目录的禁止只能尽力挡住（见"大脑权限模型与工具审批"）；盲答的密封答案在 `.orchestra/events.jsonl` 里，同样只能尽力挡住，盲答的封存对群聊递送和控制台是严格的，对一个有 shell 的大脑不是。agy 没有按路径的读权限控制：它读文件通常不发 `session/request_permission`，规则判断管不到，托管的 Gemini 技术上读得到 `.orchestra/events.jsonl`。
- **附件**（CON-03）：图片且该厂商 `caps.direct_images` 为真时作为 `TurnInput.images` 直接传；否则（以及 PDF、表格、其他文件）在包文本里附上项目相对路径和"用你的读文件工具查看"。
- **模型与强度**（CON-06）：可选项来自 `vendors.<厂商>`。2026-12-11（T-076）起列表来自各 CLI（见"模型目录"一条），不再受档位上限（`ceiling`）限制，也不禁用任何模型（`deny`、`allow_only` 只是用户自己写的过滤）；每个模型有自己的强度列表（agy 的强度写在模型 id 末尾，合并成"模型 + 强度"两个下拉）；列表之外的选择被拒绝（422，带原因和建议），谨慎模型旁标"谨慎"，用户亲手选不需要确认。选择记在 `brain.configured`（T-075 起可带 `thread`：只改这个对话，`reset: true` 删掉这个对话自己的选择；不带 `thread` 的是项目默认值，旧日志里的都是这种），初值来自 `config.yaml` 的 `chat.claude`、`chat.gemini`、`chat.codex`（Claude `opus`/`high`，Gemini `hydrogen`/`medium`，Codex `gpt-6.2-sol`/`medium`（可写别名 `sol` 或模型 id，T-083；Codex 每回合都带 `model`/`effort`，换模型不需要重开线程），这里的 `hydrogen` 是模型别名；旧配置里的 `chat.hydrogen` 键读作 `chat.gemini`；加载配置时校验在可选范围内）。更换在该成员**下一轮**生效，正在答的一轮不受影响；Claude 需要重启进程并续接会话，回应里带 `cache_warning: true`，页面据此提示"可能丢失缓存"；Gemini 换模型或强度同样靠续接生效。新会话或换了模型后的续接写 `brain.session_started`。**按对话**（T-075）：某个大脑在某个对话里用什么 = 这个对话自己的选择（`BrainRecord.overrides[thread]`，STATE_VERSION 35），没有就用默认值；开会话、续接、唤醒轮都按所在对话取，改一个对话的选择只让这个对话的会话换新。白名单在设置的那一刻检查，只有用户能改。
- **接口**：`GET /api/v1/brains`（每个成员的 `model`、`effort`、可选 `models`/`efforts`、`status`：`idle`/`answering`/`starting`/`error`，`session_id`，换了但还没生效时的 `running`，`error`，`cache_warning`）；`POST /api/v1/brains/{member}` `{model, effort}`，回应 `BrainChanged`（`changed`、`seq`、`cache_warning`、`applies`）。`GET /brains?thread=T` 返回这个对话里实际的设置，`overridden` 标明是自己的选择还是默认值，`default_model`/`default_effort` 是回退的默认值，`sequential_order` 是顺序回答的默认顺序；`POST /brains/{member}` 的请求可带 `thread`；`DELETE /brains/{member}?thread=T` 恢复这个对话的默认。页面顶栏的两个选择框读写这些接口，显示和修改的是当前对话的设置。

### 3.12 群聊（Chat）

本节是工程群聊。个人群聊见第 13 节。

一个项目一个群聊，成员是用户、Claude、Gemini、Codex（`ChatMember`；T-083 起 Codex 是第三个大脑，`chat.sequential_order` 是 2 到 3 个大脑的有序列表、默认三个全在；`ChatMessage` 对 `both` 只要求至少两个收件人，旧日志里的 `both`（当时的全部大脑）照常回放；2026-12-11 起，之前叫 `hydrogen`，`ChatMember`/`ChatAuthor` 的 `_missing_` 把旧值映射为 `gemini`，读配置的 `chat.hydrogen`、`chat.default_member`、`chat.sequential_order`、API 参数和控制台本地偏好同样接受旧值，旧日志不改写）。代码在 `kernel/chat.py`（命令、查询、进展切分、系统报告）、`kernel/reducers/chat.py`（规则与状态）、`kernel/chat_api.py`（HTTP）。

- 群聊消息就是事件（`chat.message`），群聊历史 = 事件日志的投影（CHT-09）；文本只在日志里，内核状态（`KernelState.chat`）只记轮次、游标、消息计数和已报告的源事件。消息编号 `C-0001` 起，由内核从状态分配，不留空号。
- **轮次**：用户的一条消息开启一轮，接收者（`to`）和"两人都答"方式（`both`）写进事件，重放不依赖配置（ADR-08）。一个大脑的回答（`kind=message`）完成它在这一轮的部分；轮次外（`round=0`）的消息不影响任何轮次（系统报告、大脑主动说话）。
- **接收者**（CHT-03，`resolve_recipients`）：1. 用户开了"两人都答"：所有大脑。顺序回答时，请求的 `mentions` 点了两个以上就按点名的顺序答（T-075，顺序记在消息的 `to` 里，回放和页面都读它），否则取 `chat.sequential_order`（初值 Claude 先）；盲答不受影响；2. 有 @ 用被 @ 的大脑；3. 否则如果活跃任务的席位持有者是群聊会话（`entry == "chat"`）就给它；4. 否则给 `chat.default_member`（初值 Claude）。
- **递送**（CHT-02）：每个大脑一个游标（`ChatState.cursors`）。`next_delivery(member)` 给出包：游标之后、不是它自己发的、对它可见的 `chat.message`，每条格式为 `[来源 · HH:MM]` 加原文（系统报告在内，工作笔记不在），止于它下一个接收轮次的开头消息之前。传输层确认后由 `confirm_delivery` 写 `chat.delivered`，游标才前进，该成员在这些轮次里变成"回答中"。重发同一个包时 `uncertain=True`：包首注明可能重复，事件里记 `uncertain`。重启后游标来自重放，包与重启前一致。成员回答中时 `next_delivery` 给 `None`，它的下一轮排队。
- **顺序**（`sequential`）：后者要等前者回答完才能收到包，包里含前者的回答。**盲答**（`blind`，CHT-04）：双方同时收到相同的包；两份回答都写成 `sealed=true` 的 `chat.message`，在 `chat.revealed(round)` 之前不进入任何大脑的包（包停在第一条未公开的消息之前，游标不会越过它）；两份都完成后写 `chat.revealed`，页面据此取消遮挡。
- **插话**（CHT-08）：Claude 或 Codex 正在回答（盲答轮次除外）、用户又只问他一个人：消息并入他当前这一轮（`round` 是那一轮，`to=[claude]` 或 `[codex]`，序号记进 `ChatRound.interjections`），`take_interjections(claude)` 给出要转向送入当前回合的包；Gemini 或"两人都答"遇到忙碌的成员、或 Claude 在答盲答轮次：开新一轮，`queued_for` 标出忙碌的成员，页面显示"排队中"，到它答完才递送。这一轮里还有没递送给 Claude 的插话时（`ChatState.unsent_interjection`），reducer 拒绝 Claude 自己写的回答（`conflict`），`hand_back` 据此改为给出插话包。
- **占位回答**：大脑不会回答某一轮时（回合失败、或"两人都答"里会话启动失败），内核以 `KernelActor` 写一条该大脑署名的 `kind=message` 关闭它在这一轮的部分：它算作已递送且已回答（游标不动，没收到的消息随它的下一个包送达），盲答轮次里同样封存，两份都到齐后照常公开。只能写回答，不能写笔记；该成员必须是这一轮的接收者且还没回答。
- **进展与笔记**（CHT-06）：`split_progress(text)` 只识别完整的 `<progress>…</progress>`，Markdown 围栏代码块和行内代码里的不算，未闭合的当普通文字；其余是工作笔记。大脑一轮交回时（`BrainTurnOutput`）每条进展写 `chat.progress`，工具间的文字写一条 `kind=notes` 的消息，最终回答写 `kind=message`；流式到达的进展用 `write_progress` 逐条写。每一步都是各自的命令、各写一个事件（ADR-04）。
- **系统报告**（CHT-07）：`ChatReporter` 订阅内核事件，`task.verified`、`task.failed`、`integration.merged`、`approval.requested` 各写一条 `author=system, kind=report` 的 `chat.message`（`report` 记源事件类型、源事件 seq、工单、状态、摘要），事件落盘之后再往 `.orchestra/reports/chat-reports.md` 追加一行。reducer 对同一个源事件 seq 只接受一份报告，重启不会重复。
- HTTP：`POST /api/v1/chat/messages`（用户发消息，入口 `console`）、`GET /api/v1/chat?after=<seq>`（历史投影）。

### 3.13 Git 操作（GitOps）

- 集成分支：任务开始时从基线创建 `orchestra/<M>/integration`。
- 工单分支：`orchestra/<M>/<T>`，从集成分支最新提交（或依赖工单的分支）创建。
- worktree：`%LOCALAPPDATA%\Orchestra\wt\<项目键>\<T>`（固定在这里，不随 `--config-dir` 移动，以保持路径短），项目键为项目路径哈希的前 8 位。config.yaml 的 `vendors.<厂商>.command` 设了路径时，内核用它启动该厂商的 CLI，不再到 PATH 里找。
- 禁止执行者推送（REV-03）：启用 `extensions.worktreeConfig`；在工单 worktree 的专属配置里把各远程的 `pushurl` 设为无效值，并把 `core.hooksPath` 指向一个只含拒绝推送的 `pre-push` 钩子的目录。这是防护措施，不是安全边界（NFR-13）。
- 交付提交：执行者本轮结束后，内核以 `Orchestra <orchestra@localhost>` 身份把改动提交到工单分支（不含 `.orchestra-task/` 和 worker skill；无改动不提交）（T-025）。
- 合并到集成分支：内核在专用的集成 worktree 里 `merge --no-ff`；冲突则中止合并并生成冲突解决工单（REV-04）。发起方式：`POST /integrations` / `orchestra integrate <T>`，或配置 `integration.auto_on_verified: true` 时工单验证后自动发起。依赖工单在上游合并之前保持延后（T-025）。
- main：审批通过后内核在本地合并；推送到远程 main 属于对外操作，由用户执行。
- 清理：worktree 目录只在其分支提交已保留后删除；分支永不删除（REV-05）。
- 所有 git 操作调用 git 命令行，不使用 git 库。

### 3.14 验收与评审

- 工单规格的 `checks` 是一组命令：`{name, cmd, timeout_s, expect_exit}`。执行者交付后，内核在 worktree 里依次执行，结果写入 `checks.json`（`kernel/verify.py`）。命令在 Windows 上由 `cmd.exe` 执行（其他平台 `/bin/sh`），退出码如实记录；要运行 PowerShell 脚本须写成 `powershell -NoProfile -File <脚本>`。每条检查的进程树放在随句柄关闭而结束的 Job Object 里，超时即整体结束。
- 实现类工单至少要有一条检查。检查全部通过，工单直接 `verified`（REV-01）；内核不自动发起评审（T-063，2026-12-10 用户决定）。没有检查的调研和分析类工单交付后同样直接 `verified`，由总指挥把关。
- **参考评审**（REV-02，T-063）：只由总指挥或用户对已 `verified` 的工单发起（`review_request` / `POST /tasks/{id}:review` / `orchestra task review`，可选 `vendor`）。评审工单：输入为原工单的规格、diff、报告；路由为 `min_tier = max_tier = low`（各厂商阶梯的最便宜一档）；厂商优先选不同于作者的（`scheduler._reviewers` 先排他家候选、再排作者自己的），总指挥指定 `vendor` 时用指定的；输出 `review.json`：`{verdict: approve | request_changes, findings: [{severity, file, line, issue, suggestion}]}`。
- 读取 `review.json` 时先做安全的规范化（`line` < 1 视为无行号、空的 `file` 视为无文件，T-062），再按上述契约校验；契约本身不放宽。
- 评审结论只作参考：评审工单结束时内核对被审工单写 `review.completed`（带 `verdict` 和 `findings`，总指挥被唤醒，唤醒文字里直接列出发现的问题），被审工单的状态不变；评审工单失败（含 `review.json` 读不出来）只让评审工单 `failed`，失败原因里附上评审者写的内容节选，被审工单不受影响，可再次请求。不自动生成修复工单，也没有评审轮数上限（`review_max_rounds` 已废弃，旧配置里写了仍能加载，内核不再读取）；`ReviewPolicy` / 规格里的 `review` 字段同样废弃、不再起作用，旧日志里的规格照常加载。
- **旧日志重放**：`review.requested` / `review.completed` 的状态边在 `verifying` 之外也允许 `verified`；`task.verified` 不再要求评审结论；`task.dispatched` 不再禁止评审与作者同厂商。旧日志里自动评审流程产生的评审工单、修复工单和各事件照常重放；升级时仍在进行的评审（被审工单停在 `verifying`、`review_pending`）结束后，被审工单直接 `verified`，评审结论照常以 `review.completed` 送给总指挥。

### 3.15 后台作业（Jobs）

- 执行者在 worktree 里运行 `orchestra job start --name <名称> -- <命令>`；身份通过内核注入的环境变量 `ORCHESTRA_TASK_TOKEN` 识别。
- 作业进程**不**放进会随内核结束的 Job Object，以便内核重启时长时间实验不被中断。作业通过一个包装脚本启动，退出时写入退出码文件；内核记录 pid 和启动时间，重启后据此重新接管。
- 作业结束 → `job.finished`（退出码、日志路径）→ 按工单规格的 `on_job_done` 派发后续工单，或通知负责者（TSK-11）。

### 3.16 MCP 代理与插件

以下为已启用的工程行为。个人接口与短 Skill 约定见第 6.2 节，不依赖工程唤醒机制。

- `orchestra mcp`：stdio MCP 服务，由各家 harness 按会话启动；把工具调用转成对内核 HTTP API 的请求；保存本会话的席位令牌；每个工具结果附带 `pending`（待处理事件数、是否紧急、摘要）（MCP-04）。`mission_status`、`task_get`（`summary` 层）和 `quota_get` 默认返回紧凑文本，传入 `format: "json"` 可取完整 JSON。
- `/pending` 与 `/events/wait` 的"相关事件"（`kernel/pending.py`）：只限上面"紧急"和"普通"两类事件；任务过滤开着时只看该任务的事件（`vendor.paused` 无任务，总是相关）；调用者本会话自己引起的事件不算；`relay.forwarded` 只给该分支的负责者（用户入口的查询看到全部转交）。紧急事件让长轮询立刻返回；普通事件在最旧的一条满合并窗口（`wake_batch_seconds`）时一起返回，所以窗口内陆续完成的五个工单只唤醒一次。超时返回 `count = 0` 且 `latest_seq = after`。摘要最多 20 行，转交的原话不截断。
- `orchestra wait`：长轮询 `/api/v1/events/wait`，**只在托管总指挥也会被叫醒的事件上**退出（T-061：判断是 `pending.is_wake_event`，与 `brain_wake` 共用一条规则；`task.verified`/`failed`/`blocked`/`interrupted`/`deferred`、审批、`mission.work_finished`、`integration.*`、`vendor.paused`、`relay.forwarded`，以及无人值守的 `unattended.deferred`/`unattended.ended`；额度快照、心跳、席位与分支交接之类的信息性事件不会让它退出，只在下一次退出时随带）。退出时打印不超过 1,500 字符的中文摘要（发生了什么、涉及的工单与任务、建议的下一步、下一次的 `--after`；`--json` 仍给原始 `PendingSummary`）。无人值守运行结束时，摘要里直接带上早报全文（`PendingSummary.morning_report`，最多 700 字符），原生会话不必去读事件日志。退出码 0 = 有事件，2 = 超时，1 = 出错；`--timeout auto` 由内核估算（`kernel/wait_estimate.py`：在跑工单预计剩余时间的最大值，按已结束尝试的耗时中位数估，没有样本取 15 分钟，受 `max_minutes` 限制；有排队的再加一轮；无人值守运行在跑时不超过结束时间加 1 分钟；夹在 5 到 60 分钟之间），超时时打印一句进度（如“2 张在跑, 预计还要 10 分钟”）。非终端管道输出强制按 UTF-8 写出，避免 Windows Git Bash 下中文摘要乱码；总指挥 skill 指导模型把它作为后台命令运行，处理完再重新启动（MCP-05）。M0 实测：Claude Code 与 Antigravity 桌面应用都会在后台命令结束时自动唤醒会话；Codex 桌面应用在 12 月 12 日补测中不可依赖此机制。内核托管的 agy 会话走 ACP（`clientCapabilities` 为空）。T-086 实测 agy 自带 `run_command`，命令由 agy 自己执行，但没有可供唤醒的后台命令机制：它由内核主动开一轮唤醒，不靠 `orchestra wait`（T-061 结论，未实现任何东西）。
- 插件包（MCP-03）：

```
plugin/
  plugin.json               # Agent Plugin 清单
  mcp/orchestra.json        # MCP 服务配置：command = orchestra mcp
  skills/
    orchestra-commander/SKILL.md   # 怎么当总指挥：领席位、拆工单、写规格、下钻、审批规则
    orchestra-worker/SKILL.md      # 执行者契约：report.json、尝试记录、作业、禁止事项
    orchestra-advisor/SKILL.md     # 参谋：挑错、独立方案、立场变化规则
  templates/
    AGENTS.md               # 项目规则模板
    CLAUDE.md               # 只含一行 @AGENTS.md
```

- 技能的安装位置（M0 实测项 8）：Codex 和 agy 能从项目的 `.agents/skills/` 发现技能；Claude 只认 `.claude/skills/`（或通过插件安装）。`orchestra plugin install --harness claude|codex|agy [--project 路径]` 把三个 skill 写进 `.agents/skills/`，并为 Claude 在 `.claude/skills/` 下同步一份；项目级 MCP 配置按各家实测写入：Claude 写 `.mcp.json`，Codex 写 `.codex/config.toml`（含 `default_tools_approval_mode = "approve"`），agy 无项目级 MCP 配置，打印手动配置步骤且不改用户级配置；项目级 `UserPromptSubmit` hook（MCP-06）：Claude 写入 `.claude/settings.json`（`hooks.UserPromptSubmit`），Codex 写入 `.codex/hooks.json`（`hooks.UserPromptSubmit`），均幂等追加不覆盖已有 hook，命令为 `orchestra hook user-prompt --harness <claude|codex>`；agy 无 hook 机制，安装输出中说明。
- 规则文件：三家都读项目根目录的 `AGENTS.md`（Claude 通过内置插件 `cc-plugin-agents-md`）；`CLAUDE.md` 保留 `@AGENTS.md` 一行，作为内置插件变化时的保险。
- 关键规则不只写在 AGENTS.md：便宜的模型加载了 AGENTS.md 也不一定照做（M0 实测项 8），所以工单的硬性规则由内核写进每个工单的 `contract.md`，能机械检查的在交付时校验（TSK-13，见 6.4）。

### 3.17 控制台（Console）

- 内核在 `http://127.0.0.1:<端口>/` 提供静态页面（不需要令牌）和 `/api/v1`；`GET /api/v1/stream?after=<序号>` 以 SSE 推送事件，页面用 `fetch` 读流以便在请求头带令牌，断线后用 `Last-Event-ID` 补齐（CON-09）。原定 WebSocket，改 SSE 是为了不新增依赖，且推送本来就是单向的（2026-12-09）。
- 页面（设计见 `docs/console-design.md`）：`index.html` + `console.css` + 原生 ES 模块（`store.js` 状态、`chat.js`、`panels.js`、`render.js`）+ `vendor/`（固定版本的 markdown-it、highlight.js、KaTeX、DOMPurify）。无构建步骤。个人群聊页（V2）另见第 13 节。
- T-073 重新设计了页面（结构和视觉见 `docs/console-design.md`）：审批改在输入框上方的托盘里，工单详情在右侧抽屉里看，侧栏各节可折叠，有浅色/深色/跟随系统三种主题。接口不变，只有 `GET /api/v1/status` 多了只读的 `project`（项目文件夹名，供窗口区分项目）。
- 任务卡显示总指挥的清单（T-053，`scoreboard_model.js` + `mission_panel.js`）：每条一行，勾选框只读，标题旁 `完成数 / 总数`；无条目不显示；前 20 条展开，其余折成“还有 N 条”；折叠只存在前端，不写状态，控制台没有编辑入口。
- 渲染管线：Markdown → HTML → DOMPurify 净化 → 插入页面（CON-02）。图片只允许引用 `.orchestra/` 下的文件，由内核按路径提供。
- 桌面外壳：pywebview 窗口 + pystray 托盘；命名 Mutex 单实例；关窗隐藏；托盘退出时结束内核。令牌通过 pywebview 的 JS 桥注入，不出现在 URL 中。复用用户旧项目 `run_desktop.py` 的做法。

---

## 4. 数据模型

### 4.1 目录布局

```
<项目根>/
  AGENTS.md                         # 项目规则（开放标准）
  CLAUDE.md                         # @AGENTS.md
  .orchestra/
    project.yaml                    # 项目配置（名称、默认总指挥、路由覆盖）
    knowledge/                      # 共享知识（建议提交到 git）：K-<事件序号>-<标题 slug>.md
    missions/
      M-0001/
        mission.yaml                # 任务说明（目标、指标、模式、预算、参数覆盖）
        brief.md  plan.md           # 总指挥撰写；通过工具更新并记录哈希
        branches/B-01/plan.md       # plan.updated 写入，事件里记全文的 SHA-256
        branches/B-01/handoff-<序号>.md
        decisions/D-0001.md         # 由事件渲染（最新版）；旧版 D-0001.v1.md
        tasks/T-0001/
          spec.json  context.md  report.json  attempt.md  checks.json  review.json
        jobs/J-0001/job.json
        reports/                    # 早报、日报
    uploads/                        # 用户上传
    runs/T-0001/<次数>/stream.jsonl  # 原始 CLI 输出（不提交）
    events.jsonl  snapshot.json     # 不提交

%LOCALAPPDATA%\Orchestra\
  config.yaml                       # 厂商、模型白名单、余量、并发
  routing.yaml                      # 全局路由规则
  token                             # 访问令牌（仅当前用户可读）
  kernel.json                       # 端口、pid
  global.jsonl                      # 额度快照、厂商暂停
  seats\  brains\  logs\
  wt\<项目键>\<工单>\                # worktree
```

### 4.2 事件信封

```json
{
  "v": 1,
  "seq": 1042,
  "id": "01JF8Q6Z3H4K9W2M7N5P0R1S2T",
  "ts": "2026-12-07T21:03:11.123+08:00",
  "type": "task.dispatched",
  "mission": "M-0001",
  "branch": "B-01",
  "actor": {"kind": "kernel"},
  "causation": "01JF8Q6Y...",
  "payload": {}
}
```

`v` 是信封格式版本，信封本身变化时加一，读取方必须兼容所有旧版本。`actor.kind`：`user`（附入口）、`brain`（附厂商、会话、席位）、`worker`（附工单）、`kernel`。`ts` 只用于记录和显示，调度不读它（ADR-08）。

### 4.3 事件类型目录

| 领域 | 事件 |
|---|---|
| 任务 | `mission.created` `mission.updated` `mission.activated` `mission.paused` `mission.completed` `mission.reopened` `mission.abandoned`（旧日志重放） |
| 席位 / 分支 | `seat.claimed` `seat.released` `seat.transferred` `branch.created` `branch.completed` `branch.reopened` `branch.handed_over` `relay.forwarded` |
| 工单 | `task.submitted` `task.rejected` `task.queued` `task.ready` `task.deferred` `task.dispatched` `task.accepted` `task.started` `task.delivered` `task.progress` `task.reported` `task.checks_completed` `task.verified` `task.failed` `task.blocked` `task.answered` `task.steered` `task.interrupted` `task.cancelled` `task.cost_attributed` `task.rework_flagged` |
| 评审 / 集成 | `review.requested` `review.completed` `integration.requested` `integration.merged` `integration.conflict` |
| 作业 | `job.started` `job.finished` `job.reattached` |
| 决策 / 审批 | `decision.recorded` `decision.superseded` `approval.requested` `approval.resolved` `proposal.made` `user.utterance` `tool_permission.deferred` `tool_permission.notified` `tool_permission.reuse_granted` `tool_permission.reused` |
| 额度 | `quota.snapshot` `vendor.paused` `vendor.resumed` |
| 群聊 | `chat.thread_created` `chat.thread_renamed` `chat.thread_hidden` `chat.message` `chat.delivered` `chat.progress` `chat.revealed` `brain.configured` `brain.session_started` `brain.wake_moved` `brain.turn_usage` `brain.turn_stopped` |
| 系统 | `kernel.started` `kernel.recovered` `timer.fired` `command.rejected` `config.changed` `notify.sent` `plan.updated` `plan.modified_outside` `knowledge.written` `mission.doc_written` `scoreboard.item_added` `scoreboard.item_updated` `scoreboard.item_removed` `unattended.planned` `unattended.started` `unattended.budget_changed` `unattended.deferred` `unattended.draft_dropped` `unattended.ended` `presence.set` |

负载：信封里的 `payload` 仍是普通 JSON 对象（旧日志照常可读）；reducer 用到的事件类型在 `schemas/payloads.py` 有专门的模型（登记表 `PAYLOAD_TYPES`），reducer 入口校验。任务编号、分支编号放在信封的 `mission` / `branch` 里，负载内嵌的文档（工单规格、任务说明、决策记录）自带的编号必须与信封一致。M1 暂未类型化（通用 JSON 负载，reducer 不处理）：`kernel.started`、`kernel.recovered`、`timer.fired`、`config.changed`、`notify.sent`、`plan.modified_outside`。M3 起 `plan.updated`（`branch`、`text` 的 SHA-256）和 `knowledge.written`（`title`、`body`、`author`、`source_task`、`source_decision`）有类型。`proposal.made` 负载包含 `text`、可选 `task` 和 `decision`，引用若存在必须属于该任务。`user.utterance` 保留 `harness`、`session_key` 和原样 `text`，actor 记为该 harness 入口的用户。两类事件只追加记录。

M3 对已有负载的可选扩充（旧日志照常可读）：`task.accepted.steers_delivered`（这个回合带走了几条排队的转向，默认 0）、`approval.requested.mission_update`（批准时一并应用的新任务说明，默认空）。快照版本升到 6（工单加 `pending_steers`，审批加 `mission_update`）；旧快照会被丢弃并从日志重放。第八轮新增的 `quota.snapshot.read_at`、`approval.requested.requirements_sha256`、`approval.resolved.utterance_seq` 均为可选，旧快照的新增字段使用默认值。

WP4.5 起 `chat.*` 有类型：`chat.message`（`id`、`author`、`text`、`mentions`、`both`、`attachments`、`round`、`kind`、`sealed`、`report`、`queued_for`、`to`）、`chat.progress`（`round`、`author`、`text`）、`chat.delivered`（`member`、`upto_seq`、`uncertain`）、`chat.revealed`（`round`）。快照版本升到 7（`KernelState.chat`）；旧快照会被丢弃并从日志重放。

WP4.4 起 `brain.configured`（`member`、`model` 别名、`effort`；actor 必须是用户）和 `brain.session_started`（`member`、`session_id`、`model`、`effort`；actor 必须是内核）有类型，状态在 `ChatState.brains`（选择、会话 id、会话实际用的模型和强度）。快照版本升到 8；旧快照会被丢弃并从日志重放。

T-038 起 `brain.wake_moved`（`member`、`cursors`：任务 → 最后唤醒到的事件 seq；actor 必须是内核，任务必须存在、seq 必须在本事件之前）有类型，状态在 `BrainRecord.wake_cursors`。`chat.message` 的规则扩充：内核可以为大脑写占位回答（见 3.12），插话的序号记进 `ChatRound.interjections`，还有插话没递送时大脑自己的回答被拒；`brain.session_started` 换了会话 id 时把旧会话以群聊身份持有的席位转给新会话。快照版本升到 9；旧快照会被丢弃并从日志重放。

T-042（第一部分）起 `approval.requested` 新增 `mission_proposal` 类型（PRJ-02a），`mission` 可为空，附 `proposed_mission`（无 `id` 的任务规格）和 `budget_warnings`；`approval.resolved` 新增 `resolution_mode`（`activate` | `pause_and_activate` | `draft`）。快照版本升到 10；旧快照会被丢弃并从日志重放。

T-042（第三部分）起新增 `chat.thread_created` 事件（CHT-11），`chat.*`、`brain.session_started`、`brain.wake_moved` 负载新增可选 `thread`（默认 `thread-1`），对话按 `thread` 隔离回合、游标与大脑会话；`approval.requested` 新增 `seat_transfer` 类型（CHT-12）。快照版本升到 11；旧快照会被丢弃并从日志重放。

T-042（第四部分）起新增 `mission.reopened`、`branch.completed`、`branch.reopened` 事件（PRJ-05、PRJ-08），取消任务与分支的「放弃」状态（旧日志 `mission.abandoned` 重放为 `completed`）。快照版本升到 12；旧快照会被丢弃并从日志重放。

T-043 起新增 `InterruptReason.REPO_NOT_READY`（仓库未初始化或无提交时中断，不触发自动重试）与 `ApprovalKind.REPO_INIT`（`repo_init` 审批及 `POST /missions/{id}/repo-init`），并在 `RoutingHint` 新增可选 `max_tier`（档位上限，旧日志按无上限重放）。快照版本升到 13；旧快照会被丢弃并从日志重放。

T-044（第一部分）起新增 `chat.thread_renamed`（`thread`、`title`）和 `chat.thread_hidden`（`thread`）事件（CHT-11）：只有用户能写；删除对话即隐藏，消息仍留在日志里，隐藏后的对话不再列出、不再接收用户消息。有大脑会话持着任务席位的对话、有大脑正在回答的对话不能隐藏（理由和下一步写在拒绝里）。状态在 `ChatThreadRecord.hidden`，快照版本升到 14；旧快照会被丢弃并从日志重放，旧日志里没有这两个事件，重放不受影响。接口：`POST /api/v1/chat/threads/{id}:rename`、`:hide`、`:suggest_title`（用当前可用的那家的最低档模型起一个短名，只调用一次，失败时保留原名）；`GET /api/v1/chat/threads` 只列未删除的对话，并带 `commanding`（这个对话在当总指挥的任务）和 `seat_member`（持席位的大脑）。

T-080 起：用户允许过的工具调用可以免问重复一次。用户允许卡片后写 `tool_permission.reuse_granted`，带到期时刻 `until`，默认 30 分钟，配置项是 `chat.permissions.reuse_minutes`；之后同一大脑、同一对话、同一工具、去掉首尾空白后命令文本相同的调用直接放行，并写 `tool_permission.reused`；只放行一次，到期作废。`ApprovalState` 加 `reuse_until`、`reused`，STATE_VERSION 37。`seat_transfer` 的 `to` 可以不填，表示转给调用者自己（托管大脑登记为 `chat` 身份）；`hosted_brain_thread` 按会话 id 认对话，不看 entry。

T-044（第五部分）起新增 `brain.turn_usage`（`member`、`thread`、`round`、`input_tokens`、`cached_tokens`、`output_tokens`、`missions`、`at`，T-046 起另有可选的 `purpose`：`chat`（默认）或 `title`；actor 必须是内核；旧日志没有这个字段，按 `chat` 读，重放不变，状态形状不变所以 STATE_VERSION 不升），大脑每完成一个回合（含起名的一次性调用）按驱动报告的 token 写一条；驱动没报告就不写，不编数字。它不改变状态。`GET /api/v1/usage?mission=&range=1d|3d|week|all` 由 `kernel/usage.py` 从日志里的 `task.cost_attributed` 与 `brain.turn_usage` 聚合；换算成周额度百分比用当前的 token→周额度系数，样本不足时百分比为空（界面标"未统计"）。用量页把 `purpose=title` 的消耗单列为"起名"一段，与"群聊"分开。起名用的是裸会话（`SessionSpec.bare`）：无工具、无 MCP 服务器、空的临时工作目录、自己的系统提示，驱动不得把内核的 MCP 服务器交给它。agy 的 `outputTokens` 已含思考 token（`totalTokens` = 输入 + 输出），所以不再另加 `thoughtTokens`。

T-044（第四、六部分）起 `TaskRecord.effort` 记录最近一次派出的思考档（来自 `task.dispatched`），快照版本升到 15；`GET /api/v1/status` 的工单摘要带 `effort`、`pin_vendor`、`min_tier` 和 `reason`（最新原因：结束、暂缓、被中断或在等回答的原因），`?scope=all` 列出所有任务的工单、审批和作业（控制台的任务栏自己筛选）。任务生命周期命令（`:activate`、`:pause`、`:complete`、`:reopen`）可带 `expected_status`（调用方看到的状态）：内核在写事件前核对，不符就拒绝（`stale_state`，写一条 `command.rejected`，原因里说明是谁把任务改成了什么），不写生命周期事件；不带则不核对。控制台总是带；CLI 用 `--expect`。

T-048 起新增项目自主档位（`KernelState.autonomy`：`auto` 默认或 `ask`；事件 `project.autonomy_set`，用户可写，T-061 起大脑会话也可写（工具说明要求只在用户明确要求时改）；快照版本升到 16）。在 `auto` 档下：`mission_propose` 在无预算告警且无其他进行中任务时直接创建并激活任务，且将指挥席位交给提议大脑；总指挥可使用 `mission_activate`、`mission_pause`、`mission_complete`、`mission_reopen` 直接操作任务生命周期。在 `ask` 档下：`mission_propose` 与上述四个生命周期工具均发起审批（`mission_lifecycle` 审批类型）由用户批准后执行。`GET /api/v1/status` 返回当前 `autonomy`，`GET/PUT /api/v1/project/autonomy` 读写该设置。分支对用户和大脑隐藏，内核保留默认分支（`B-01`）。

**T-047（内核小修，快照版本升到 16）**

- **编号由内核分配**：`POST /tasks`、`:dispatch_batch`、MCP `task_dispatch` / `task_dispatch_batch`、CLI 的工单可以不填 `id` 和 `branch`（入口模型 `TaskSubmission`；事件里的 `TaskSpec` 仍是完整的）。命令层在写 `task.submitted` 之前分配：`id` = 比所有已有工单（含已取消、已结束）都大的下一个 `T-NNNN`（至少 4 位，批量里依次分配，与内核自己建的评审/修复工单共用 `next_task_id`，撞号时重新分配），`branch` = 该任务创建时的第一条分支（通常是 `B-01`，任务没有分支时保持 `B-01` 让 reducer 报通常的错误）。填了且重复仍然拒绝，建议里写"不填 id 由内核分配"。旧日志无损重放。
- **提交返回带状态**：`POST /tasks` 返回 `TaskReceipt`（`Receipt` 加 `task`、`status`、`deferred_reason`、`vendor`、`model`），批量每项的 `outcome` 同样。调度器是异步的，所以 API 在返回前最多等约 0.2 秒让调度器先表态（状态还在 `submitted/queued/ready` 且没有延后原因时才等）；等不到就如实返回当时的状态。MCP 的批量结果文本里每行带上状态、延后原因或执行者。
- **额度不足换备选**：没有 `pin_vendor` 的工单，调度器按 `routing.yaml` 的 `roles.<角色>.fallback` 顺序尝试备选（同一厂商只试一次）；备选条目只决定**厂商**，模型和思考档在该厂商的阶梯上按与主执行者同一条"相对位置"规则选取：起始档（`start_rung`）→ 不低于 `min_tier` → 不高于 `max_tier`，`low/mid/high` 分别对应该阶梯的最低 / 中间 / 最高一档。换了厂商时派单原因写"主执行者 X 不能接（原因）；改用备选 Y"。全部候选都不行才 `task.deferred`，原因逐个写明；有 `pin_vendor` 的工单不换厂商。评审沿用原有的评审候选规则。
- **重试默认不升档，升档由总指挥要求（RTE-03，2026-12-10 用户决定，T-072，快照版本升到 34）**：旧做法是每失败一次起点自动上移一档，但失败常与模型能力无关（范围、环境、说明不清），且总指挥会对用户说"内核会升一档"而实际没升。现在 `TaskRecord.escalations` 记总指挥要求过几档，`kernel/scheduler.py` 的纯函数 `escalated_rung(start, escalations, top)` 在起始档上叠加；`failures` 只剩统计。内核自动重试（卡住、崩溃、瞬时错误）不带 `escalate`，用原来的档位。`task_retry` / `POST /tasks/{id}:retry` / `orchestra task retry --escalate` 的 `escalate=true` 写进 `task.ready` 的 `escalate`，reducer 计一档；`max_tier` 参数改写工单 `routing.max_tier`，要突破旧上限时给出（不得低于 `min_tier`）。升档仍受 `max_tier`、brain_guard 和阶梯最高档限制。重试的返回 `RetryReceipt` 多 `next_route`（`describe_next_route` 按主路由算出下一次预计用的厂商、模型、档位和原因；要求升档却没升时写"Not escalated: ..."和原因）与 `escalated`；配额与备选执行者在真正派发时才定，所以是"预计"。升级过的派单，`task.dispatched` 的 `reason` 含 `escalated_by_commander`。旧日志里的 `task.dispatched` 已记下当时的模型，回放不重算，原样加载。
- **保护大脑额度（RTE-05）**：角色为 `execute` / `research` 的 claude 工单，阶梯封顶在 opus 之下（`brain_guard_cap`，起始档与升级都不越过），派单原因里含 `brain_guard`。只有工单的 `min_tier` 明确要求到 opus 那一档时才放开；`plan`、`review` 角色和其他厂商的阶梯不受影响。`routing.yaml` 的阶梯本身不变。
- **批准提议后席位交给提议者**：`approval.requested`（`mission_proposal`）把提议的大脑会话记在 `ApprovalState.proposer`。以 `activate` / `pause_and_activate` 批准时，`resolve_approval` 在激活之后用现有的 `seat.transferred`（`SeatTransferred.approval` 指向该审批）把新任务的席位交给它（托管的群聊大脑用 `chat` 入口；原生会话仍需 `seat_claim` 一次取回令牌，因为令牌不由内核保存）；`draft` 不交席位。托管大脑的第一次唤醒包含这条 `seat.transferred`，行文为"你的提议已批准 (A-xxxx), 你现在是 M-xxxx 的总指挥, 席位已交给你"，且它本身就够唤醒。
- **延后要叫醒总指挥**：`task.deferred` 进入 `WAKE_TYPES`。`TaskDeferred.repeat` 由调度器在"与该工单上一次延后的原因相同"（`TaskRecord.last_deferred_reason`，被 ready/dispatch 清除的 `deferred_reason` 之外另存）时设为真；`repeat` 的延后不再算相关事件，不唤醒也不进待办摘要。第一次和原因变化时唤醒。
- **结束任务**（`mission.completed`）：纯函数 `mission_completion_impact(state, mission)`（`kernel/reducers/missions.py`）返回三份名单，预览和真正的 reducer、命令层都用它：`blocking`（在主管线里：dispatched、accepted、running、reported、verifying，以及已验证但合并请求未完成的工单）——有就拒绝，原因列出编号；`withdrawn`（其余未结束的工单：submitted、queued、waiting_deps、ready（含因额度延后的）、paused_quota、interrupted、blocked）——reducer 在同一个事件里置为 `cancelled`，原因"任务即将完成，工单撤回"，不另写事件；`closed_approvals`（本任务的工作所挂的待决审批，除指挥权转移、仓库初始化、任务提议外）——同一事件里置为 `rejected`，`closed_reason`="任务即将标记为完成，此工单不再派出"（不是对请求本身的评判；被拒审批的工单本来就在 `withdrawn` 里，没有别的副作用）。未完成的分支随之完成并标记 `closed_with_mission`；`mission.reopened` 只把带这个标记的分支改回进行中，用户或大脑自己完成的分支保持完成，工单保持已撤回（可以重试或重新派）。旧日志里结束任务前一定没有未结束的工单和分支，所以重放结果不变。事件的 `withdrawn`、`closed_approvals` 记录名单，`:complete` 返回 `CompletionReceipt`（带这两份名单），托管总指挥的唤醒行里也列出。调度器只处理活跃任务，`task.dispatched` 的 reducer 在任务不活跃时拒绝，所以不会派出已结束任务的工单。撤回不需要额外清理：普通取消也只停掉进行中的 effect（未开始的工单没有 worktree，打断过的工单的 worktree 与普通取消一样保留供查看）。
- **结束前预览与确认**：`GET /missions/{id}/completion-preview` 返回 `CompletionPreview`（`blocking`、`withdrawn`、`closed_approvals`，带标题、状态和审批问题），只读，任何已认证的调用者都可读；客户端 `completion_preview()`，CLI `orchestra mission complete --preview`。`:complete` 可带 `expected_impact`（调用者看到的 `withdrawn_tasks` 和 `closed_approvals`）：与当前不一致就以 `stale_state` 拒绝，原因里写最新的名单；不带则照常。大脑工具和控制台的确认对话框不在本包（T-048 管任务工具；控制台的完成按钮将移除）。
- **页面文字可选中复制**：控制台没有 `user-select: none`（只有可折叠的笔记标题有）。选不上的原因是：状态每次变化都会整块重绘面板（`replaceChildren` / `clear`），重绘会丢掉选区；任务卡片和任务行点击会折叠/切换，拖选结束时的 `click` 也会触发。现在 `selectionActive()`（`js/util.js`）为真时，`render` 和聊天重绘推迟到选区释放（`selectionchange`）再补画，卡片和任务行的点击在有选中文字时忽略。输入框里的选区不算。

**T-049（任务生命周期精简，快照版本升到 17）**

- **两种状态**：新命令只会让任务处于 `active` 或 `completed`。没有草稿：自主档下 `mission_propose` 直接创建并激活，询问档下提议是审批卡片，批准即创建并激活。`resolution_mode` 的 `draft`、`pause_and_activate` 在请求里被命令层拒绝（原因写明任务不再有草稿、不再为新任务暂停旧任务）；payload 的 `Literal` 和 reducer 照旧接受它们，所以旧日志照常重放。没有暂停：删除 `mission_pause` 大脑工具、`POST /missions/{id}:pause`、client 与 CLI 的 `pause`、控制台的暂停按钮；用户想停时由总指挥停止派单或撤回排队的工单（提示词写明）。`mission.paused` 事件、`paused` / `draft` 状态和 `MissionStatus` 枚举保留给重放；视图和控制台对这两种旧任务显示"未进行"，可用 `mission_activate`（工具、`:activate`、CLI 保留，仅用于这种情况）重新激活。旧的"暂停任务"审批若还待决，批准时被拒绝并提示拒绝它。`mission.reopened` 的 payload 新增 `activate`（默认假，旧日志重放为 `paused`）：命令写 `activate=true`，重新打开的任务直接进行中。
- **多个任务并行**：删除"同一时间只有一个进行中任务"的激活检查，也删除批准提议时先暂停旧任务的逻辑和 `decisions.py` 里"已有进行中任务时必须选 `pause_and_activate` 或 `draft`"的检查。`MissionState.activated_seq`（`mission.activated` / 带 `activate` 的 `mission.reopened` 时记事件序号）让 `KernelState.active_missions` 按激活顺序排列；`KernelState.default_mission` 只有一个进行中任务时返回它，否则 `None`（取代 `active_mission`）。凡"不写任务编号就用当前任务"的地方（`GET /status`、`POST /utterances`，以及 CLI、MCP 经它们走的路径）：只有一个进行中任务时照旧，有多个时以 409 `ambiguous_mission` 拒绝，原因列出所有进行中的任务并建议写明 `mission`（`commands.resolve_mission`）；`POST /utterances` 在没写任务时先看这个会话自己指挥的任务（钩子记录用户原话时不会无故失败），`GET /status?scope=all`（控制台用）不受影响。`StatusView.active_mission` 改为 `active_missions`（按激活顺序的列表）：对外只列出事实，不再暗示"当前任务"；`ApprovalSummary` 的 `active_mission_id/title`（只服务"暂停当前任务"那张卡片）删除；`client`、控制台、`mission_status` 文本同步。
- **调度器的公平规则**（`scheduler.fair_pick`，纯函数）：额度（含红线）、全局并发上限和各厂商并发上限在所有进行中任务之间共享，调度器逐张查看待派工单，每一步从"还有待派工单的任务"里选**正在运行或本轮已派出的工单数最少**的那个，数量相同时选先激活的；被选中任务的队首工单按提交顺序处理（派出、延后或进审批，每张只看一次）。因此空位总是轮流给各任务：两个空位、两个任务都没有工单在跑，各得一个；一个任务排了很多工单也饿不死另一个任务。某任务队首的工单被延后（额度、依赖、评审等）不挡后面的任务。每个任务的需求规格摘要（工程型任务的评审门槛）按任务各自计算。
- **一个对话只指挥一个任务**：`identity.conversation_of`——托管的聊天大脑按所在 thread 算，其他会话按（厂商，会话编号）算；`seat_conflict(state, mission, holder)` 找出该对话已在指挥的另一个进行中任务（已完成的不算，对同一任务重新领取不算）。命令层在 `seat_claim`、`seat_transfer`（含用户在控制台转入）、批准指挥权转移审批之前把关，拒绝（`conflict`）并写"本对话已在指挥 M-xxxx，先结束它或交出指挥权"。这条检查在命令层而不在 reducer：旧日志里同一会话可能握有多个席位，重放不能失败。新建任务（自主档直接创建，或询问档批准后）：提议者的对话没有在指挥其他进行中任务时，新任务归它（自主档用 `seat_claim`，询问档用 `seat.transferred`）；已在指挥时新任务建成"无总指挥"，不报错。`MissionProposalResponse.note` 与 MCP 返回写"已建好 M-xxxx，现在没有总指挥；新开一个对话说'接手 M-xxxx'即可"；询问档下批准没有返回值，所以 `mission.created` 记下提议者（`MissionCreated.proposer`），提议者所在的托管大脑被唤醒时这条事件作为一行带进去（`brain_wake.plan_wake` 的 `is_unclaimed_proposal`）。聊天里每条消息的 `mission` 取这个 thread 所指挥的任务（`identity.thread_mission`），没有指挥任何任务时为空；谁来回答（`resolve_recipients`）也只看这个 thread 的总指挥。自主档下提议直接创建的条件只剩"没有预算告警"。
- **结束任务**：新增只读大脑工具 `mission_completion_preview`（返回阻止结束的工单、将撤回的工单、将关闭的审批，以及可原样传给 `mission_complete` 的 `expected_impact`）。大脑调用 `mission_complete` 必须带 `expected_impact`，没带时内核拒绝（`stale_state`），原因里写当前影响并要求"先告诉用户，同意后带上 expected_impact 再调用"；用户（控制台、CLI）不受这条约束。总指挥且自主档：带 `expected_impact` 直接结束（T-047 的核对照常）；总指挥在询问档，或任何非总指挥的大脑：创建 `mission_lifecycle` 审批卡片，问题里列出影响，`MissionLifecycleProposal.expected_impact` 存下批准时的影响（创建卡片时先核对大脑给的 `expected_impact` 与当前一致）。用户批准时 `resolve_approval` 在写入批准之前重新计算当前影响：与存下的不一致就以 `stale_state` 拒绝这次批准（写 `command.rejected`，原因写最新影响并建议拒绝这张卡片让总指挥重新发起），卡片保持待决，审批本身没有被写成已批准，任务不会在用户没看到的情况下结束；能不能结束（有进行中的工单）也在批准之前检查。CLI `orchestra mission complete`（含 `--preview`）保留作兜底。
- **工单全部结束时唤醒总指挥**：纯函数 `missions.work_just_finished(before, after, mission)` 为真，当且仅当该任务进行中、`before` 里有未终结的工单、`after` 里没有；未终结沿用 T-047 的规则（`NON_TERMINAL` 加"已验证但合并请求未完成"，即 verified 且无待合并、failed、cancelled 才算终结）。`EffectRunner` 在每个事件之后拿前后两个状态判断，为真且该任务有总指挥（有席位）时写一条 `mission.work_finished`（`KernelActor`，一个独立的命令和事件，不改状态），它是普通的唤醒类事件（`ORDINARY_TYPES`，计入 `WAKE_TYPES`），唤醒行写"M-xxxx 的工单全部结束，检查结果后问用户是否标记完成"。只在"从有未终结工单变成没有"的那一刻写一次；之后再派新工单、再次全部结束，再写一次；无总指挥时不写。内核重启后第一个事件没有"之前"的状态，那一次不判断。
- **控制台**：任务卡片只显示状态、总指挥和"跳到对话"；没有总指挥的进行中任务显示"无总指挥"，没有"跳到对话"；已完成的任务不显示总指挥一行。完成、暂停、激活、重新打开按钮和它们的加锁、确认逻辑删除（模型和 CLI 负责生命周期）。聊天界面里的"总指挥"（输入框默认收件人）取当前对话里持有席位的大脑。任务提议卡片不再有"暂停当前任务并激活新任务"和"只创建为草稿"两个选项。
- **旧日志无损重放**：reducer 照常处理 `mission.paused`、草稿状态、`pause_and_activate` / `draft` 的 `ApprovalResolved`；`mission.activated` 不再检查是否已有进行中任务（旧日志里本来就至多一个）；`MissionCreated.proposer`、`MissionReopened.activate`、`MissionLifecycleProposal.expected_impact`、`MissionState.activated_seq` 都有默认值。重放测试覆盖含 paused、draft、`pause_and_activate`、`draft` 的旧日志。

T-050 起的契约变化：

- **停止按钮**：新增事件 `brain.turn_stopped`（`thread`、`members`，成员是正在该对话里回答的大脑；一次停止只写一条事件，不论停几个；只有用户能写；不改变状态）。接口 `POST /api/v1/chat/threads/{id}:stop`（可带 `{"members": [...]}`，不带则停该对话里所有正在回答的大脑；没有人在回答时什么都不写，返回 `stopped: []`），client 方法 `stop_turns(thread, members)`。大脑托管（`BrainHost.stop_turns`）先写事件，再通知正在读这一轮的循环：循环调用驱动的 `interrupt` 并结束这一轮。Claude 驱动先发中断请求，不响应时结束进程树；agy 驱动发 `session/cancel`，宽限时间内没有结束就结束进程树，下一次 `send` 重新拉起进程并 `session/load`。这一轮已经写出的进度和笔记照常写入聊天，答复文字是它最后写的那段加 `(已停止)`；会话保留，下一条消息接着上下文继续；已派出的工单不受影响。停止后排队的消息和唤醒照常处理。
- **大脑会话的说明版本**：`BrainSessionStarted.instructions`（可选，旧日志没有）和 `BrainSessionRecord.session_instructions` 记录会话开始时 `INSTRUCTIONS`、commander `SKILL.md` 与全部工具定义的哈希（`kernel/brain_version.py`）。续用会话前比较：版本不同（旧数据没有版本，也算不同）就不 resume，开新会话，第一轮提示前加"系统说明已更新，先用 mission_status 了解当前状态。"，聊天里写一条系统报告；旧会话持有的席位由 reducer 随新会话转移（同 T-044）。`STATE_VERSION` 升到 18。
- **工具 schema 不用 `$ref`**：`compact_schema` 把 `$defs` 内联展开（`routing.pin_vendor` / `max_tier` 等嵌套字段直接可见），agy 把每个工具的 schema 写成 JSON 文件让模型读取，模型看不到 `$ref` 后面的字段。
- **提议不再指定总指挥**：`MissionProposalSpec.commander` 可选且被忽略（旧日志仍带这个字段，照常重放）；总指挥由提议者按 T-049 的席位规则担任。`ApprovalSummary.proposer_commands`（只对 `mission_proposal`）由内核按当前状态判断：提议者所在对话没有在指挥其他任务为真，控制台提议卡片据此显示"建好后由提议者担任"或"无（建好后在新对话里接手）"。
- **结束任务的流程**：总指挥在自主档时先在聊天里给用户看影响、问一次，同意后调用 `mission_complete`；非总指挥或询问档不在聊天里先确认，直接调用 `mission_complete` 发审批卡片，再告诉用户"已发审批, 在右上角批准即可"。工单全部结束的唤醒（`mission.work_finished`）只让总指挥汇报结果，不再问是否标记完成；用户说"新建任务"时总指挥调用 `mission_propose`，不当作工单。
- **控制台**：桌面窗口以 `text_select=True` 创建（pywebview 默认不能选中文字）；`mission.completed` 里 `closed_approvals` 与 `approval.*` 事件使待审批列表立即去掉对应项并重读状态；"发给"在开始页选好的成员带到新建的对话里；大脑回复期间"发送"按钮变成"停止"。


T-051 起的契约变化（快照版本升到 19）：

- **计分板（T-052）**：每个任务（mission）可有一份进度清单，条目 `id`（内核分配，`s1`、`s2` 递增，删除后不复用）、`title`（1–120 字符）、`done`、可选 `note`（≤200），整体最多 50 条。事件 `scoreboard.item_added` / `item_updated`（标题、备注、勾选三者择一；备注传空串即清除）/ `item_removed`，只有总指挥（席位持有者）、用户和内核能写；状态在 `MissionState.scoreboard` 与 `scoreboard_counter`，快照版本升到 20。接口 `POST /api/v1/missions/{id}/scoreboard`（`ScoreboardBody`，`op` 带 `add` / `update` / `remove`，回 `ScoreboardReceipt` 含条目编号）；读取走 `GET /status` 里每个任务的 `scoreboard`（`items`、`done_count`、`total`）。MCP 只加一个工具 `scoreboard`（工具定义总长仍在上限内）。
- **无人值守运行（T-054a）**：项目至多有一条 `KernelState.unattended` 记录：`status`（`planned` / `active` / `ended`）、`approval`（夜间计划审批卡片）、`tickets`（工单 id）、`budget_pct`（0–50，默认 20）、`ends_at`（带时区的时间）；结束后的记录保留到下一次计划把它换掉。事件 `unattended.planned`（`approval`、`tickets`、`budget_pct`、`ends_at`）、`unattended.started`（`approval`）、`unattended.ended`（`approval`、`reason`：`expired` 或 `requested`），都不属于任何任务或分支。总指挥或用户可以提计划、开跑、提前结束；`expired` 只有内核能写，且只对 `active` 的运行。**计划**是两条命令各写一个事件（与"批准后接着执行"的审批同一个写法）：先 `approval.requested{kind: night_plan}`（卡片正文列出工单、预算、结束时间；项目级，没有任务），再 `unattended.planned`；两条在写第一条之前就都用 `check` 验过，所以不会留下没有计划的卡片。用户（控制台或 CLI）批准卡片后计划仍是 `planned`，总指挥用 `op=start` 开跑：卡片没批准、状态不是 `planned`、或 `ends_at` 已过，都拒绝并写明原因和下一步。用户拒绝卡片，运行记录清空。重提计划时，上一个还没开跑的计划的卡片由内核关闭（`closed_reason`）；`active` 时提交新计划一律拒绝。提前结束一个没开跑的计划，也会关闭它的卡片。开跑后 `EffectRunner` 为 `ends_at` 登记定时器（`unattended-end:<审批号>`），`timer.fired` 之后写 `unattended.ended{reason: expired}`（因果指向该 `timer.fired`）；提前结束时取消定时器，内核重启时 `plan_recovery` 为 `active` 的运行重新登记。状态在 `KernelState.unattended`，快照版本升到 21。接口 `POST /api/v1/project/unattended`（`UnattendedBody`，`op` 带 `plan` / `start` / `end`，回 `UnattendedReceipt` 含审批号与当前状态；用户和总指挥都可调用，批准卡片仍只有用户能做）；读取走 `GET /status` 的 `unattended`（`status`、`approved`、`tickets`、`ticket_count`、`budget_pct`、`ends_at`，T-056b 起另有 `deferred`（搁置清单，每条 `at`、`kind`、`task`、`subject`、`reason`，与 `UnattendedRun.deferred` 一致）与 `end_reason`（`unattended.ended` 的 `reason`，未结束为 null；`UnattendedRun.end_reason` 由 reducer 记录，快照版本升到 24））。MCP 只加一个工具 `unattended`（工具定义总长 20,234，上限 20,460）。
- **无人值守预算（T-054b，快照版本升到 22）**：运行 `active` 时，调度派发前检查工单所在额度池：`运行开始以来该池的周额度消耗 + 本单预计消耗 > budget_pct` 则这张工单本轮不派发，写一条 `task.deferred`（原因写明预算、已用、预计和下一步），工单仍在待办，不算失败；同一轮里已经排定、尚未落盘的派发也计入。消耗按 `spent_weekly_pct` 同一口径（已派发的工单用 `task.cost_attributed` 的归因，没有归因就用 `routing.yaml` 的预估），由 `kernel/redlines.py` 的纯函数 `unattended_budget_block` 判断，不读时钟。"开始以来"靠起点：`unattended.started.baseline`（各池此刻已被工单用掉的周额度百分比，旧日志没有，按空读）存进 `UnattendedRun.baseline`，消耗 = 当前该池的合计 - 起点。预算**不能动用余量**：`quota.block_reason` 的余量与刹车检查照旧先行，预算只会更严。运行不是 `active`（未开始、计划中、已结束）时预算不生效。**改预算**（T-059 起不再有单独的审批卡片，见下一条）：`POST /project/unattended` 的 `op=budget`（`budget_pct` 0–50、`reason`）；只改这一次运行（`UnattendedRun.budget_pct`），不改 `config.yaml` 与默认值；运行为 `planned` 或 `active` 才可改，`ended` 拒绝（写明原因与下一步），与现值相同也拒绝。事件 `unattended.budget_changed{approval, previous_pct, budget_pct, at, reason}`，事件信封记录谁（actor）。**旧日志**：T-054b 到 T-058 期间写的 `requested_by`（`user` | `commander`）、`card` 字段，以及 `approval.requested{kind: night_budget}` 卡片，仍按原规则重放（`ApprovalKind.NIGHT_BUDGET`、`NightBudgetProposal`、`ApprovalState.night_budget` 保留；用户批准一张遗留的待答卡片，`resolve_approval` 仍照旧写出修改），新命令不再产生它们。
- **无人值守搁置与早报（T-055，快照版本升到 23）**：运行 `active` 时，需要用户拍板的事一律搁置到早上，不弹卡片、不派发，也不算失败。搁置有三类，都记为 `unattended.deferred{approval, kind, at, task, subject, reason}`（项目级事件，只有内核写，且只在运行 `active` 时；`at` 由写入方用注入时钟记在载荷里，reducer 不读时钟），并存进 `UnattendedRun.deferred`：`needs_approval`（派发需要 L3 确认，即 `declared_redline` 与 `quota_redline` 的红线；调度器不再写 `approval.requested`，工单留在待办，`subject` 是审批类型）、`unplanned_approval`（`POST /missions/{id}/approvals` 的请求，其工单不在批准计划的 `tickets` 里或没有工单；命令层写 `unattended.deferred` 代替卡片，接口回 202 `ApprovalDeferred{receipt, deferred, note}`，客户端 `request_approval` 返回 `ApprovalCreated | ApprovalDeferred`；T-059 起所有来源都在命令层的同一个入口 `Commands._ask_user` 判断，见下一条）、`budget`（T-054b 已停派的工单，只记入清单，不重复计算）。同一工单、同一类、同一 `subject` 在一次运行里只记一次；运行结束后红线照常弹卡片。调度函数 `schedule(..., now=)` 多一个注入的时间参数，只用来填 `at`。**结束**：`unattended.ended` 的 `reason` 增加 `budget_exhausted`（调度已无可排的，没有在跑的计划内工单，且剩下的都在待办并被预算挡住）和 `plan_complete`（计划内每张工单都有结局：verified / failed / cancelled / rejected），只有内核能写（与 `expired` 同），由 `EffectRunner` 在调度器无事可排时用纯函数 `run_end_reason` 判断并写入；载荷另有 `spent`（各池自开跑以来的周额度消耗，结束时算，旧日志为空）与 `started`（`false` 表示计划在开跑前撤回，旧日志默认 `true`）。**早报**：`unattended.ended` 提交后，`ChatReporter` 把它当作报告源（与任务验证、审批同一条路径），用纯函数 `kernel/morning_report.py` 的 `morning_report` 组装中文文本发进项目聊天（`chat.report`，不调模型）：结束原因、完成的工单（计划内 verified）、失败的工单（含原因）、搁置事项（每条一行，含时间与原因）、额度消耗、仍待审批的卡片数；没有完成、失败、搁置时写"无事项"。`chat.reported` 里的 `source_seq` 保证每个结束事件只发一次，重放与重启不重发（`catch_up` 补发崩溃漏掉的）。总指挥在运行期间失去会话时，搁置规则与早报都由内核执行，不依赖总指挥（MOD-05 不另做降级）。
- **合并到主线（T-069，UC-08，快照版本升到 32）**：红线"合并到 main"在用户批准后可以执行，且只能这样执行。（1）**审批写明合并谁**：`ApprovalRequested.merge_mission` / `ApprovalState.merge_mission` 是要并入主线的任务（其集成分支 `orchestra/<M>/integration`）；命令层 `Commands._check_merge_target` 要求新的 `merge_main` 请求带它（旧日志里没有的照常回放），MCP 的 `approval_request` 多一个 `merge_mission` 参数。（2）**入口**：`integration_request` 加参数 `approval_id`（`POST /integrations` 的 `IntegrationBody` 二选一：`task` 或 `approval`），回 `MainlineMergeReceipt`；总指挥（任务席位持有者）或用户才能调用。（3）**一次批准一次合并**：`ApprovalState.merge_status`（`none` / `requested` / `merged`）。`mainline.merge_requested` 先写（reducer 只接受已批准、写明了任务、未用过的审批；重复请求同一个未完成的合并允许，因为合并已含内容时无改动）；之后在项目目录执行合并；成功写 `mainline.merged{approval, mission, branch, mainline, commit, fast_forward, already_merged}`，审批变 `merged`，再请求被拒；不能合并写 `mainline.merge_failed{reason, files}`，审批退回 `none` 仍可再用（用户处理完工作区后同一个批准继续有效）。（4）**不破坏工作区**（`gitops.merge_mainline`，纯 git 操作，`asyncio.to_thread` 里跑）：主线是项目目录当前检出的分支（游离 HEAD、检出的是 `orchestra/` 分支、有进行中的 merge / rebase / cherry-pick 一律拒绝）；有已跟踪文件的未提交改动（含已暂存）拒绝并列出文件，建议提交或暂存（未跟踪文件和 `.orchestra/` 运行文件不算）；能快进就快进，否则生成合并提交（作者是内核）；冲突就 `git merge --abort`、核对提交号和状态与合并前一致、报告冲突文件；不推送、不删分支。每次拒绝都带原因和下一步。（5）**告知**：`mainline.merged` / `mainline.merge_failed` 是唤醒总指挥的事件（`pending.ORDINARY_TYPES`，由内核署名，所以发起方也会被唤醒），也各发一条群聊系统报告。（6）**新任务看得到**：任务的集成分支在它的第一张工单启动时按项目当时的 `HEAD` 建立，所以合并主线之后才开始的任务自动带着合入的文件；集成分支已经建好的任务不会自动更新。（7）跨任务的 `continue_from` / `upstream` 仍被拒绝，提示改为"要在另一个任务的成果上继续，请先发起 `merge_main` 审批，把那个任务的集成分支合进主线"。
- **验收中暴露的其他修复（T-069）**：（1）**同意的渠道**：`ConsentChannel.CHAT = "chat"`：托管大脑（会话在 `brain.session_started` 里）通过 `approval_record` 登记的用户原话，命令层 `Commands._named_channel` 写成 `chat`，原生会话仍是 `native`；`chat` 与 `native` 一样要带问题原文和回答原文，reducer 里用 `SPOKEN_CHANNELS` 统一判断；旧日志里的 `native` 照常回放。（2）**群聊里审批的结果**：除任务提议、仓库初始化、座席转移外，任何审批结束（`approval.resolved`）都发一条系统报告"审批 A-xxxx 已批准(对话中同意 / 点卡片 / 原生会话中同意)：问题"或"已拒绝(...)"，状态 `approved` / `rejected`；任务结束时被一并拒绝的审批（`mission.completed.closed_approvals`）发一条"已搁置"报告。（3）**只有进展的一轮**：`_needs_continue` 不再把 `<progress>` 进展当作回答，只发进展的一轮也自动继续一次（每条用户消息最多一次）。（4）**模型对照**：`GET /project/models` 返回 `ModelCatalog`（`kernel/model_catalog.py`：白名单模型及档位、`low/mid/high` 在各家梯子上对应的档位和模型、起始档位、各角色路由）；`project_settings` 的 `op=get` 把它列在设置后面。（5）**任务记录的总指挥模型**：`identity.actual_commander` 取提议它的托管大脑会话实际使用的模型（没有则该大脑配置的模型），`mission.created` 的 `spec.commander` 记这个；原生会话提议者的模型内核不知道，沿用默认。
- **无人值守的审批来源与预算修改（T-059，快照版本升到 26）**：（1）**所有审批来源统一搁置**。命令层创建审批卡片只有一个公共入口 `Commands._ask_user(command, kind, question, make, actor=, task=)`：运行 `active` 且请求没有工单、或工单不在计划的 `tickets` 里时，不写 `approval.requested`，改写一条 `unattended.deferred{kind: unplanned_approval, subject: 审批类型}`，返回的审批号为 `None`。走这个入口的有：`POST /missions/{id}/approvals`（含 `merge_main` 等集成请求）、`PATCH /missions/{id}` 触发的指标红线卡片、任务生命周期卡片（完成 / 重开 / 启用，`ask` 模式或非总指挥）、任务提议（`ask` 模式或预算告警）、座席转移（领取已被占用的席位）、仓库初始化；调度器里工单派发产生的 L3（红线、超额度、超预算）在 T-055 已经走 `deferred{needs_approval}`。**例外**：夜间计划卡片（`plan_unattended`）不经过这个入口，因此不会被搁置（运行中提交新计划本来就被拒绝）。接口对被搁置的请求回 202 `ApprovalDeferred{receipt, deferred, note}`（`PATCH /missions/{id}`、`:activate`、`:complete`、`:reopen`、`approvals`、`repo-init`）；`POST /mission-proposals` 与 `seat:claim` 回原来的响应模型，多一个 `deferred: true`（`MissionProposalResponse`、`SeatGrant`）；客户端相应返回 `ApprovalCreated | ApprovalDeferred`。被搁置的请求不应用任何改动（任务没创建、状态没变、席位不动）。（2）**预算修改不再单独确认**：`night_budget` 卡片不再产生，`op=budget` 一律直接写 `unattended.budget_changed`，载荷增加 `at`（写入方时钟）与 `reason`，`requested_by` 与 `card` 只留给旧日志（`requested_by` 在 `UnattendedBody` 里删除，`UnattendedReceipt.card` 删除）。运行 `active` 时的每次修改记入 `UnattendedRun.budget_changes`（`at`、`previous_pct`、`budget_pct`、`reason`），早报多一段"运行中的预算修改"；开跑前（`planned`）的修改直接改计划的预算，控制台的计划卡片取运行的当前预算显示。控制台去掉 `night_budget` 卡片版式；侧栏面板的"修改预算"按钮保留，请求带固定理由。MCP 工具 `unattended` 的 `requested_by` 换成 `reason`。
- **无人值守的计划批准前不派工单、结束时间由内核算（T-060，快照版本升到 28）**：（1）**计划装草稿，不装工单编号**。`UnattendedBody.op=plan` 的 `tasks` 是工单草稿（与 `task_dispatch` 的单项同一格式 `TaskSubmission`，不带 `id`），`UnattendedPlanned.drafts` 把它们存进 `UnattendedRun.drafts`；草稿不是工单，不在 `KernelState.tasks`，调度器看不到，所以批准前不可能派发。命令层在写卡片之前用提交人的身份逐个 `check` 每份草稿能否提交（任务不存在、没激活、提交人不是总指挥都拒绝，写明第几份、原因和下一步）。`UnattendedPlanned.tickets` 与按编号做计划的写法只留给旧日志重放；新的 `plan` 不再接受工单编号。（2）**批准即开跑**。卡片答复 `approval.resolved` 多一个 `selected`（勾选的草稿位置，缺省为全部；reducer 校验至少一个、不重复、不越界）并记入 `UnattendedRun.selected`，运行仍是 `planned`。之后每一步都是一个事件、都由内核写，下一步总是从状态推出来：纯函数 `kernel/plan_flow.py` 的 `plan_steps(state, configs, now)` 给出 `unattended.started`（内核写，带 `baseline`），再给出每份勾选草稿的 `task.submitted`（内核写，载荷多 `plan_draft{approval, index}`；reducer 把工单记进 `UnattendedRun.tickets` 与 `submitted`，同一份草稿再交一次被 `duplicate` 拒绝）；草稿提交不了（任务已完成等）时改给 `unattended.draft_dropped{approval, index, title, reason, at}`，记进 `UnattendedRun.dropped` 与搁置清单（`kind=dropped_draft`），不拖住其余草稿。`EffectRunner._schedule` 每次先看 `plan_steps`，有就提交一个再重看，没有才排调度，启动时也会看，所以重启后既不会漏交也不会重交。批准时已过 `ends_at`：内核写 `unattended.ended{reason: expired, started: false}`（只允许对已批准的 `planned` 运行）。`run_end_reason` 在还有未提交的勾选草稿时不判计划完成。旧的 `op=start` 只服务没有草稿的旧计划，有草稿的计划返回 409 并说明"批准卡片即开跑"。（3）**结束时间由内核算**：`plan` 的 `ends_in_minutes`（1 到 10080）由内核用自己的时钟加上；`ends_at`（带时区）仍可用，两者给且只给一个；不在未来则拒绝并写出内核当前时间。`UnattendedReceipt` 与 `GET /status` 带 `kernel_now`、`ends_at`（本机时区的带偏移时间），MCP 紧凑状态有 "Kernel time now" 一行，控制台侧栏的"内核现在"一项显示同一个时间。（4）**卡片只放按钮**：`night_plan` 的 `question` 只有一行事实（几张、预算、结束时间、内核现在）；控制台卡片每份草稿一行标题加勾选框，再加预算、结束时间各一行，批准时把勾选的位置作为 `selected` 发回（至少勾一个）。（5）**提示词**：`INSTRUCTIONS`、工具说明和 `orchestra-commander` 技能写明：先在对话里讲计划，再 `plan`，再说"在卡片上批准即可"；工单失败用 `task_retry`（内核自动升档），不新开工单，也不设 `min_tier` / `max_tier`，除非用户指定档位。`mcp/tools.py` 的 `unattended` 工具去掉 `start` 与 `tickets`，加 `tasks`、`ends_in_minutes`；`STATE_VERSION` 28 加了 `UnattendedRun.drafts` / `selected` / `submitted` / `dropped`。
- **档位的"中"与额度换算（T-060）**：`StartRung.MIDDLE` 与 `Tier.MID` 的下标改为 `(len(ladder) - 1) // 2`（原来是 `len(ladder) // 2`，四档的阶梯落在 opus）：claude 为 `sonnet/medium`、codex 为 `sol/low`、agy 为 `hydrogen/medium`；默认起点 `middle` 与 `brain_guard_cap`（claude 执行者封顶在 sonnet）随之一致，claude 执行者的默认起点不再需要靠封顶挡住。要 opus 用 `min_tier=high`。额度换算：`quota.snapshot` 多一个 `carry_tokens`（默认 false，旧日志按"清零重来"重放）：读数没有涨、周窗口没有换（`resets_at` 没有跳过 `RESET_JITTER`）、而账本里记着已用 token 时，`build_snapshot` 置 `carry_tokens`，reducer 不清空账本。原因：claude 的周窗口读数以 0.1 为单位且滞后，任务刚结束时那次读取看不到涨幅，账本一清零，之后才出现的涨幅遇到 0 个 token，永远形成不了换算样本，`TaskCost.quota_pct` 因而一直是 0。
- **实测修复二（T-062，快照版本升到 29）**：（1）**通知截断**：`ConsoleBridge.notify` 发出前把标题截到 63 字符、正文截到 255 字符，超出部分以省略号结尾（Windows `Shell_NotifyIconW` 的上限），发送失败只记 warning，不抛出。（2）**评审报告读取时规范化**：`read_review` 先把 `review.json` 解析成 JSON，再做安全的小修正后才交给 `ReviewReport` 校验：finding 的 `line` 小于 1 记作无行号，`file` 为空串记作无文件（`line` 随之去掉），`suggestion` 为 null 记作空；每处修正写一条 warning 日志。`ReviewReport` 的契约不放宽，缺 `verdict`、`request_changes` 没有 finding 等结构性错误仍判评审工单失败。失败的评审被 `task_retry` 时，拒绝原因直接写"重新评审请对原工单调用 `review_request`"。（3）**空回合自动续做**：托管大脑一轮用户消息（`round > 0`）结束时，既没有回复文字（含进展行），也没有调用任何 Orchestra 工具（工具步骤名为 `mcp__orchestra__*` 或 `MCP Tool *`；只读了文件不算），内核向同一会话再发一轮 `CONTINUE_PROMPT`，并在聊天里写一行进展"自动继续: 上一轮没有给出回复"；每个 `_Work`（每条用户消息的一轮）最多续做一次，仍无回复则照旧写占位回答。唤醒回合（`round = 0`）不续做。（4）**回答不在笔记里重复**：agy 把回答按行流式发出（每行都是一条 `Progress`，夹着工具调用），回合结束时又以 `TurnCompleted.text` 整段交一次，只是空行不同，原先只有"最后一条笔记恰好等于回答"时才去重，所以笔记里留着整段回答，控制台显示两遍。现在 `drop_answer_echo` 忽略空白差异，把拼起来等于回答的那一串文字笔记去掉（工具步骤保留）。（5）**计划记住提出它的对话**：`UnattendedPlanned.thread`（可选，旧日志没有）记入 `UnattendedRun.thread`（所以升 `STATE_VERSION`）；取自提交人（托管大脑会话）所在的对话（`identity.actor_thread`）。系统报告的去向由 `chat.report_thread` 决定：任务席位持有者的对话优先；夜间计划卡片（`approval.requested`）用提出它的大脑所在的对话；早报（`unattended.ended`）用 `UnattendedRun.thread`；对话已删除或未知时退回默认对话。
- **总指挥验收取代自动评审（T-063，状态形状不变，快照版本不升）**：（1）验收命令全部通过即 `verified`，内核不再发 `review.requested`，也不再按评审结论自动生成修复工单（见 3.14，REV-01 / REV-02）。（2）参考评审由总指挥或用户对 `verified` 的工单请求：`ReviewRequested` 新增可选 `vendor`；`review_requested` reducer 对非内核发起者检查（工单为 `verified`、不是评审工单、没有评审在进行；大脑发起者还要是席位持有者或分支所有者）；评审工单固定最便宜的一档、厂商优先他家、可指定；评审结束写 `review.completed`，`describe_event` 把结论和发现的问题写进唤醒文字。（3）`review_max_rounds`、`ReviewPolicy` / 规格的 `review` 字段、`fix_of` 保留以便旧日志与旧配置照常加载，不再起作用；`task_dispatch` 的工具定义不再列出 `review`、`review_of`、`fix_of`（工具定义总长上限 20 460，现 20 317）。（4）`orchestra serve` 启动时调用 `cli.plugin.refresh_installed_skills`：项目里已装的三个 Orchestra skill（`.agents/skills/` 与 `.claude/skills/` 下）与随系统发布的版本不同就覆盖并在终端打印一行；没装过的项目、缺失的文件、`.mcp.json` / `.claude/settings.json` 等配置都不动。
- **对话里批准、计划批准前可改、Bash 能跑 orchestra（T-064，快照版本升到 30）**：（1）见第 3.9 节与审批流程：四类只限控制台的审批也能由大脑带用户原话登记；托管大脑的原话由 `kernel/consent.py` 核对；`approval_record` 对托管大脑本来就可用，不另开。（2）**计划批准前可改，改动随批准登记**，不单独做"修改"命令：`ApprovalResolveBody` 与 `approval.resolved` 多 `ends_in_minutes`、`ends_at`（至多一个）、`budget_pct`，只对批准夜间计划有效，其他审批带上被拒；`selected` 沿用。批准后卡片已结束，所以"卡片显示新内容"落在批准后的运行记录和状态上；只想改不想批准时，总指挥说明改什么再问一次，用户答复同意时一并带上。（3）**时长从批准算起**：`unattended.planned` 多 `duration_minutes`（按 `ends_in_minutes` 写的计划才有，`ends_at` 仍记提交时算出的暂定值，写入 `UnattendedRun.duration_minutes`，所以升 `STATE_VERSION`）；命令层为批准夜间计划的 `approval.resolved` 记下注入时钟的 `at`，reducer（`unattended.select_drafts`）据此算 `ends_at = at + 时长` 并清掉 `duration_minutes`，不读时钟。写成具体时刻的计划不变，批准时 `at` 已过它就以 `invalid_payload` 拒绝（卡片仍待决，可带 `ends_in_minutes` 再批准）。没有 `at` 的旧事件（旧日志）不检查也不改时间，照常重放。`plan_flow` 里"批准后已过 `ends_at` 就写 `expired`"的保护保留。卡片问题改成"从批准时起 N 分钟后结束"，去掉"勾选"字样；`GET /status` 的 `unattended.duration_minutes` 在批准前给出，控制台显示"批准后 N 分钟"。（4）**等待**：`wait_estimate` 在有待决审批时取最长的 60 分钟（文字多一句"N 项审批等用户回复"）；无任务的审批（夜间计划、任务提议）的 `approval.requested` / `approval.resolved` 对带 `--mission` 的 `orchestra wait` 也算相关事件（`pending._is_project_approval`），审批被处理立即叫醒。（5）**Bash 启动脚本**：Windows 上 `orchestra` 解析到 `.cmd` / `.bat`（Git Bash 不认）时，`orchestra plugin install`（用户自己运行时，且没有用 `--command` 指定命令）在它旁边写一个无扩展名的 POSIX 脚本（`cli/plugin.py` 的 `ensure_posix_launcher`，首行之后有标记，只覆盖自己写的文件），转调同目录的 `.cmd`，退出码原样传回；PowerShell 与 cmd 仍用 `.cmd`。skill 里的命令因此在两种 shell 里都是同一行 `orchestra wait --after <seq> --timeout auto`，并写明退出码 127 时改用 PowerShell、重新运行 `plugin install`。skill 文本随 `serve` 自动刷新（T-063），启动脚本不在刷新之列，因为 `%LOCALAPPDATA%\Orchestra\bin` 里的文件只由 `plugin install` 写。（6）**不提界面**：skill、`INSTRUCTIONS`、工具说明和内核返回给模型的提示统一为"需要你批准: ……，是或否"，有扫描测试（`tests/unit/test_chat_approval.py`）。
- **额度余量可调**：`reserve_pct` 的初值改为 `{weekly: 10, five_hour: 10}`（配置文件给默认值）。新增事件 `project.reserve_set`（`five_hour`、`weekly`，各 0 到 50；用户可写，T-061 起大脑会话也可写；不属于任何任务或分支），状态在 `KernelState.reserve`（`None` 表示没设置过，用配置文件的值）。接口 `GET/PUT /api/v1/project/reserve`（`ReserveView` 带 `is_default`，`ReserveBody`），`KernelClient.get_reserve` / `set_reserve`，CLI `orchestra reserve [--five-hour N] [--weekly N]`，控制台输入框下方的"额度余量"。
- **只影响以后提交的工单**：`task.submitted` 的 reducer 把当时的 `KernelState.reserve` 记在 `TaskRecord.reserve`；调度器派发判断（`quota.block_reason` 的 `reserve` 参数）用工单自己的值，`None`（没设置过，或旧日志里的工单）用配置文件的值。改设置不会改变已有工单的判断。暂缓原因提示用控制台或 `orchestra reserve` 调整。
- **结束任务的下一步由内核说明**：`CompletionPreview.confirm_in_chat`（只读接口按调用的会话判断）为真，当且仅当调用者持有该任务席位且项目在 `auto` 档；`mission_completion_preview` 的输出末尾据此写明下一步（在聊天里确认一次再调用 `mission_complete`，或不要在聊天里确认、直接调用 `mission_complete` 让内核发审批卡片）。

`task.rejected`（M1 新增）：工单已记录（`task.submitted`）之后，内核在副作用阶段做的校验（例如需要读仓库的输入文件检查）不通过时写入，`submitted → rejected`。

### 4.4 工单规格（spec.json）

```json
{
  "id": "T-0042",
  "mission": "M-0001",
  "branch": "B-01",
  "from_decision": {"id": "D-0007", "version": 2},
  "kind": "implement",
  "foundation": false,
  "title": "为数据加载器加缓存",
  "objective": "……要做成什么样……",
  "inputs": {"files": ["src/data/loader.py"], "upstream": ["T-0039"]},
  "constraints": {"paths_allowed": ["src/data/**", "tests/data/**"], "max_minutes": 90, "network": false, "extra_writable": []},
  "checks": [{"name": "unit", "cmd": "pytest tests/data -q", "timeout_s": 600, "expect_exit": 0}],
  "routing": {"role": "execute", "pin_vendor": null, "min_tier": null, "max_tier": null, "self_run": false},
  "size": "M",
  "continue_from": null,
  "review": "auto",
  "on_superseded": "finish",
  "on_job_done": null,
  "idempotent": true,
  "declares": {"deletes_data": false, "external_ops": false}
}
```

`kind`：`implement` `explore` `experiment` `research` `analysis` `review` `fix` `conflict`。

`routing.self_run`（T-071，默认 `false`）：为真时这张工单由总指挥自己在内核建的工作区里做，不启动执行者；只限 `size` 为 S、`kind` 为 `implement` 或 `fix`，见 3.9 的"总指挥自己动手的小工单"。

必填：`id` `mission` `branch` `kind` `title` `objective` `size`，其余有默认值。`from_decision` 可为 `null`（不来自任何已记录决策的工作，如任务的第一个规划工单）。`inputs.upstream` 即依赖：全部已验证后工单才就绪（TSK-03）。`review`：`required`（必须经跨厂商评审通过）、`auto`（由模式决定；没有检查的工单一律评审，默认值）、`none`。`implement`、`fix` 至少要有一条检查；没有检查的工单 `review` 不能是 `none`。`on_superseded`：`finish` | `stop`。`on_job_done`：`null`、`{"action": "notify"}` 或 `{"action": "dispatch", "task": "T-0050"}`（放行一个已提交的后续工单）。

`constraints.network`：是否需要联网（Codex 沙盒默认断网，NFR-13）；`constraints.extra_writable`：worktree 以外需要写入的目录，驱动据此配置 Codex 沙盒的可写根目录。

### 4.5 执行者交付（report.json）

```json
{
  "task": "T-0042",
  "summary": "……",
  "files_changed": ["src/data/loader.py", "tests/data/test_cache.py"],
  "commands_run": ["pytest tests/data -q"],
  "self_check": {"passed": true, "notes": "……"},
  "confidence": "high",
  "questions": [],
  "findings": ["发现上游 X 在空输入时抛异常，未修改，建议单开工单"],
  "metrics": {},
  "attempt_log": "attempt.md"
}
```

`attempt.md` 固定小节：试了什么 / 结果 / 失败原因 / 下一步建议。

### 4.6 工单状态机

```
submitted ──校验失败──▶ rejected（终态）
    │
    ▼
 queued ──依赖未满足──▶ waiting_deps ──依赖已验证──┐
    │                                              ▼
    └──────────────────────────────────────────▶ ready ◀────── paused_quota（重置后）
                                                   │                ▲
                                                   ▼                │ 撞限额
                                              dispatched ──▶ accepted ──▶ running
                                                                          │  │  │
                                     ┌────────────────────────────────────┘  │  └──超时/卡住/崩溃/用户停止──▶ interrupted ──重试──▶ ready
                                     ▼                                       ▼
                                  reported ──有问题──▶ blocked ──回答──▶ ready
                                     │
                                     ▼
                                 verifying ──检查失败──▶ failed（评审要求修改见下文说明）
                                     │
                                     ▼
                                 verified（终态）

任意非终态 ──取消──▶ cancelled（终态）
标记（不是状态）：superseded（来自已取代的决策）、rework（被返工）
```

迁移规则以 `kernel/reducers/tasks.py` 的 `TASK_EDGES`（事件驱动）和 `AUTO_EDGES`（条件驱动）两张表为准，补充说明：

- 终态：`rejected` `verified` `failed` `cancelled`。终态之后状态不再变化（唯一例外：`failed` 和 `interrupted` 可经 `task.ready{retry}` 重新就绪，即 `:retry` 与自动重试，T-023）；`task.cost_attributed`、`task.rework_flagged`、取代级联的打标记只改记录、不改状态，终态也允许。
- `submitted ──task.rejected──▶ rejected`；`submitted ──task.queued──▶ queued`。`queued` 只是瞬时状态：同一事件里立即按依赖结算为 `ready` 或 `waiting_deps`；上游 `task.verified` 时，下游的 `waiting_deps` 在同一事件里变为 `ready`。上游失败或取消时下游保持 `waiting_deps`，由负责者处理。
- 撞限额：`dispatched / accepted / running ──task.interrupted{reason: rate_limited}──▶ paused_quota`；重置后 `task.ready` 回到 `ready`（厂商暂停事件在全局日志里，项目日志只记工单层面的事件）。其他原因的 `task.interrupted` 进入 `interrupted`，同样来自 `dispatched / accepted / running`（5.7）；重试用 `task.ready`。
- `running ──task.reported──▶ reported`；`reported ──task.blocked──▶ blocked`（报告里有问题，TSK-08）；`blocked ──task.answered──▶ ready`；`reported ──task.checks_completed──▶ verifying`（检查结果已记录，评审可能还在进行）；`verifying ──task.verified──▶ verified` 要求规格里的检查全部通过（REV-01），不再要求评审（T-063）。
- `task.failed` 来自 `running`（交付不完整，5.1）、`reported`（交付越界等，TSK-13）、`verifying`（检查失败）。旧日志里（T-063 之前）评审要求修改时原工单留在 `verifying`，内核派修复工单；修复通过后原工单与修复工单一起 `verified`；轮数到上限时原工单 `verifying` → `blocked`，这些照常重放，新日志里不再出现。取消原工单时，未结束的评审与修复工单在同一个 `task.cancelled` 里一起取消（T-023）。
- 审批拦截（DEC-07）：带 `task` 的 `approval.requested` 把 `submitted / waiting_deps / ready` 的工单拦在 `blocked`；批准后回到 `queued` 并立即按依赖结算，驳回则 `cancelled`。
- 取代级联（INT-02，一个 `decision.superseded` 完成）：来自旧版本、尚未开始的工单（`submitted` `queued` `waiting_deps` `ready` `paused_quota` `interrupted`，以及被审批拦住的 `blocked`）→ `cancelled`；进行中的（`dispatched` `accepted` `running` `reported` `verifying`、因提问而 `blocked`）按处置清单，未列出的按规格的 `on_superseded`（默认 `finish`），`stop` → `cancelled`；已完成的（`verified` `failed`）只打标记。受影响且未结束的工单都带 `superseded` 标记。处置为"跑完"且已开跑过的工单（`superseded` 且 `attempts` > 0）之后照常派发，调度与派发校验都不再看它的来源决策；没开跑过的不派，调度记下原因。
- 取消运行中的工单（取消命令或级联 `stop`）时，状态立即变为 `cancelled`，副作用处理器再中断进程；之后不再写该工单的 `task.interrupted`。
- `mission.abandoned` 在同一事件里取消该任务所有未结束的工单；`mission.completed` 要求该任务没有未结束的工单。

### 4.7 任务说明（mission.yaml）

```yaml
id: M-0001
title: 在数据集 X 上复现并改进基线
profile: [research]            # engineering 触发需求审阅（PRJ-06）
mode: explore
commander: {brain: claude, model: opus}
goal: ……
success_criteria: [……]
primary_metric: {name: val_acc, direction: max}
metrics: [val_acc, train_time]
budget: {claude_weekly_pct: 30, codex_weekly_pct: 50, agy_weekly_pct: 40}
overrides: {night_budget_pct: 15}
```

必填：`id` `title` `mode` `goal` `success_criteria`（至少一条）`budget`（三个键都要有，0–100）。`commander.brain` 只能是 `claude` 或 `agy`；`primary_metric.name` 必须在 `metrics` 里声明。任务状态（PRJ-05，T-049）：`mission.created` 建为 `draft`，`activated` 进入 `active`（可以同时有多个），`completed` 为终态，可 `reopened` 回到进行中；`paused` 和草稿只存在于旧日志（新命令不会产生，旧任务可重新 `activated`），`abandoned` 重放为 `completed`；只有 `active` 时才接受工单提交和派发。

#### 任务文档（PRJ-09，T-071）

- 位置：`.orchestra/missions/<M>/docs/<名>`；`requirements.md` 仍在 `missions/<M>/requirements.md`，对外它也叫 `requirements.md`，列表里排第一。文件名只允许简单的相对名：每段以字母或数字开头、以字母、数字、`-`、`_` 结尾，中间可有 `.`；至多一级子目录；至多 100 字符；拒绝 `..`、绝对路径、盘符、反斜杠、`:`、隐藏文件（开头是 `.`）和 Windows 保留名（`CON`、`NUL`、`COM1` 等）。校验在 `kernel/mission_docs.py`，所有读、写、复制都先过它。
- 内容：只存文本，UTF-8、LF、末尾一个换行；含 NUL 的拒绝；单个文件上限 200 000 字节，每个任务至多 200 个文档。拒绝时回 422 `invalid_request`，原因里写下一步（改名、拆分）。写入先写同目录的临时文件再替换。
- 接口：`GET /missions/{M}/docs`（列表：名、字节数、sha256）、`GET /missions/{M}/docs/{名}`、`PUT /missions/{M}/docs/{名}`（体 `{text}`）。读和列出不要求席位；写入只允许持有该任务指挥席位的会话和用户（命令层先按 `authorize_command` 检查，再写文件，再写事件；被拒时文件不动，写 `command.rejected`）。MCP 工具 `mission_doc`（`op` 取 `list` / `read` / `write`）；客户端把名字整个当成一个路径段编码（`/` 编成 `%2F`），客户端 URL 规范化抹不掉 `..`。
- 事件：每次写入一条 `mission.doc_written`（信封里的任务和写入者，载荷 `name`、`sha256`、`size`），不存正文。reducer 只检查任务存在、写入者有指挥权，不改状态。
- `requirements.md` 走 PRJ-06：`PUT .../docs/requirements.md` 不写 `mission.doc_written`，而是照 `approval_request(kind=requirements_review, requirements=<正文>)` 的路径写文件、发起新审阅（一条命令一个事件：`approval.requested`，带 `requirements_sha256`），返回审批号，旧批准因摘要不符而失效。
- 工单引用：工单的 `inputs.files` 可以写 `.orchestra/missions/<M>/docs/<名>`。内核建工作区后（执行者的和自做工单的都一样，`_open_worktree`）把它们复制到工作区的 `.orchestra-task/docs/<名>`，`context.md` 的"Input files"里注明从哪里读。执行者读不到 `.orchestra/`，所以只能这样给；复制件在 `.orchestra-task/` 下，不进交付提交。找不到的文档只记警告，不让工单失败。

#### 总指挥自己动手的小工单（TSK-14，T-071）

- 规格：`routing.self_run: true`。reducer 在 `task.submitted` 时检查（`reducers/tasks.py::_check_self_run`）：`size` 必须是 S（`invalid_payload`）；种类只能是 `implement`、`fix`（文档类改动也是 `implement`；没有单独的 docs 种类）；提交者必须是持有该任务席位的脑会话（`not_authorized`；用户入口、内核和别的会话都不行）；托管的 Gemini 和 Codex（席位持有者 `entry=chat`、`harness=agy` 或 `codex`）拒绝，提示改派执行者（Codex 在完全权限下无法限定到工单工作区）。原生会话里的总指挥有自己的权限，可以自做。自主级别、需求审阅（`review_block`）、红线声明、`from_decision` 和依赖规则与普通工单一样，因为走的是同一个调度器。
- 派发：调度器对自做工单不走 `_place`，也不查额度红线和并发名额，路由成"席位持有者的厂商、模型 `commander`"（`task.dispatched` 的 `reason` 说明由哪个会话做）；没有席位时推迟并说明原因。运行中的自做工单不占执行者名额：统计并发时被排除。额度不单独记账：不写 `task.cost_attributed`，用量只来自总指挥自己的大脑回合。
- 工作区：`task.dispatched` 触发 `EffectRunner._execute_self`：检查仓库就绪 → 建集成分支和工作区（与执行者同一个 `_open_worktree`：同样的分支、同样的 `seed_worktree`、复制被引用的文档）→ 写 `spec.json`、`context.md`、`contract.md`（自做版契约：可改的路径、验收命令、怎么交付）→ `task.accepted`（没有会话）→ `task.started`，载荷 `worktree` 是工作区路径。`task.started` 就是"这张工单由总指挥执行"的事件；记录在 `TaskRecord.worktree`（下一次派发清除）。不启动任何驱动。
- 告知总指挥：`POST /tasks` 对自做工单多等一会儿，直到工单进入运行（或被推迟），回复里的 `worktree` 就是路径（`task_dispatch` 的返回和批量结果的"yours to do in workspace ..."一行）；`task_get` 摘要里也有 `workspace:`。工单是后来才被派发的（等审批、等上游），`task.started` 作为"唤醒事件"叫醒托管的总指挥（`pending.is_self_start`）；由总指挥自己的 `task_dispatch` 直接引起的那一条，按 T-070 的规则（因果链）不再叫醒它。
- 交付：总指挥在工作区里用 `Edit`/`Write` 改文件，调用 `task_deliver`（`POST /tasks/{T}:deliver`，体 `summary`、`files_changed`、`notes`、`confidence`），写 `task.delivered`（状态仍是 `running`，`TaskRecord.self_delivered` 置真，重复交付被拒）。reducer 要求：任务处于 `running`、是自做工单、写入者是持有席位的脑会话（用户、内核、没有席位的会话被拒并记 `command.rejected`）。效果层收到后（`_deliver_self`）替它写 `report.json`（`self_check.passed` 为真，备注说明没有跑命令、验收命令由内核跑）和 `attempt.md`（`notes`，缺省用摘要），然后调用与执行者完全一样的 `_deliver`（读报告、检查 `attempt.md`、提交工作区）→ `task.reported` → `_verify`（范围检查 `paths_allowed`、对账改动文件、跑验收命令）→ `task.checks_completed` → `task.verified`/`task.failed` → 合并。失败照常失败，`task_retry` 重开：同一个工作区、同一份改动、再派发一次。
- 超时和卡死：超时计时器在 `task.started` 起算，`max_minutes` 到了写 `task.interrupted(timeout)`。卡死检测（`stall_minutes` 没有驱动事件）不为自做工单设置。中断后不自动重试（`_auto_retry` 跳过自做工单），总指挥被 `task.interrupted` 叫醒后自己决定。内核重启时运行中的自做工单与其他运行中工单一样被记为 `kernel_restart` 中断，由总指挥重试。
- 状态结构：`TaskRecord` 新增 `worktree`、`self_delivered`，`STATE_VERSION` 升到 33。

#### 托管 Claude 大脑的写权限（T-071；已被 T-079 的权限模型取代，参数以下一节为准）

- 以前 `Bash`、`Edit`、`Write`、`NotebookEdit` 全禁。现在 `Edit` 放开到工作区根目录（`%LOCALAPPDATA%\Orchestra\wt`，即 `state_root/wt`，与 `live_effects` 给 GitOps 的根相同）：允许规则 `Edit(//c/Users/…/Orchestra/wt/**)`，并加 `--add-dir <根>`。Claude Code 的路径规则：`//` 开头是文件系统绝对路径，Windows 路径按 POSIX 形式匹配（`C:\Users\x` 即 `//c/Users/x`，盘符小写）。
- 拒绝规则（T-074 修正）：`Bash`、`NotebookEdit`，`Edit(//<项目根绝对路径>/**)`，以及对 `//<项目根>/.orchestra/**` 的 `Read`/`Grep`/`Glob`（盲答保密，CHT-04）。项目根由内核传入（`build_brain_drivers(project_root=...)`），路径由纯函数 `path_rule` 转成 `//<小写盘符>/...`。不再使用任何 `Write(...)` 规则，也不再用相对路径 `Edit(./**)`。其他路径既没放行也无人可问（会话没有交互），调用会失败。
- 真实 Claude Code 验证（T-074 前由 Claude 用 haiku、`-p` 模式、与 `claude_lean` 相同参数做过）：

  | 参数组合 | 编辑工作区里的文件 | 编辑项目里的文件 |
  |---|---|---|
  | 允许 `Edit(//c/.../wt/**)`，禁止 `Edit(./**)`（T-071 的规则） | 被拒 | — |
  | 允许 `Edit(//c/.../wt/**)`，只禁止 `Edit(./.orchestra/**)` | 成功 | — |
  | 允许 `Edit(//c/.../wt/**)`，禁止 `Edit(//<项目绝对路径>/**)` | 成功 | 被拒 |

  结论：`Edit(./**)` 会连工作区一起挡掉，不能用；`Write(...)` 规则不参与文件权限检查（CLI 提示 "only Edit(path) rules are"，Edit 规则覆盖所有写文件的工具）；绝对路径写法 `//c/Users/...` 有效；禁止 `Bash` 时 PowerShell 工具也一并关掉。
- 这些参数由 `tests/unit/test_brain_workspace_permissions.py` 锁住；系统说明或工具变了，大脑会自动换新会话。
- Gemini（agy）的托管大脑无法限定写入路径，因此仍不支持自做工单（提交时拒绝）；T-079 起它的权限请求按同一份规则判断，能联网、改项目文件、跑命令（见下一节）。

#### 大脑权限模型与工具审批（T-079，2026-12-11 用户决定）

**Codex 大脑（T-083，2026-12-12）。**群聊里的 Codex 用 `CodexDriver(brain=True)`（独立的 `codex app-server` 进程，不与执行者共用；用户自己的 MCP 服务保持开启；内核 MCP 用 `--entry chat`）。线程设置在 `thread/start` 和 `thread/resume`（含进程重启后的续接）都带：`approvalPolicy: "untrusted"`、`approvalsReviewer: "user"`（不写时默认 `auto_review`，审批由 Codex 自己的审查代理决定，内核收不到）、`sandbox: "danger-full-access"`。实测（codex-cli 0.175.0，Windows）：每条命令（含 `git status`、读文件、复合命令）都发 `item/commandExecution/requestApproval`，`params.command` 是带外壳的完整调用（`"…\\powershell.exe" -Command '<原命令>'`），原命令在 `commandActions[].command`（读文件的动作 `type: "read"` 带 `path`）；补丁发 `item/fileChange/requestApproval`，请求里没有路径，路径在之前的 `item/started`（`item.type == "fileChange"`，`changes[].path`，按 `itemId` 对应，驱动缓存）。判断沿用下面的规则，"这一次的判断就是唯一的规则"（与 agy 一样，`cli_asked=False`）：`kernel/permissions.py::request_from_codex`（先用 `commandActions` 的原命令，同时对照剥掉外壳的 `command`，两者不同时都判；补丁按路径，路径未知算"问用户"），`PermissionBroker.ask_codex`，`BrainHost._codex_permission`；允许立即回 `accept`，要问的走卡片、"不在"、超时、批准后免问一次，不允许的回 `decline`。**只回 `accept` 或 `decline`**，不回 `acceptForSession`、`cancel`、带 execpolicy 修改的决定（那样 Codex 会绕开内核记住权限）。拒绝的说明（用户不在、超时、拒绝、固定规则）在 `decline` 写出之后立刻用 `turn/steer` 送进这一轮；steer 失败时退回 agy 的做法：回合结束后由 `_refusal_follow_up` 作为下一条消息送出（`MAX_REFUSAL_FOLLOW_UPS` 照旧）。服务端请求在各自的任务里处理，不阻塞读循环，每个请求 id 恰好回一次；用户停止回合时先对未答的请求回 `decline`，再 `turn/interrupt`；进程退出时释放等待。不认识的请求方法照旧回 -32601。`self_run` 对 Codex 和 Gemini 一样被拒。

**模型。**控制台里的大脑和单独使用的 CLI 能力几乎一样：读、搜、联网、改项目文件、跑普通 shell 命令（包括安装依赖）不问用户；敏感操作变成控制台上的一张「工具权限」审批卡片，用户确认；`.orchestra/` 和 Orchestra 状态目录（`%LOCALAPPDATA%\Orchestra`，有令牌；其中的 `wt` 工作区目录除外）禁止。规则判断是一个纯函数（`kernel/permissions.py`：`judge(ToolRequest, PermissionPolicy, branch=) -> Judgement`），两个 CLI 共用：Claude 的 `(tool_name, input)` 经 `request_from_claude`、agy 的 `session/request_permission` 经 `request_from_acp` 变成同一种 `ToolRequest`（工具类型、命令、路径、MCP 服务名），按下面的顺序判断：

1. 路径（读、搜、写都算）或 shell 命令里出现 `.orchestra`，或状态目录（`wt` 除外）：**拒绝**，不问用户。
2. MCP：服务名是 `orchestra` 的**放行**；别的 MCP 服务**问用户**。
3. shell：命令按 `&&`、`||`、`;`、`|`、换行拆成简单命令（`bash -c "…"`、`powershell -Command "…"` 的引号剥掉），逐条用 `chat.permissions.ask_commands`（默认 `git push *`、`git reset --hard *`、`git branch -d/-D/--delete *`、`git clean *`、`git rm -r/-f *`、`rm -rf/-fr/-r/-R *`、`Remove-Item * -Recurse*`、`rd/rmdir /s *`、`del /s *`、含字面 `*` 的 `rm`）匹配（不分大小写）：**问用户**；`git merge` 且当前分支（含同一条命令里 `git checkout/switch` 之后的）是 `chat.permissions.mainline_branches`（默认 `main`、`master`）或查不出分支：**问用户**；其余**放行**（安装依赖不在清单里）。
4. 写文件：路径在项目和工作区根目录（`state_root/wt`）之外，且 `chat.permissions.ask_outside_project` 为真：**问用户**；否则放行。读和联网放行；不认识的工具**问用户**。

**Claude 的启动参数**（`kernel/brain_drivers.py::claude_lean`，`LeanMode(strict_mcp=False, settings_json=…)`）：`--setting-sources user,project,local`（用户的设置、skills、插件、MCP 照常加载，去掉了 `--disable-slash-commands` 和 `--strict-mcp-config`；kernel 的 MCP 服务另由 `--mcp-config` 加进去）；`--permission-mode acceptEdits`；`--permission-prompts host --permission-prompt-tool mcp__orchestra__permission_prompt`；`--add-dir <state_root/wt>`；`--allowedTools mcp__orchestra Read Glob Grep Bash PowerShell WebSearch WebFetch Edit(//<wt>/**)`；`--disallowedTools`：`Read`/`Grep`/`Glob`/`Edit` 对 `./.orchestra/**`、`//<项目>/.orchestra/**` 和状态目录里除 `wt` 外的每一项（现有的加上 `token`、`kernel.json`、`kernels`、`claude-chat`、`agy-chat`、`config.yaml`），再加 `Bash(...)`/`PowerShell(...)` 对 `*.orchestra*` 和 `*Orchestra/<名>*`、`*Orchestra\<名>*`；`--settings <会话目录/settings.json>`，里面只有 `permissions.ask`（`ask_commands` 每条对 `Bash`、`PowerShell` 各一条，加上全部 `git merge` 的写法）。这个文件是驱动在会话自己的目录里写的（和 `mcp.json` 一起），不碰用户的配置。规则优先级是拒绝、询问、允许，所以允许规则里的 `Bash` 不会盖过询问规则。

**审批流程。**Claude 的 CLI 命中询问规则（或它自己要问）时调用 `permission_prompt`（`mcp/tools.py::PERMISSION_TOOL`，MCP 代理调 `POST /permissions/ask`，不附带 `[orchestra pending]` 块，因为 Claude Code 要整段当 JSON 解析）；agy 的驱动把 `session/request_permission` 交给 `BrainHost` 装上的处理函数（`AgyDriver.set_permission_handler`）。两者都进 `PermissionBroker`（`kernel/tool_permissions.py`）：

- 判断为允许：回允许（Claude：只有"更细的规则"能推翻 CLI 的询问，即不在主线上的合并；CLI 自己为别的原因问的仍然问用户）；拒绝：回拒绝，说明是固定规则、不要换办法绕。
- 要问：`approval.requested`（`kind: tool_permission`，`tool_permission` 里是大脑、对话、工具、命令或路径和原因，没有 mission，`proposer` 是提问的会话，所以也可以在聊天里回答、由大脑 `approval_record`，规则和别的审批一样）。内核**先写事件**，再回答 CLI（ADR-04）。
- 用户在场：等用户在控制台点允许、拒绝，或在聊天里回答（`on_event` 监听 `approval.resolved`，唤醒等待的 CLI）；等待期间这一轮挂起，卡片显示"等你确认"。超时（`chat.permissions.wait_minutes`，默认 1 分钟）：写 `tool_permission.deferred`（`timeout`），CLI 收到拒绝加"用户暂时没回应，先放着，继续做其他工作"，**卡片不撤**。用户停止这一轮（`BrainHost.stop_turns` → `broker.cancel`）：写 `tool_permission.deferred`（`stopped`），卡片按拒绝关闭，CLI 收到拒绝。
- 用户不在（`KernelState.away`，或无人值守运行 `active`；`kernel/presence.py`）：不等，写 `tool_permission.deferred`（`away`），CLI 立即收到拒绝加"用户不在，已记下，继续做不依赖它的工作"。卡片留在控制台"需要你处理"（即"待你确认"清单），无人值守时也出现在早报相关内容里。
- 之后用户点允许或拒绝（`approval.resolved`）：`BrainHost._maybe_notify` 在大脑空闲时给它一个回合，说明用户批准（或拒绝）了被搁置的哪个操作（`permission_notice`），先做完手头的事还是先执行由大脑自己判断；回合结束后写 `tool_permission.notified`（至少一次：崩溃可能让通知重发，不会丢）。内核重启后，`PermissionBroker.recover` 把还在等的问题标成 `timeout`（没有 CLI 再等它们了），这样迟到的回答照样通知得到大脑。
- agy 被拒后会整轮结束（实机观察）：`BrainHost` 在 agy 的回合正常结束、且这一轮内核拒绝过调用时，自动向同一对话追加一轮内核说明（列出没执行的操作和原因，让它继续做不依赖它们的工作），连续最多 2 次；用户停止、出错或卡死的回合不追加；Claude 不需要。说明同时作为系统报告写进聊天。
- 在场状态：`presence.set`（`away` 真假，只有用户入口能写；控制台输入框下方、"额度余量"旁边的"我先离开 / 我回来了"，`PUT /project/presence`）。只有用户点开关才改变（12-12 起，用户发消息不再自动恢复在场）。每个投递给大脑的包的第一行末尾是 `[用户: 在场]` 或 `[用户: 不在 (我先离开|无人值守)]`；唤醒回合也带。

**事件与状态（只加不改）。**`ApprovalKind.TOOL_PERMISSION`；`ApprovalRequested.tool_permission`；新事件 `presence.set`、`tool_permission.deferred`（`away`/`timeout`/`stopped`）、`tool_permission.notified`；`ApprovalState.tool_permission`/`deferred`/`notified`、`KernelState.away`；`STATE_VERSION` 升到 36。旧日志没有这些事件和字段，照常重放；旧快照被换掉（重放日志）。

**配置**（`config.yaml` 的 `chat.permissions`，缺省用默认值，旧配置照常加载）：`ask_commands`、`mainline_branches`、`ask_outside_project`、`wait_minutes`。

**局限（如实写明）。**（1）有了 shell 以后，对 `.orchestra/` 和状态目录的禁止是**尽力而为**：Read/Grep/Glob/Edit 按路径拒绝，Bash 和 PowerShell 只拒绝命令里明写这两个路径的（`*.orchestra*`、`Orchestra/<名>`）；变量拼接、通配符、先 `cd` 进去再用相对路径等写法挡不住。信任程度和单独用 Claude Code 一样。盲答的密封答案在事件日志里，同样只能尽力挡住。（2）状态目录的拒绝规则列的是启动时目录里已有的项加上已知名字，之后新建的项不在内；`wt` 目录是唯一放行的。（3）"合并到主线"靠当前分支判断，Claude Code 的规则看不到分支，所以所有 `git merge` 写法都进询问规则，由内核按分支放行或者问用户；`git -C <别处> merge` 查不出分支时一律问。（4）Claude 的 `permission_prompt` 在 MCP 代理里是同步调用，等用户回答时代理处理不了这个会话的别的工具调用。（5）agy 读文件一般不发权限请求，读取只能靠 agy 自己的行为；它的工具名和参数名（`run_command` 的 `CommandLine`、`TargetFile` 等）按已知写法认，认不出的工具问用户。（6）自做工单（TSK-14）仍然可用但不再是唯一能写文件的路径。


---

## 5. 关键流程

### 5.1 派发、执行、验证

1. 总指挥调用 `task_dispatch`（MCP）。内核校验格式、席位、决策版本 → 写 `task.submitted` → 依赖满足时变为就绪。
2. 调度器选中 → 路由 → 写 `task.dispatched`（含组合和理由）。
3. 副作用：建 worktree，组装 `context.md`（规格 + 上游总结 + 相关尝试记录 + 契约），启动驱动会话 → `task.accepted` → 第一个模型事件到达 → `task.started`。
4. 运行中的进展作为 `task.progress` 写入（按条数和时间节流）。
5. 本轮结束 → 读取 `report.json` → `task.reported`；没有该文件 → `task.failed`（交付不完整）。
6. 内核执行验收命令 → `task.checks_completed`。
7. 全部通过 → `task.verified`（不再自动评审）→ 总指挥验收（读交付说明、看改动和测试，必要时请参考评审），满意后按合并节奏发起 `integration.requested`。
8. 额度归因 → `task.cost_attributed`；更新计分板。
9. 自做工单（T-071）：第 3 步不启动驱动，`task.started` 带工作区路径；第 5 步由总指挥的 `task_deliver`（`task.delivered`）触发，内核替它写 `report.json`；第 6 步起相同；不写 `task.cost_attributed`。

### 5.2 决策取代级联

1. 总指挥（或用户经总指挥）调用 `decision_supersede(D-0007, 新决策, 处置清单)`。
2. 内核写一个 `decision.superseded` 事件；reducer 一次完成：排队工单 → 取消；运行中工单 → 按处置；已完成工单 → 打 superseded 标记。
3. 副作用：对"停止"的工单调用驱动中断。
4. 之后 L2 窗口期内调度器优先派发便宜的工单。

### 5.3 撞限额

1. 驱动报告 `error(限额, 重置时间)` → `vendor.paused{until}`；该工单 → `paused_quota`。
2. 调度器把该厂商视为不可用；可替代的工单按路由备选转派，其余延后。
3. 到时间（重置时间 + `quota.resume_delay_minutes`，初值 10 分钟）→ `timer.fired` → 刷新额度 → `vendor.resumed` → `paused_quota` 的工单回到就绪；能沿用会话的工单续接原会话并发送"额度已恢复，从中断处继续"，否则新开会话并读取尝试记录；该池上的大脑会话收到同样的唤醒消息（QTA-10）。
4. 提前刹车：额度读数显示某窗口已用 ≥ `quota.pause_at_used_pct`（初值 95）时，调度器不再给该池派发新工单（写 `task.deferred`，原因为"额度接近用尽"），运行中的工单跑完当前一轮；读数回落（窗口重置）后自动恢复派发。

### 5.4 原生会话当总指挥

1. 用户在 Claude Code 里说"开始任务 M-0002"；模型调用 `seat_claim`；MCP 代理保存令牌。
2. skill 指导模型以后台命令运行 `orchestra wait`。
3. 工单完成 → 内核把事件放进该席位的待处理队列 → `orchestra wait` 退出 → harness 唤醒会话（Claude Code、Antigravity 已实测）→ 模型调用 `mission_status` 或 `task_get` 下钻 → 处理后重新运行 `orchestra wait`。
4. 无法自动唤醒的 harness：靠每次工具调用的 `pending` 捎带，或用户催促；夜间模式按 MOD-05 处理。

### 5.5 群聊消息到命令

1. 用户发消息（可带上传）→ `chat.message`。
2. 确定接收者（3.12）→ 打包游标后的原文 → 发给该大脑 → `chat.delivered`。
3. 大脑回复中可调用内核工具；若它是总指挥，派工单等操作正常生效；若是参谋，指挥类工具被拒。
4. 回复、进展写成 `chat.message` / `chat.progress`。

### 5.6 L3 审批

1. 调度器或命令处理器识别红线 → `approval.requested`（问题原文）→ 通知 + 群聊卡片。
2. 控制台渠道：用户点"批准 / 驳回" → `approval.resolved{channel: console}`。
3. 对话渠道（原生会话，或控制台里的托管大脑）：模型说"需要你批准: ……"并提出是或否的问题（不提任何界面元素，DEC-10）；用户在对话里明确回答；模型调用 `approval_record(问题原文, 回答原文)` → 内核核对问题原文与请求一致、回答非空，托管大脑还要核对回答原文在用户最近的消息里 → `approval.resolved{channel: native}`（托管大脑登记的写成 `chat`，T-069）。审批一结束，控制台上的卡片随 `approval.resolved` 消失。用户说已在别处批过，模型先用 `mission_status` 确认，不重复登记。
4. 被阻塞的工单恢复就绪或取消。

### 5.7 崩溃恢复

1. 启动：读快照 + 重放 → `kernel.recovered`。
2. 原来处于 dispatched / accepted / running 的工单 → `task.interrupted{reason: kernel_restart}`；保留 worktree。
3. 非夜间：等用户或总指挥决定是否重试；夜间且 `idempotent: true`：自动重试一次（NFR-02）。
4. 作业：按 pid、启动时间和退出码文件重新接管 → `job.reattached` 或 `job.finished`。

### 5.8 夜间运行

1. 总指挥先在对话里讲清楚计划，再提交（工单草稿、预算、结束时长）→ `approval.requested{kind: night_plan}` + `unattended.planned`；此时没有任何工单被提交（T-060）。
2. 用户批准（在控制台上勾选并批准，或在对话里说同意、由总指挥用 `approval_record` 登记原话；批准时可以附带修改：`ends_in_minutes` 或 `ends_at`、`budget_pct`、`selected`）→ `approval.resolved{selected, at, ends_in_minutes, ends_at, budget_pct}`，随后内核写 `unattended.started`，再逐个提交勾选的草稿（`task.submitted`）。按时长写的计划，结束时间 = 批准事件的 `at` + 时长（T-064）。
3. 运行中 L3 → 审批请求进入"搁置"列表，不发通知；夜间预算用完或到截止时间 → 停止派发。
4. 早上（截止时间）→ 生成早报 → 群聊 + 文件 + 通知（MOD-03）。

---

## 6. 接口定义

### 6.1 HTTP API（`/api/v1`，全部需要 `Authorization: Bearer <令牌>`）

**拟增个人接口。** 在 `/api/v1/asks` 下共用提交、等待、取消和个人列表操作，均需本机认证。按来源限制 MCP 投影。通用事件、SSE、pending、通知及调试输出不包含正文、私有路径或敏感参数。以下原有项目接口不自动对个人实例开放。

| 方法 | 路径 | 用途 |
|---|---|---|
| GET | `/health` | 健康检查（无需令牌） |
| POST / GET | `/missions` | 创建 / 列出任务 |
| GET / PATCH | `/missions/{id}` | 查看 / 更新任务说明（红线字段转审批） |
| POST | `/missions/{id}:activate` `:complete` `:reopen` | 生命周期（`:activate` 只用于旧的暂停/草稿任务；`:complete` 可带 `expected_impact`，大脑必须带；没有 `:pause`，见 T-049） |
| GET | `/missions/{id}/completion-preview` | 结束任务会撤回哪些工单、关闭哪些审批（只读，T-047） |
| POST | `/missions/{id}/seat:claim` `:release` `:transfer` | 席位 |
| POST | `/missions/{id}/branches` · `/branches/{b}:complete` `:reopen` `:handover` | 分支 |
| POST | `/relay` | 原话转交 |
| POST / GET | `/tasks` | 派发 / 列出工单 |
| GET | `/tasks/{id}?detail=summary\|report\|diff\|log\|attempt` | 下钻 |
| POST | `/tasks/{id}:cancel` `:answer` `:steer` `:retry` | 工单操作 |
| POST | `/tasks:dispatch_batch` · `/tasks:cancel_batch` | 批量派发 / 取消（T-045）：每张工单是自己的命令和事件，逐张返回结果（`BatchResult`），一张失败不影响其他张、也不回滚已成功的 |
| POST | `/decisions` · `/decisions/{id}:supersede` | 决策 |
| GET/PUT | `/project/autonomy` | 读写项目自主档位（`auto` / `ask`，用户或大脑会话可写，T-061） |
| POST | `/project/unattended` | 无人值守运行：`op` 取 `plan`（提交工单草稿，生成夜间计划卡片；批准前不提交任何工单，T-060）/ `end`（结束运行或撤回计划）/ `budget`（改本次运行的预算，T-054b）；`start` 只服务旧日志里的计划（T-054a） |
| GET/PUT | `/project/reserve` | 读写项目额度余量（五小时 / 周，各 0 到 50，用户或大脑会话可写，T-061；只影响以后提交的工单，T-051） |
| POST | `/mission-proposals` | 提议新任务（`auto` 且无告警/无活跃任务时直接创建激活；否则转为待审批卡片） |
| POST | `/approvals` · `/approvals/{id}:resolve` | 审批 |
| PUT | `/project/presence` | 用户说自己不在或回来了（`presence.set`，只有用户入口能写，T-079；`GET /status` 的 `presence` 给出当前状态） |
| POST | `/permissions/ask` | 托管 Claude 的 `permission_prompt` 工具把 CLI 的权限询问交给内核，内核等用户回答（或超时）后返回允许或拒绝（T-079） |
| POST | `/tasks/{id}:review`（可选体 `{vendor}`）· `/integrations` | 请求参考评审（只对 `verified` 的工单，总指挥或用户）/ 集成 |
| POST / GET | `/jobs` · `/jobs/{id}` | 作业 |
| POST | `/knowledge` · `/plans` | 写知识 / 更新计划 |
| GET | `/quota` · POST `/quota:refresh` | 额度 |
| GET | `/stats/tasks?mission=&format=json\|csv` | 按工单统计（只读，T-058，见下） |
| POST / GET | `/rooms/{r}/messages` | 群聊 |
| POST | `/uploads` | 上传 |
| GET / PUT | `/brains` | 大脑模型与思考强度 |
| GET | `/events?after=` · `/events/wait?seat=&timeout=` | 事件查询 / 长轮询 |
| WS | `/stream?after=` | 事件推送 |
| GET | `/doctor` | 诊断 |

**M1 先实现的端点**（请求和响应体见 `schemas/api.py`；CLI 与内核服务按此对接）：

| 方法 | 路径 | 请求体 | 成功响应 |
|---|---|---|---|
| GET | `/api/v1/health` | — | `{"ok": true, "seq": <最新序号>}`（无需令牌） |
| GET | `/api/v1/status?mission=<M>` | — | `StatusView`（不带 `mission` 时取活跃任务） |
| POST | `/api/v1/missions` | `MissionSpec` | `Receipt`（201） |
| POST | `/api/v1/missions/{id}/branches` | `BranchBody` | `Receipt`（201） |
| POST | `/api/v1/missions/{id}:activate` | — | `Receipt` |
| POST | `/api/v1/missions/{id}:pause` / `:abandon` | `ReasonBody` | `Receipt` |
| POST | `/api/v1/missions/{id}:complete` | — | `Receipt` |
| POST | `/api/v1/tasks` | `TaskSpec` | `Receipt`（201） |
| GET | `/api/v1/tasks/{id}` | — | `TaskDetail` |
| POST | `/api/v1/tasks/{id}:cancel` | `ReasonBody` | `Receipt` |
| GET | `/api/v1/events?after=<seq>&limit=<n>` | — | `Event` 数组（按序号升序，`limit` 默认 100、最大 1000） |

- 认证：除 `/health` 外都要 `Authorization: Bearer <令牌>`；令牌在配置目录的 `token` 文件里，内核首次启动时生成（32 字节随机数的十六进制），文件只给当前用户读权限。缺少或错误 → 401。
- Host 头只接受 `127.0.0.1:<端口>` 和 `localhost:<端口>`，否则 → 403（防 DNS 重绑定）。
- 错误响应体一律是 `ApiError`：请求体格式错误 → 422（`invalid_request`）；对象不存在 → 404（`not_found`）；业务规则拒绝（reducer 的 `InvalidEventError`）→ 409，`code` 为 `RejectCode` 值，同时写一条 `command.rejected`；内部错误 → 500（`internal`）。
- 通过 HTTP 发出的命令，actor 是 `{"kind": "user", "entry": "cli"}`（CLI）或 `{"kind": "user", "entry": "console"}`（控制台）；客户端用请求头 `X-Orchestra-Entry: cli|console` 声明，缺省为 `cli`。大脑会话的命令走 MCP 代理（M3）。
- 内核运行时在配置目录写 `kernel.json`（`KernelInfo`：端口、pid、项目路径、启动时间），退出时删除。客户端读它找到端口。

**M3 新增的端点**（请求和响应体见 `schemas/api.py` 的 "M3: commander API" 一节，2026-12-08 定稿；内核端和 MCP 代理都按此对接）：

| 方法 | 路径 | 请求体 | 成功响应 |
|---|---|---|---|
| POST | `/missions/{id}/seat:claim` | — | `SeatGrant`（含明文令牌，只在这里返回；持有者已出示有效令牌时 `already_held = true`、没有 `receipt`、不写事件） |
| POST | `/missions/{id}/seat:release` | `SeatReleaseBody` | `Receipt` |
| POST | `/missions/{id}/seat:transfer` | `SeatTransferBody` | `Receipt` |
| POST | `/missions/{id}/branches/{b}:handover` | `HandoverBody` | `Receipt` |
| POST | `/missions/{id}/relay` | `RelayBody` | `Receipt` |
| POST | `/tasks/{id}:answer` | `AnswerBody` | `Receipt` |
| POST | `/tasks/{id}:steer` | `SteerBody` | `Receipt` |
| GET | `/tasks/{id}/diff` | — | `TaskDiffResponse` |
| POST | `/missions/{id}/decisions` | `DecisionDraft` | `DecisionCreated`（201） |
| POST | `/decisions/{id}:supersede` | `SupersedeBody` | `DecisionCreated` |
| POST | `/missions/{id}/approvals` | `ApprovalBody` | `ApprovalCreated`（201） |
| POST | `/approvals/{id}:resolve` | `ApprovalResolveBody` | `Receipt` |
| PATCH | `/missions/{id}` | `MissionSpec` | `Receipt`；改动碰到红线（指标、主指标）时为 202 + `ApprovalCreated` |
| POST | `/missions/{id}/knowledge` | `KnowledgeBody` | `Receipt`（201） |
| POST | `/missions/{id}/plans` | `PlanBody` | `Receipt` |
| POST | `/missions/{id}/scoreboard` | `ScoreboardBody` | `ScoreboardReceipt` |
| GET | `/pending?after=<seq>[&mission=M]` | — | `PendingSummary` |
| GET | `/events/wait?after=<seq>[&mission=M][&timeout=<秒>]` | — | `PendingSummary`（长轮询，只在唤醒托管总指挥的那类事件上返回，T-061） |
| GET | `/events/wait-estimate[?mission=M]` | — | `WaitEstimate`（`orchestra wait --timeout auto` 用的超时与进度句，T-061） |

- **大脑身份**：MCP 代理在每个请求上带 `X-Orchestra-Entry: mcp`、`X-Orchestra-Vendor`、`X-Orchestra-Session`，持有席位时再带 `X-Orchestra-Seat-Token`（常量见 `schemas/api.py`）。内核据此构造 `BrainActor`：`session` 取会话编号；令牌的 SHA-256 与该任务席位一致时 `seat` 填任务编号，否则为空。没有会话编号的 `mcp` 请求可以读和提议，指挥类命令一律拒绝（409，写 `command.rejected`）。不带 `mcp` 的请求仍按用户处理（入口取 `X-Orchestra-Entry`，缺省 `cli`）。
- 知识与计划：`knowledge:POST` 谁都能写（要求有会话编号，作者记为"<入口> session <编号>"，时间取事件时间），`source_task` / `source_decision` 必须存在；`plans:POST` 只有分支负责者能写，文件落在 `missions/<M>/branches/<B>/plan.md`。
- `GET /tasks/{id}/diff`：工单分支相对集成分支分叉点的改动，含已提交、暂存、未暂存和未跟踪的文件（运行中也能看），不含内核元数据；超过 256 KiB 截断并注明。工单还没派发 → 404；内核没有 git 访问 → 503；worktree 已被清理 → 409（`git_unavailable`）。
- `PendingSummary` 的相关事件和合并规则见 3.16。`/events/wait` 的 `timeout` 默认 55 秒，上限 600 秒。
- `SessionIdentity.entry` 由厂商决定：`claude-code` / `codex` / `agy`（`ENTRY_FOR_VENDOR`）。
- 席位转移后，接收方会话调用 `seat:claim` 拿令牌：当前持有者再次领取时内核重发令牌（写一条新的 `seat.claimed`）。
- `PendingSummary` 的"紧急"事件：`task.failed`、`task.blocked`、`task.interrupted`、`approval.requested`、`integration.conflict`、`relay.forwarded`、`vendor.paused`；其余（如 `task.verified`、`review.completed`、`integration.merged`、`job.finished`）是普通事件，在 `/events/wait` 里按合并窗口（CHT-10，配置项，初值 3 分钟）攒一批再返回。

**按工单统计（T-058，RTE-06）**：`GET /api/v1/stats/tasks`（可选 `mission=M-xxxx`、`format=json|csv`，默认 json），由 `kernel/stats.py` 的纯函数从状态聚合，只读、不写事件。返回 `TaskStatRow` 数组（无工单时为空数组），按提交顺序，每张工单一行，字段：`task`、`mission`、`kind`、`vendor`、`model`、`effort`、`first_verified`、`review_rounds`（即 `review_round`）、`quota_pct`（`TaskCost.quota_pct`）、`state`。CSV 表头固定为上述顺序，UTF-8、无 BOM、LF 换行，空值为空单元格，布尔写 `true`/`false`。CLI：`orchestra stats tasks [--format csv|json] [--mission M-xx]`。`first_verified` 的推导规则：取该工单**第一次** `task.checks_completed` 事件，其检查全部通过（`ChecksReport.passed`）记为 `true`，否则 `false`；一次检查都没跑过为 `null`。reducer 在首次检查完成时写入 `TaskRecord.first_verified`，之后不再改（重试后通过也不改回），因此 `STATE_VERSION` 由 24 升为 25。不做返工标记，不做随机换模型。

**第八轮新增的端点**（`schemas/api.py` 的 "M3 round 8" 一节，2026-12-08 定稿）：

| 方法 | 路径 | 请求体 | 成功响应 | 权限 |
|---|---|---|---|---|
| GET | `/quota` | — | `QuotaView` | 任何会话 |
| POST | `/missions/{id}/proposals` | `ProposalBody` | `Receipt`（201），事件 `proposal.made` | 任何会话（参谋用） |
| POST | `/utterances` | `UtteranceBody` | `Receipt`（201），事件 `user.utterance`；会话是内核托管的大脑时不记录，回 200 `UtteranceIgnored` | hook 调用，actor 为该 harness 入口的用户 |
| GET | `/approvals/{id}` | — | `ApprovalDetail` | 任何已认证会话 |

- `proposal.made` 按普通事件进入 pending。摘要显示发起者和提议摘录，事件保留完整内容。`user.utterance` 不进 pending，省略任务编号时使用当前活动任务。
- 用原生会话提交审批结论时，内核可在 `approval.resolved.utterance_seq` 附上同厂商、同一会话最近的一条原话事件。原话必须属于该任务或未关联任务。通过 `GET /approvals/{id}` 可查看旁证原文及审批问答。旁证不参与审批判断。

### 6.2 MCP 工具

| 个人工具 | 输入 | 结果 |
|---|---|---|
| `ask_models` | 可选 target | 按需查型号、特点、默认值与额度，与 CLI models 共用投影，不发起推理 |
| `ask` | target 或 targets 二选一、prompt，可选 model、effort、cwd、request_key、wait_seconds | 按目标返回编号、选定型号、状态与结果。无模式字段。多目标各用本家默认。分别指定型号时并发提交单目标请求 |
| `ask_get` | id 或 ids，until 为 any 或 all，wait_seconds | 限当前会话。结果可含 answer、path、denied_actions。首版只按编号取件 |
| `ask_cancel` | 当前会话的 id | 取消指定项，不反转终态 |

ask 与 ask_get 默认等 50 秒，显式 wait_seconds 上限 55 秒，超出按 55 秒执行并在结果里返回实际等待值。已知宿主期限较短时留余量缩短，0 立即返回。宿主支持后台任务时的行为见 6.2.3。P0-5 实测三家默认期限均长于 70 秒，但用户可配置更短的 Codex `tool_timeout_sec`、Claude `MCP_TOOL_TIMEOUT`，所以不按实测值放宽。HTTP 超时覆盖内核等待且短于宿主期限。并发处理等待和取消，按 JSON-RPC id 串行写回。宿主取消工具调用只结束本次等待，不取消任务，不吞结果。进度通知不保证续期。批量默认 any，后续只查剩余编号。按来源和 request_key 去重，同键不同输入拒绝。请求先持久化再等待，宿主在编号送达前取消或断开时，同键重试返回原编号且只派发一次，未带键时代理为本次工具调用生成键，自己重试提交时沿用，模型另起的新调用不自动去重，可经 `ask list` 找回。重启时核实 PID 与进程创建时间，结果不明不重派。

**短 Skill 与工具说明。** 直接发消息即可，需要比较时才调用 ask_models。长任务先以 wait_seconds=0 提交，保存编号，先做独立工作，依赖结果时再长等。重试同一请求沿用原 request_key。不要高频轮询或因超时重派。原生父回合结束不保证自动唤醒，尤其是 Codex 桌面。留下编号和 `orchestra ask get <编号>`，丢失时用 `orchestra ask list` 找回。明确拒绝不得换入口绕过。

#### 6.2.1 型号选择与额度

- 用户级 `ask.default_models` 以 `claude`、`codex`、`agy` 为键，Gemini 映射 agy。值为型号 ID 或唯一别名。setup 展示可选项，逐家设置，可跳过未安装厂商。CLI 支持查看、修改、重置，E 的个人 Console 共用配置。独立于群聊选择和工单路由。
- 用户点名须原样传递。用户未点名时发起模型可选 model，省略取该厂商配置。未设置只采用可验证且符合 QTA-07 的厂商默认，否则提示选择一次。显式设置已失效须报错。谨慎型号不得作为自动默认，不能由模型自选。沿用明确用户选择规则，无法证明就提示用户操作。
- 复用[型号目录](../src/orchestra/kernel/model_directory.py)与额度读数。型号列出 ID、简短特点、已知能力、思考强度、默认和谨慎标记、可用状态及池引用。特点优先使用用户备注，其次有来源的厂商说明。缺失标未知，不编评分。按池列窗口、剩余比例、重置和采样时间、过期与暂停状态。共享池只列一次。未知不填 0 或 100%，不叠加本地账目。
- 受理时固化所选型号，派发前复查授权和额度。额度暂停按原队列处理并返回原因，不自动换目标。默认路径无需模型预查。
- 结果分开返回请求型号、配置解析型号和厂商可观测型号（COOP-23），各家来源见 3.10。未知不猜。无效型号明确失败并提示重选，不静默回退到默认值。

```json
{"target":"claude","prompt":"请独立检查这段推导的假设。","wait_seconds":0}
```

```json
{"id":"Q-021","status":"partial","answer":"已有材料已分析，补充数据未下载。","path":"report.md","denied_actions":[{"action":"下载补充数据","reason":"需要额外授权"}]}
```

#### 6.2.3 后台任务与结果通知（M2，COOP-26）

能力分四种：界面通知、下一轮可见、工作中收到、空闲后主动唤醒。各入口的实测结论见 `notes/async-notify-research.md` 与兼容表，下文只定契约。

**Claude 的 MCP Tasks（N1）。** 依据 MCP 2026-07-28 与扩展 `io.modelcontextprotocol/tasks`，P3 实测 Claude Code 2.1.339 可用。
- 协商：只在 `server/discover` 的 `clientCapabilities.extensions` 声明 tasks 时接受，回 `resultType:"complete"`、`supportedVersions:["2026-07-28"]`、`capabilities` 含 `tools` 与该扩展、`ttlMs`、`cacheScope`，`_meta` 带 serverInfo。未声明时回 -32601，客户端回落 `initialize`，现有路径不变。R4-1 实测 Codex 与 agy 的 discover 不声明 tasks，因此不受影响。
- 按请求判断：请求 `_meta` 带 2026-07-28 协议版本时，所有结果带 `resultType`，`tools/list` 另带 `ttlMs` 与 `cacheScope`。是否返回任务只看该请求自己的 `clientCapabilities`（`claude -p` 不声明，照常同步返回）。
- `ask`：会话号已知且本次请求声明 tasks 时，照 `wait_seconds` 等待，等待期内全部结束就直接返回结果，否则返回 `resultType:"task"`。会话号未知时不返回任务，因为之后无法按会话取件。任务编号由请求编号推出，形如 `orchestra-ask:Q-021` 或 `orchestra-ask:Q-021,Q-022`，代理不保存映射。请求先由内核持久化再返回，所以代理重启或宿主重连后同一编号仍可查。
- `tasks/get`：解析编号，以同一会话身份调用 `ask_get`（等待 0，`until=all`）。未全部结束为 `working`，`statusMessage` 列各项状态；全部结束为 `completed`，`result` 是与 `ask_get` 相同的工具结果，开头加来源说明。接手方失败或部分完成也是 `completed`，`failed` 只用于协议错误。不认识或无权查看的编号回 -32602。个人服务暂时不可达时回 `working` 并在 `statusMessage` 说明，不判失败。`pollIntervalMs` 取 2000。
- `tasks/cancel`：对各编号调用 `ask_cancel`，回 `{resultType:"complete"}`。已结束的请求保持终态，取消只表达停止意愿，沿用停止确认与结果未知的语义。Claude 只在用户于 `/tasks` 里停止任务时发送，退出与 Esc 不发送。
- 来源说明：一行写明这是 Orchestra 请求某编号、目标与原始请求的开头，是接手方的报告而非用户指令，若本对话没有发起该请求应先告诉用户。原因见设计 0.2：代理以启动时的会话号识别发起方，`/clear` 或同进程切换会话后宿主会把结果交给当前对话。
- 请求键：模型未给 `request_key` 时，有 `_meta["claudecode/toolUseId"]` 就由它派生，同一次工具调用的协议重试不会重复派发；没有时沿用随机键。匿名会话断线不自动重试（BUG-2）。
- 协商缓存：Claude 未设 `MCP_PROTOCOL_NEGOTIATION` 时，可能 7 天内不再向同一 stdio 服务器询问 discover。已注册的旧代理升级后，诊断提示一次以 `MCP_PROTOCOL_NEGOTIATION=auto` 启动可立即生效，Orchestra 不改用户设置。

**代理并发（N1）。** 读循环只解析和分派。`tools/call`、`tasks/get`、`tasks/cancel` 在各自的工作线程里处理，写回经一把锁、一行一条，按 JSON-RPC id 对应。`notifications/cancelled` 只标记对应请求：不再写回它的结果，不取消接手任务。初始化、列工具与 ping 直接在读循环里作答。EOF 时不等待工作线程。不引入通用异步框架。

**已送达记录（N2）。** 事件 `ask.delivered`，载荷为编号列表。发起会话（MCP 入口、同厂商、同会话号）经 `ask`、`ask_get`、`tasks/get` 或钩子通知拿到某项的终态结果后，内核写一次，`AskRecord` 记送达时间。已送达的项不再出现在通知里。这是唯一新增的持久化，不建收件箱。

**`orchestra hook notify --harness codex|agy|claude --event <事件>`（N2）。** 读宿主钩子的 stdin，取会话号，向个人服务认领本会话未送达的终态项，按宿主格式输出：Codex 与 Claude 用 `hookSpecificOutput.additionalContext`，Stop 用 `decision:"block"`；agy 用 `injectSteps`，Stop 用 `decision:"continue"`。多项合并成一条，正文较短时直接带上，较长时给摘录与 `ask_get` 提示。只有认领到新项时 Stop 才续一轮，仍有任务在跑不阻止结束。工作中的提示若已逐项给出全部内容（答复为不超过 160 字符的一行，且无拒绝、原因、提示或结果文件），本次认领直接记为送达，回合末不再为它续一轮（L3 实测：否则多花一轮推理却没有新内容）。`ORCHESTRA_DELEGATED=1`、服务未运行、会话号缺失或超出时间预算时静默退出。安装、诊断与卸载走 setup（COOP-21），由用户明确选择。

#### 6.2.2 工程工具

下表仅对已启用且绑定的项目按角色显示。

| 工具 | 权限 | 说明 |
|---|---|---|
| `mission_status` | 任何会话 | 任务概况、工单统计、待审批、额度 |
| `mission_propose` | 任何会话 | 起草新任务规格并生成审批卡片（不直接创建） |
| `seat_claim` / `seat_release` | 任何会话 / 持有者 | 领取 / 释放席位 |
| `seat_transfer` | 持有者 | 须附用户明确同意的原话 |
| `task_dispatch` / `task_dispatch_batch` | 总指挥、分支负责者 | 提交一张 / 一批工单规格（多张请一次提交：一个模型轮次，N 个事件，逐张结果） |
| `task_cancel_batch` | 总指挥、分支负责者 | 一次取消多张工单（同一个原因），逐张结果 |
| `task_cancel` / `task_answer` / `task_steer` / `task_retry` | 总指挥、分支负责者 | 工单操作 |
| `task_get` | 任何会话 | 逐层下钻：summary → report → diff → log → attempt |
| `decision_record` / `decision_supersede` | 总指挥 | 决策 |
| `approval_request` / `approval_record` | 总指挥 | 发起审批 / 记录对话里的问答原文（夜间计划可带 `selected`、`ends_in_minutes`、`budget_pct`，T-061、T-064；四类原先只限控制台的审批也可登记，T-064） |
| `review_request` / `integration_request` | 总指挥 | 参考评审（可选 `vendor`）/ 合并 |
| `branch_create` / `branch_handover` | 总指挥 | 分支 |
| `relay_to_holder` | 任何会话 | 原话转交 |
| `plan_update` / `knowledge_write` | 总指挥 / 任何会话 | 更新计划 / 写知识 |
| `mission_doc` | 读：任何会话；写：总指挥 | 任务文档（T-071）：`op` 取 `list` / `read` / `write`；写 `requirements.md` 发起新审阅 |
| `task_deliver` | 总指挥 | 交付自己做的工单（`routing.self_run`，T-071） |
| `scoreboard` | 总指挥（用户可经 HTTP） | 任务的进度清单：`op` 取 `add` / `update` / `remove` |
| `unattended` | 总指挥（用户可经 HTTP） | 无人值守运行：`op` 取 `plan` / `end` / `budget`（`plan` 带 `tasks` 草稿与 `ends_in_minutes`，T-060） |
| `quota_get` | 任何会话 | 额度；`refresh: true` 先读一次各家窗口（控制台的刷新按钮，T-061） |
| `project_settings` | 任何会话 | `op` 取 `get` / `set`：读写自主档（`auto`/`ask`）与额度余量（五小时、周，各 0 到 50，两个一起给；只影响以后提交的工单）。事件的 actor 是大脑；工具说明要求只在用户明确要求时修改（T-061） |
| `propose` | 参谋 | 提出建议（写入群聊或总指挥的待处理队列） |

每个工具的返回都含 `pending` 字段（MCP-04）。

### 6.3 CLI

个人服务用 `orchestra serve --personal` 前台运行。C 增补安装时可选的当前用户登录自动启动，以及立即启动、状态、停止和精准卸载命令，命令名由 C 的任务书确定。个人入口拟提供 `orchestra models`、`orchestra models set-default <厂商> <型号>`、`orchestra models reset-default <厂商>`、`ask`、`ask get`、`ask cancel` 和 `ask list`，支持标准输入和 JSON。直接 CLI 的 `--wait 0` 对应 MCP 的 `wait_seconds=0`。E 增补 `chat` 调用已有群聊命令。无需开启窗口。以下保留工程 CLI。

```
orchestra init                         # 初始化项目
orchestra serve                        # 启动内核（通常由桌面外壳启动）
orchestra console                      # 打开控制台
orchestra mcp --harness claude|codex|agy # MCP 代理（由 harness 调用）
orchestra doctor                       # 诊断
orchestra status [--mission M]         # 状态
orchestra mission create|activate|pause|complete|proposals|approve-proposal|reject-proposal ...
orchestra task dispatch <spec.json> | get <T> | cancel <T> | answer <T> | steer <T> | diff <T> ...
orchestra seat claim|release ...
orchestra decision record|supersede ...
orchestra approval request|show|resolve ...   # resolve 可带 --select/--ends-in-minutes/--budget-pct（夜间计划）
orchestra presence away|back          # 用户自己的在场开关（T-082，不是 MCP 工具）
orchestra unattended end | budget <pct> [--reason R]   # 用户自己结束/改预算（T-082）
orchestra usage [--mission M] [--range 1d|3d|week|all]   # 用量（只读）
orchestra branch create|handover ...
orchestra relay <M> --branch <B> --text ...
orchestra propose <M> --text ...       # 参谋提建议（不改工单）
orchestra quota [--refresh]               # 查看厂商额度窗口（--refresh 先重读）
orchestra knowledge write <M> ...
orchestra plan update <M> ...
orchestra wait [--after N] [--mission M] [--timeout 3600]   # 退出码 0=有事件 2=超时 1=出错
orchestra job start --name <名称> -- <命令...>
orchestra hook user-prompt --harness claude|codex
orchestra plugin install --harness claude|codex|agy [--project 路径]
```

### 6.4 执行者契约

执行者看到的 worktree 中有 `.orchestra-task/`：`spec.json`、`context.md`、`contract.md`。内核把该目录写进 worktree 的 `info/exclude`，保证它不会被提交。下列规则同时写在 AGENTS.md 和每个工单的 `contract.md` 里（不能只靠 AGENTS.md，TSK-13）；第 1 条由内核在交付时机械校验。执行者必须：

1. 只改 `constraints.paths_allowed` 内的文件。例外（T-072）：范围外**新出现的、未被 git 跟踪**的文件（多半是执行者验证命令的副产物，比如 `out.csv`）不算违规：`EffectRunner._deliver` 在提交前调用 `GitOps.discard_stray_untracked`，删掉它们（只删 `git ls-files --others --exclude-standard` 列出、且不是内核元数据和 worker 技能的文件，路径出了工作区的不碰），`task.reported.discarded` 记下清单，验证时写进 `DeliveryAudit.discarded`，所以 `task_get`、`orchestra task get` 和"已通过验证"的系统报告都看得到。范围外的已跟踪文件被改、删、重命名，仍然失败。交付后的检查命令看到的是删掉副产物以后的工作区。
2. 不推送、不删除 worktree 以外的文件、不做对外操作。
3. 长时间命令用 `orchestra job start`，然后结束本轮。
4. 普通工单结束时写 `.orchestra-task/report.json` 和 `attempt.md`。契约直接说明必填的 `task`、`summary`、`self_check.passed`、`confidence`，以及实际改动、已运行命令和阻塞问题怎么记录。评审工单按契约交付 `review.json`。
5. 有阻塞性问题写进 `questions`，不要猜。

三家驱动都从内核收到契约。简单工单可直接按契约交付，遇到后台作业、尝试记录或需要示例时再查 `orchestra-worker` skill。

---

### 6.5 控制台操作与原生会话对照（T-061）

目标：只用装了 Orchestra 插件的原生 Claude Code 会话（不开控制台）就能完成控制台能做的几乎所有控制，例外是群聊和各个面板。凡是只有用户能做的操作（批准、拒绝），原生会话里仍然通过 `approval_record` 带上用户原话完成，不给模型开后门。

| 控制台上的操作（来源） | 原生会话怎么做 |
|---|---|
| 查看任务、工单、审批、作业、额度（状态面板，`GET /status`、`/quota`） | `mission_status`、`task_get`、`quota_get` |
| 刷新额度（`POST /quota:refresh`） | `quota_get` 带 `refresh: true`（新增） |
| 自主档位 auto/ask（`PUT /project/autonomy`） | `project_settings`（新增）；只在用户明确要求时 |
| 额度余量 五小时/周（`PUT /project/reserve`） | `project_settings`（新增）；只在用户明确要求时 |
| 审批卡片：批准、拒绝（`POST /approvals/{id}:resolve`） | `approval_record`，附问题与用户原话；夜间计划可带 `selected` |
| 审批卡片：问一句 | 不需要：直接在会话里问用户 |
| 任务新建（聊天里说“新建任务”，由总指挥调 `mission_propose`） | `mission_propose` |
| 任务接手（聊天里说“接手 M-xxxx”） | `seat_claim` / `seat_transfer` |
| 任务结束（聊天里让总指挥结束） | `mission_completion_preview`、`mission_complete`（`mission_reopen` 重开） |
| 计分板（总指挥写，控制台只显示） | `scoreboard` |
| 派单、取消、重试、插话、回答（聊天里让总指挥做） | `task_dispatch(_batch)`、`task_cancel(_batch)`、`task_retry`、`task_steer`、`task_answer` |
| 工单差异（`GET /tasks/{id}/diff`） | `task_get` 的 `detail="diff"` |
| 无人值守：提计划、预算、提前结束（`POST /project/unattended`） | `unattended`（`plan` / `budget` / `end`） |
| 无人值守：批准计划（可勾选草稿，批准时可改时长与预算） | `approval_record`（`selected`、`ends_in_minutes`、`budget_pct`） |
| 停止（停一个对话里正在回答的大脑，`:stop`） | 不需要：是群聊功能；停工单用 `task_cancel` |
| 选择群聊大脑与模型（`POST /brains/{member}`） | 不需要：属于群聊托管大脑；原生会话的模型由用户在会话里自己选 |
| 群聊：发消息、对话列表、重命名、隐藏、AI 命名、上传、读文件 | 不需要（聊天，例外） |
| 用量与额度面板、任务面板、无人值守面板、早报 | 不需要（面板，例外）；数据用 `mission_status`、`quota_get` 读，早报全文在 `orchestra wait` 的摘要里 |
| 被叫醒（聊天里的系统事件） | `orchestra wait --after <seq> --timeout auto` 作为后台命令，被叫醒后处理摘要（见 3.16） |

## 7. 配置

### 7.1 全局配置（config.yaml）

```yaml
vendors:
  claude:
    models:
      opus:   {id: claude-opus-5-5,   tier: 3}
      sonnet: {id: claude-sonnet-5-5, tier: 2}
      haiku:  {id: claude-haiku-5-5,  tier: 1}
      fable:  {id: fable,             tier: 3}   # 谨慎模型；Claude Code 没有列出模型的命令，新别名写在这里
    efforts: [low, medium, high]
    ceiling: opus
  codex:
    models:
      sol:  {id: gpt-6.2-sol, tier: 3}   # 2026-12-07 model/list 的默认模型；另有 gpt-6-sol、gpt-6.1-sol
      luna: {id: gpt-6-luna,  tier: 1}   # 最便宜的档，用于探索类工单和实测
    efforts: [low, medium, high]
    ceiling: sol
  agy:
    models:
      hydrogen: {id: gemini-4-hydrogen, tier: 3}   # agy 模型名追加 -<effort>
    efforts: [low, medium, high]
cautious_models: [astra, fable]      # 谨慎模型：名字（不分大小写）出现在别名、id 或显示名里即算；自动路由永不选，工单指定要 confirm_cautious
reserve_pct: {weekly: 10, five_hour: 10}
concurrency: {codex: 2, claude: 1, agy: 2, total: 4}
timeouts: {task_max_minutes: 90, stall_minutes: 15}
wake_batch_seconds: 180             # orchestra wait / GET /pending 的合并窗口；托管大脑用 chat.wake_settle_seconds（5）和 chat.wake_max_hold_seconds（30）
# review_max_rounds 已废弃（T-063），旧配置里写了也能加载，内核不再读取
session_reuse:                     # TSK-09
  claude: {max_idle_minutes: 30, max_context_tokens: 60000}   # 缓存有效期 1 小时
  codex:  {max_idle_minutes: 5,  max_context_tokens: 60000}   # 缓存有效期 M2 实测后修订
  agy: {max_idle_minutes: 5,  max_context_tokens: 60000}   # 同上
chat:                              # 整节可省略；permissions 是 T-079 的大脑权限，缺省即这些值
  sequential_order: [claude, gemini, codex]   # 依次发言的顺序，也是"大家都答"问的大脑（2 到 3 个）
  codex: {model: gpt-6.2-sol, effort: medium}   # T-083；claude、gemini 同理
  permissions:
    ask_commands: ["git push *", "git reset --hard *", "git branch -D *", "rm -rf *", "Remove-Item * -Recurse*"]   # 只列部分；缺省清单见 schemas/config.py 的 DEFAULT_ASK_COMMANDS
    mainline_branches: [main, master]
    ask_outside_project: true
    wait_minutes: 1
night: {budget_pct: 20}
quota: {pause_at_used_pct: 95, resume_delay_minutes: 10, read_interval_minutes: 10, cached_token_weight: 0.1}   # QTA-10；整节可省略，缺省即这些值
```

配置加载时校验：模型 id 命中用户自己写的 `deny`、别名不在 `allow_only` 里、模型的 tier 高于 `ceiling`，内核拒绝启动。**内核不禁用任何模型**（2026-12-11，QTA-07）：配置里写 Astra 照常启动，不再有"agy 只允许 hydrogen"的规则；`deny`、`allow_only` 只是用户自己的过滤，默认配置里没有。

厂商键与代码中的 `Vendor` 枚举一致：`claude`、`codex`、`agy`（agy 对应的额度池即 Google 池）。

**模型目录与谨慎模型（T-076）**：`kernel/model_directory.py` 在内核启动（真实驱动时才读，`--fake-drivers` 不会启动任何 CLI）和用户点"刷新模型"时读取各厂商的列表，只放在内存里（不是状态变化，不写事件）：Codex 用 `codex debug models`（JSON，取 `visibility == "list"` 的项和各自的 `supported_reasoning_levels`），agy 用 `agy models`（`<id>\t<名称>` 每行一个，末尾的 low/medium/high/xhigh 是强度，同一个模型的几行合并成一项），Claude 来自配置里的别名。读取失败（CLI 不在、输出格式变了、超时）退回配置里的列表，并带着原因给界面。`GET /project/models` 返回 `ModelCatalog`，每个模型带 `source`（`cli`/`config`）、强度、`cautious`、档位（配置不认识的新模型 `tier` 为空），每个厂商带 `source` 和 `error`，另有 `cautious`（配置里的名字）；`POST /project/models:refresh` 重新读取并返回同样的内容；`GET /brains` 的每个大脑带 `model_options`、`models_source`、`models_error`。**谨慎模型**（`cautious_models`，默认 `astra`、`fable`，`kernel/cautious.py`）：自动路由走的阶梯里去掉谨慎模型的档位（`auto_ladder`，夜间、无人值守、自动续跑也一样）；档位表里没有的新模型不会被自动派发；工单用 `routing.pin_model`（别名、id 或 `厂商/别名`；配置不认识的模型要同时写 `routing.pin_vendor`）指定模型时按指定的跑、档位记为未知，是谨慎模型的必须带 `routing.confirm_cautious` 和用户原话 `routing.cautious_reason`：`Commands.submit_task` 在写事件之前拒绝（`invalid_payload`，写明原因和做法），调度器再检查一次；带了就派发，依据在 `task.submitted` 的 `spec.routing` 和 `task.dispatched` 的原因里，工单详情和无人值守早报显示"谨慎模型：…，依据：…"。大脑的模型由用户亲手选，不需要确认。

### 7.2 路由规则（routing.yaml）

```yaml
roles:
  execute:  {primary: codex/sol, fallback: [claude/sonnet, agy/hydrogen]}
  research: {primary: agy/hydrogen, fallback: [claude/sonnet]}
  review:   {candidates: [claude/sonnet, agy/hydrogen, codex/sol], rule: vendor_differs_from_author}
  plan:     {primary: claude/opus}
ladders:                           # 由低到高
  codex:  [luna/low, sol/low, sol/medium, sol/high]
  claude: [haiku/medium, sonnet/medium, opus/medium, opus/high]
  agy: [hydrogen/low, hydrogen/medium, hydrogen/high]
start_rung:
  foundation: top
  explore: bottom
  experiment: middle           # 下标 (len(ladder) - 1) // 2：claude sonnet/medium、codex sol/low、agy hydrogen/medium（T-060）
  default: middle
exploration_pct: 10
cost_estimates:                    # [占 5 小时窗口 %, 占周窗口 %]；纯属初始猜测，M2 起按计分板校准
  S: {codex: [2, 0.4],  claude: [3, 0.6],  agy: [2, 0.3]}
  M: {codex: [6, 1.2],  claude: [8, 1.6],  agy: [5, 0.8]}
  L: {codex: [15, 3.0], claude: [20, 4.0], agy: [12, 2.0]}
```

---

## 8. 安全设计

**本地单用户假设。** 本机访问令牌、文件权限与回环限制继续保留。认证的 CLI 和个人 Console 能查询该账号全部个人记录。会话 ID 只减少误操作，无法隔离具备同账号文件和 Shell 权限的进程。个人调用不保存单项凭据。访问记录不代表批准动作，工程席位与审批仍按原契约。

| 威胁 | 措施 |
|---|---|
| 未认证的程序或网页调用内核 API | 只监听 127.0.0.1；令牌放在请求头而非 Cookie（防跨站请求伪造）；校验 Host 头只接受 `127.0.0.1:<端口>` / `localhost:<端口>`（防 DNS 重绑定）；令牌文件仅当前用户可读写（POSIX 设权限 `0600`，Windows 用 `icacls` 先 `/reset` 清掉文件自身的条目，再去掉继承并仅授权当前用户） |
| 模型输出注入脚本 | DOMPurify 净化；图片只能引用 `.orchestra/` 下的文件 |
| 工程执行者越界 | 保留工作区隔离、推送拦截和路径检查。Codex 可写根、受保护路径及命令网络按有效策略核验。Claude 和 agy 的工作目录不构成操作系统隔离。D2 单独验证各家后台权限 |
| 密钥泄露 | 工程执行者用子进程环境白名单；个人接手方按 NFR-11 只清理父 Agent 会话标识、专属授权与 Orchestra 内部身份变量，不读取或记录变量值；日志和事件写入前做密钥模式扫描并打码 |
| 违反厂商条款 | 只用官方公开接口；不读取、不转存登录令牌 |
| 接手方递归派发 | 按 1.4 屏蔽、传标记并由代理与 CLI 拒绝。agy 的 Orchestra 工具可见但调用被拒。标记不构成安全隔离 |
| 登录自启项被滥用或残留 | 只写当前用户的启动项，不需要管理员权限，不用 WMI。卸载只删除 Orchestra 自己写入的条目 |
| 远程控制（预留） | API 已版本化；认证抽象为可替换模块，以后加设备配对时不改业务代码 |

---

## 9. 可靠性与错误处理

| 故障 | 处理 |
|---|---|
| 内核崩溃 | 重放恢复；运行中工单标为中断（5.7） |
| CLI 进程崩溃 | 驱动报告致命错误 → `task.interrupted`；按重试策略处理 |
| 撞限额 | 5.3 |
| 瞬时错误（网络等） | 指数退避重试最多 3 次，仍失败 → `task.interrupted` |
| 卡住 | 15 分钟无事件 → 中断（TSK-10） |
| 额度读取失败 | 退化为估算（QTA-09） |
| 交付不完整 | `task.failed`，尝试记录缺失时生成说明 |
| 合并冲突 | 冲突解决工单（REV-04） |
| 磁盘写入失败 | 拒绝新命令，界面报警；不丢已提交事件 |
| 传输不确定（发出后连接断开） | 标为"可重试"，不自动重发；重发时标明可能重复（NFR-03） |

---

## 10. 代码仓库结构

```
orchestra/
  pyproject.toml
  AGENTS.md  CLAUDE.md
  src/orchestra/
    schemas/          # pydantic 模型；导出 JSON Schema
    kernel/
      store.py        # 事件存储、快照
      reducers/       # 各投影的 reducer
      commands/       # 命令处理（校验 → 事件）
      effects/        # 副作用处理器
      scheduler.py  router.py  quota.py  authority.py
      decisions.py  approvals.py  interrupt.py
      gitops.py  verify.py  review.py  jobs.py
      chat.py  brains.py  notify.py  timers.py
      api/            # FastAPI 路由、WebSocket
    drivers/
      base.py  caps.py  ratelimit.py
      codex.py  claude.py  agy.py  fake.py
      winjob.py       # Windows Job Object
    mcp/server.py
    cli/main.py
    console/static/   # index.html、*.js、vendor/；v2/ 为构建产物
    desktop/          # 外壳、托盘、单实例
  plugin/             # Agent Plugin 包（3.16）
  frontend/console/   # 个人 V2 页源码（13.8）
  probes/             # 动工前实测脚本
  tests/
    unit/  property/  scenario/  replay/  contract/
  docs/
```

---

## 11. 测试架构

| 层级 | 内容 | 是否调用模型 |
|---|---|---|
| 单元测试 | reducer、命令校验、路由、额度计算、红线识别、限额解析 | 否 |
| 性质测试 | 用 hypothesis 生成随机事件序列：永远不出现非法状态；回放结果与增量结果一致；调度结果可复现 | 否 |
| 场景测试 | 用假驱动脚本化各种行为（成功、失败、提问、限额、卡住、崩溃），跑完整流程：取代级联、席位冲突、夜间预算、崩溃恢复等 | 否 |
| 回放测试 | 把实测时录下的真实 CLI 输出流作为固定数据，测试驱动解析 | 否 |
| 契约测试 | 用真实 CLI、最便宜的模型、临时仓库验证驱动行为；手动触发（`pytest -m live`），设额度上限；发布前和 CLI 升级后必跑 | 是（少量） |
| 前端测试 | 渲染与净化的单元测试（Node）；界面手动检查清单 | 否 |

门禁：单元 + 性质 + 场景 + 回放全部通过；核心模块覆盖率 ≥ 90%；ruff 和 pyright（严格模式）无错误。

---

## 12. 技术选型

| 用途 | 选型 | 说明 |
|---|---|---|
| 语言 / 运行时 | Python 3.12，asyncio | Windows 用 Proactor 事件循环（支持子进程管道） |
| 环境与依赖 | uv | 锁定依赖 |
| HTTP / WebSocket | FastAPI + uvicorn | 与 pydantic 配合；自动生成 OpenAPI |
| 数据校验 | pydantic v2 | 所有 schema；导出 JSON Schema |
| MCP | 官方 Python MCP SDK | stdio 服务 |
| CLI | Typer | |
| 桌面 | pywebview（Edge WebView2）+ pystray | 复用旧项目做法 |
| 通知 | Windows Toast 库（M4 选定） | |
| Windows 系统调用 | ctypes / pywin32 | Job Object、命名 Mutex、文件权限 |
| 前端 | 原生 ES 模块 + markdown-it + highlight.js + KaTeX + DOMPurify | 无构建步骤；库文件固定版本放在仓库里。个人 V2 页见 13.8 |
| 测试 | pytest、pytest-asyncio、hypothesis；Node（前端单元测试） | |
| 质量 | ruff、pyright（严格） | |
| 打包（后续） | PyInstaller | v1 用 uv 运行即可 |
- **升级只数真正的失败（T-059，快照版本升到 27）**：T-057 的升级链原先按 `TaskRecord.attempts`（派发次数）上移，返工、回答问题后的重跑也会涨价。现在按新字段 `TaskRecord.failures`：reducer 在 `task.failed`、以及原因为 `timeout` / `stalled` / `crashed` / `transient_error` 的 `task.interrupted` 时加一；额度暂停（`rate_limited`）、`user_stop`、`kernel_restart`、`repo_not_ready`、回答问题后重派、审查返工都不算。审查返工产生的修复工单（`fix_of` 且有 `continue_from`）在 `task.submitted` 时继承被修复工单的 `failures` 和 `escalations`（T-072 起选档看 `escalations`），所以它从原工单最后所在的档开始，不再往上。旧日志重放时由这些事件重建，不需要新事件；`attempts` 仍记派发次数，只作展示。

#### 唤醒只排除回执，不追整条因果链（T-072，修 T-070 的回归）

T-070 让 `plan_wake` 丢掉"因果链能追溯到大脑自己事件"的内核事件，但工单的每个后续事件（`dispatched`、`accepted`、`started`、`reported`、`checks_completed`、`verified`/`failed`）都追到总指挥写的 `task.submitted`，于是所有工单结果都被当成自己的事丢掉，总指挥不再被唤醒（试验日志 seq 624-640）。现在 `brain_wake._without_own_consequences` 只丢：大脑自己（或被它替换的旧会话）写的事件，以及 `causation` 直接指向这些事件的内核回执（如 `mainline.merge_requested` 的 `mainline.merged`、`task.submitted` 的 `task.queued`）。不沿链往下追，所以工单之后产生的结果照常唤醒。

#### 原生会话与控制台对齐（T-082，快照版本升到 38）

有没有控制台，差别应该很小：控制台只提供看得见的辅助和群聊，核心能力在原生会话里一样能用。（1）**读到内核推的东西**：MCP 工具结果后的 pending 块在无人值守结束时附早报（截断同 `wait`，`wait_summary.clip_report`）；`UnattendedRun` 记下 `end_spent`、`end_started`，`UnattendedView.morning_report` 随 `GET /status` 给出重写的早报全文；`mission_status` 显示 `Presence:`、搁置清单、结束原因和早报（超过 1500 字截断并说明用 `orchestra status` 读全文），`orchestra status` 打印全文与在场状态。（2）**用户自己的控制**：`presence away|back`、`unattended end|budget`、`approval show`、`approval resolve` 的 `--select/--ends-in-minutes/--budget-pct`、`usage`、`quota --refresh`，都走 CLI 入口（UserActor），不新增 MCP 工具。（3）**B11**：Claude 读项目设置，项目里的原生 hook 在托管大脑里也会跑；`POST /utterances` 对 `is_hosted_brain` 的会话不记录事件，回成功的"已忽略"。（4）**B8**：`tool_permission` 卡只有用户入口能处理，`resolve_approval` 对任何大脑或模型会话拒绝（`not_authorized`）；`GET /status` 对 MCP 调用方、pending 对大脑视角都不再列出这类卡。（5）**B12**：`plugin install --harness claude` 向 `.claude/settings.json` 合并 `attribution` 和 `includeCoAuthoredBy: false`，已有键保留并提示，`--keep-attribution` 跳过。

---

## 13. 个人 Console V2（PCH，2026-12-14）

行为见需求 6.16，取舍见设计 0.3，顺序见计划第 0 节。本节是施工接口。标「未验证」的内容是候选路径，不能当作已支持。

### 13.1 结构与生命周期

```text
V2 页面 ── 认证 HTTP / SSE ── 个人服务
                               ├─ ConsoleService   对话、发言、游标、轮次、审批（事件 + 私有存储）
                               ├─ SessionHost      直连成员：按需启动、恢复、回收 ── 成员驱动 ── 原生 Harness
                               │                                                    │ 个人 MCP（一份）
                               └─ AskService       现有队列与并发 ── 接手驱动 ◄─────┘
```

一次发言的顺序：写 `console.message_posted` → 轮到该成员时 SessionHost 先打开或恢复会话（写 `console.session_bound`，代次由此确定）→ 按**该代次**的游标组装交付包并存入私有存储 → 写 `console.turn_dispatched`（发送前的可回放记录）→ `send` → 驱动出现第一条确认事件（13.5 确认表）后写 `console.turn_started`（游标前进）→ 回合结束写 `console.turn_ended`（成员回答随它生成）。先绑定再组包，所以恢复失败换代次后不会沿用旧包；reducer 也拒绝代次不符的 `turn_dispatched`。成员委派时，它的 MCP 代理照常向 AskService 提交，服务在受理事件里记 `parent`。ConsoleService 不调度子任务。

回合三个阶段：已派发（`turn_dispatched`，未确认送达）→ 已开始（`turn_started`，厂商确认收到）→ 已结束。各阶段失败的记法：

| 发生时机 | `reason_code` | 游标 | 之后 |
|---|---|---|---|
| 打开会话失败（派发前） | `open_failed` | 不动 | 页面提示原因 |
| `send` 抛异常 | `send_failed` | 不动 | 下次照常组包 |
| 首条消息才报恢复失败（Claude） | `resume_failed` | 不动 | 成员标 `session_lost`，下次必须绑定新代次，新代次从 0 补送 |
| 已发送、确认前流结束或服务停止 | `delivery_unknown` | 不动，但记 `unconfirmed_upto` | 不自动重发；下一包把这些消息标为「可能已看过」（`resent`） |
| 停止后超时无结束事件 | `stop_unconfirmed` | 已开始则已前进 | 成员标 `stale`，回收进程前不接新回合 |
| 重启时仍开着 | `restart` | 同上 | `interrupted`；审批 `cancelled`；会话 `released(restart)` |

### 13.2 复用与新增

| 现有代码 | 用法 |
|---|---|
| `kernel/chat.py` 的 `resolve_recipients`、`_pending`、`next_package`、`confirm_delivery`、盲答封存揭晓 | 只沿用语义，在 `kernel/console/delivery.py` 重写纯函数，用对照测试锁定。旧模块不改 |
| `kernel/brains.py` 的回合读取、追加、停止、回收 | 参考。不复用 `BrainHost`：它每个厂商一个实例、切换对话会换句柄、绑定 `BRAIN_TASK` 和工程命令 |
| `drivers/*` | 复用实现，新增成员参数组合（13.5）。工程大脑与接手方两种现有模式不变 |
| `kernel/brain_drivers.py` 的 Claude 审批接入、`drivers/codex/approvals.py`、agy 权限回调 | 复用接入点。`kernel/tool_permissions.py` 依赖工程 Commands，个人侧另写最小实现 |
| `AskService`、`can_see`、`continue_from`、回执 | 不变。只增加可选的 `parent` |
| `render.js`、`vendor/`、鉴权、fetch SSE | 新页面直接加载，不复制 |

不改：`ChatMember` 枚举、工程路由、旧个人页（V2 验收前仍是 `/`）。

### 13.3 标识与记录

契约放 `schemas/console.py`，全部继承 `FrozenModel`。

| 标识 | 形式 | 说明 |
|---|---|---|
| ProjectId | `P-0001` | 只绑定目录 |
| ConversationId | `C-0001` | |
| MemberId | `C-0001.m1` | 同时用作 `SessionSpec.task`，`task` 类型扩为 `TaskId \| AskId \| MemberId` |
| TurnId | `C-0001.t7` | |
| MessageId | `C-0001.n12` | |
| ApprovalRef | `C-0001.a2` | |

```python
class RoundMode(StrEnum):
    SINGLE = "single"
    ORDERED = "ordered"
    RANDOM = "random"
    BLIND = "blind"


class TurnOutcome(StrEnum):
    COMPLETED = "completed"
    FAILED = "failed"
    STOPPED = "stopped"
    UNCONFIRMED = "unconfirmed"
    INTERRUPTED = "interrupted"


class SteerResult(StrEnum):
    INJECTED = "injected"
    QUEUED = "queued"
    UNKNOWN = "unknown"


class Quote(FrozenModel):
    message: MessageId
    author: str  # "user" or a MemberId
    round: int
    start: int | None = None  # paragraph range, both or neither
    end: int | None = None
    excerpt: str  # at most 200 characters; only locates the source


class MessageBody(FrozenModel):  # POST .../messages
    client_key: str  # a repeat returns the first result
    text: str
    recipients: tuple[MemberId, ...]  # at least one; mentions in text are not parsed
    mode: RoundMode
    quotes: tuple[Quote, ...] = ()
    attachments: tuple[str, ...] = ()


class AskParent(FrozenModel):
    member: MemberId
    turn: TurnId | None = None
```

「SINGLE」要求恰好一个收件人；其余至少两个。`RANDOM` 在受理时洗牌一次，记录最终顺序，之后按 `ORDERED` 执行。`TurnOutcome` 与 `kernel/personal_asks.py` 同名类无关，实现时用限定导入。

以上为摘录，完整定义以 `schemas/console.py` 为准（W0 已落地）。比本节早期草案多出的：`TurnEndReason`、`ReleaseReason`、`TurnPhase`、`ApprovalKind`、`ApprovalOutcome`、`ApprovalBinding`、`ProjectBody` 等请求体、私有存储格式 `Stored*`，以及 13.7 的视图模型。

### 13.4 事件、状态与正文

一条命令一个事件（ADR-04）。事件只含标识、枚举、计数、时间和原生会话号；正文、标题、路径、审批详情写入 `<个人状态目录>/console/`，原子写 UTF-8。先写私有文件，再写事件。

| 事件 | 关键字段 | 写入方 |
|---|---|---|
| `console.project_saved` | project | 用户 |
| `console.conversation_saved` | conversation, project?, hidden | 用户；移动忙碌对话被拒 |
| `console.member_saved` | member, vendor, model?, effort? | 用户 |
| `console.message_posted` | message, round, recipients（最终顺序）, mode, chars, quotes, attachments（计数）, client_key, joins_turn?, at | 用户（作者恒为用户） |
| `console.session_bound` | member, generation, vendor, session, resumed, at | 内核 |
| `console.session_released` | member, generation, reason（idle、pressure、unconfirmed、restart、shutdown、crashed） | 内核 |
| `console.turn_dispatched` | turn, member, generation, round, upto_seq, messages（计数）, omitted, resent, at | 内核，`send` 之前 |
| `console.turn_started` | turn, at（游标前进到派发时的 upto_seq） | 内核，确认之后 |
| `console.turn_progress` | turn, chars?, steps?（节流，封存时两者为空） | 内核 |
| `console.interjected` | turn, message, result, upto_seq? | 内核 |
| `console.stop_requested` | turn | 用户 |
| `console.turn_ended` | turn, member, round, outcome, reason_code, resets_at?, message?, chars?, steps?, at | 内核；有回答时 `message` 即成员发言 |
| `console.history_reset` | member（游标与 `unconfirmed_upto` 归零） | 用户 |
| `console.round_revealed` | conversation, round | 内核，全部收件人结束后 |
| `console.approval_opened` | approval, turn, member, generation, kind, at, expires_at | 内核 |
| `console.approval_closed` | approval, outcome（allowed、denied、expired、cancelled）, option?, at | 用户或内核 |
| `console.approval_mode_set` | conversation?, mode?（manual、auto；对话为空即全局默认，此时必填；对话的空值表示跟随全局） | 用户（T-158） |
| `ask.accepted`（现有） | 新增可选 `parent: AskParent`，须等于受理时 `parent_for` 的结果 | 现有 |

规则都在纯函数 `kernel/reducers/console.py`，各包只调用、不复制：`busy_reason`（移动/改成员的忙碌判断）、`parent_for`、`member_status`、`delegation_status`、`changed_messages` / `changed_turns`（`after_seq` 增量）、`stream_visible`、`next_id`、`pending_rounds`、`delivery_bound`、`rounds_to_reveal`、`restart_payloads`。用户事件只接受入口 `console` 的 `UserActor`，其余为 `KernelActor`。

**会话归属唯一。** 同一 `(vendor, session)` 只属于一个成员的当前代次（进程开着，或已回收但仍可恢复）；`session_bound` 拒绝把它绑给另一个成员（`conflict`），只有原成员 `session_lost` 后才可复用。`parent_for` 遇到多个匹配（旧日志）返回空，不猜。

`KernelState` 增加 `console`，旧快照缺省为空，快照版本号升为 41（旧快照被丢弃，完整回放）；T-158 加对话的 `approval` 与全局 `approval_default`（缺省 auto），升为 42。重启时由 `restart_payloads` 依次写：开着的审批 `cancelled` → 未结束的回合 `interrupted`（已派发未开始的记 `delivery_unknown`，其余 `restart`）→ 没有记下结果的追加记 `unknown`，不自动重派→ 收件人已全部结束而仍封存的盲答轮 `round_revealed`（与正常结束共用 `rounds_to_reveal`，覆盖最后一个 `turn_ended` 之后、揭晓之前崩溃）→ 活会话 `released(restart)`。不重发、不调驱动。

**游标属于 `(member, generation)`。** 新代次从 0 开始，因此会话丢失（含 Claude 在首条消息时才报的 `resume_failed`）后自然补发全部公开内容。游标只在 `turn_started` 时前进到派发时的 `upto_seq`；`interjected` 结果为 `injected` 且带 `upto_seq` 时也前进。送达不明的部分记入 `unconfirmed_upto`，下一包照常包含并标为 `resent`。手动「重新补送历史」写 `history_reset`，游标归零，且只能在成员空闲时做。

**越界交付。** 游标不越过该成员下一待答轮的开场（`delivery_bound`，`turn_dispatched` 与 `injected` 越过即被拒）。本轮开始后才进来一个将来轮的开场、而本轮前序成员的回答晚于它时，该回答作为 `extra` 随本轮包送出（只限本轮、他人、已公开、在 `upto_seq` 之上）。确认后其 ID 记入成员的 `beyond`，后续包按 ID 去重，游标越过后即清除；送达不明时记入 `beyond_unconfirmed`，下次带上时标 `resent`。新代次与 `history_reset` 一并清空。

**追加。** `interjected` 三种结果都记在消息上（`steer`、`steered_seq`），重取同一 `client_key` 时读回。`queued` 让该消息成为一个新的单人轮（编号 `last_round + 1`，开场序号即消息序号，`queued_from` 记原回合），`pending_rounds` 按开场序号排序，所以它在原回合之后、在更晚发起的轮次之前作答。原回合结束后，确定未接受才记 `queued`，无法确认记 `unknown`。成员下一回合派发前，它此前回合的每条追加都必须有结果（reducer 拒绝，重启补 `unknown`）。成员已有排队轮时，后来的追加不能再 `injected` 越过它，只能排队。单次交付超过 `console.max_delivery_chars` 时，保留最新部分，在交付包开头写明省略了哪些消息（`omitted`，进入 `turn_dispatched` 和 `TurnView.omitted`）；不静默截断。厂商内部压缩驱动目前观测不到（未验证）。

**附件与目录。** 事件只记附件个数。`MessageBody.attachments` 是 `UploadId`；W2 存文件，W3 用 `ConsoleBodies.upload_path` 解析后交给驱动，交付包只写文件名。成员目录取项目目录，无项目时用 13.6 的独立对话目录。

**封存。** 盲答轮未揭晓时：`turn_ended` 与 `turn_progress` 的 `chars`、`steps` 为空；`message_posted` 不用于成员回答，故通用事件流没有长度；读视图正文为空、无长度、无部分正文、无步数；增量流（`stream_visible`）不发；W2 受理发言时拒绝引用封存消息（事件只有引用个数，reducer 无从检查）；交付包遇到封存的他人回答即停止。揭晓只写 `round_revealed`，旧消息的 `seq` 不变；页面按 `revealed_seq`（揭晓事件序号）判断变化：`changed_messages(after_seq)` 返回 `seq > after_seq` 或 `revealed_seq > after_seq` 的消息，页面按 id 覆盖，不追加，因此揭晓前后两次断线既不提前泄露，也不漏、不重。揭晓同时触及该轮所有回合（`touched_seq`），增量读取重新返回它们的步数与部分正文；揭晓后的长度取自私有正文（事件从未携带）。交付侧，揭晓后的回答保持原序号，仍在各成员游标之上，下一包照常包含。

**部分回答检查点。** 回合进行中，W3 节流（`progress_seconds`）写私有 `StoredPartial(text, steps)`，再写 `turn_progress`。重启后回合记 `interrupted`，`TurnView.partial_text` 从检查点读，不依赖 SSE。回答结束时正式正文写入 `StoredMessage`，检查点可删。

`delivery.py` 是纯函数：输入成员游标、轮次和公开消息，输出 `DeliveryPackage(member, generation, round, upto_seq, messages, text, extra, omitted, resent, attachments)`。引用只渲染为定位标注（作者、轮次、段落、片段），被引原文若在本包或此前已交付则不再重复。

W0 冻结以下签名，W1 实现，W3 调用：

```python
class PublicMessage(FrozenModel):
    seq: int  # seq of its console.message_posted event
    id: MessageId
    author: str  # "user" or a MemberId
    round: int
    text: str
    quotes: tuple[Quote, ...] = ()
    sealed: bool = False  # a blind answer not yet revealed


class DeliveryPackage(FrozenModel):
    member: MemberId
    generation: int
    round: int
    upto_seq: int
    messages: tuple[MessageId, ...]
    text: str
    omitted: tuple[MessageId, ...] = ()


def build_delivery(
    member: MemberId,
    generation: int,
    cursor: int,
    round_number: int,
    messages: Sequence[PublicMessage],
    *,
    bound_seq: int | None,
    max_chars: int,
    unconfirmed_upto: int = 0,
) -> DeliveryPackage | None: ...
```

`bound_seq` 是该成员下一待答轮开场消息的序号（`delivery_bound`），本包游标在它之前结束；本轮在它之后才出现的他人回答作为 `extra` 送出，已在 `beyond` 的跳过（见 13.4「越界交付」）。遇到第一条仍封存的他人消息即停止，游标不越过它。协议形式见 `kernel/console/ports.py::DeliveryBuilder`。

### 13.5 成员会话与驱动

`drivers/member.py` 给出三家的成员参数组合和统一审批回调：

```python
class ApprovalOption(FrozenModel):
    id: str
    label: str
    allow: bool


class ApprovalPrompt(FrozenModel):
    kind: Literal["command", "file", "mcp", "other"]
    title: str
    detail: str
    options: tuple[ApprovalOption, ...]  # always contains a refusal


class ApprovalBinding(FrozenModel):
    conversation: ConversationId
    member: MemberId
    generation: int
    turn: TurnId


MemberApproval = Callable[[ApprovalPrompt], Awaitable[str]]  # prompt -> option id
```

回调不带会话号：W3 为每个成员会话创建一个闭包，内含该会话当时的 `ApprovalBinding`，再调 `ApprovalBroker.ask(binding, prompt)`，因此两个成员、新旧代次的审批不会串单。回调异常、取消、超时一律按拒绝项处理（`drivers/member.py::ask_or_refuse`）。

**回合确认依据。** 现有驱动的 `TurnStarted` 不能一律当作送达确认：Claude 在写 stdin 之前发，agy 在 `session/prompt` 应答之前发，只有 Codex 来自 app-server 的 `turn/started`。`drivers/member.py::delivery_of(vendor, event)` 是唯一判断，分三种结果：已接收（Codex 的 `TurnStarted`，或任一家的首个 `Progress`、`ToolStep`、`TurnCompleted`）写 `turn_started`；明确未接收（`send` 抛出，或 `ErrorEvent` 带 `resume_failed` / `input_rejected`）写 `send_failed` / `resume_failed`，游标不动、不标记；结果未知（接收前的其他 `ErrorEvent`，含限额，或流结束、进程退出）写 `delivery_unknown` / `rate_limited`，游标不动、标记可能已读、不自动重发。只有肯定证据推进游标；W4 只在厂商明确拒收时置 `input_rejected`（如 agy 的 `session/prompt` 直接返回参数错误），拿不准就留作未知。Codex 对 `interrupted` 目前不发结束事件，W4b 补齐前由 W3 按停止超时记 `stop_unconfirmed`。三家能力表 `MEMBER_PROFILES`（追加确认方式、停止方式、审批、委派、直连）全部标「未验证」，由真机门槛改写。

| | 启动参数要点 | 追加 `steer` | 停止 `interrupt` | 未验证 |
|---|---|---|---|---|
| Claude | 用户设置源；`skip_permissions=False`；`--permission-prompts host` 配只含审批工具的内核 MCP；授权见下文「成员审批」 | 每条输入带 `uuid`，等到 `command_lifecycle` 的 `queued` 才返回真（默认 5 秒，超时抛异常记 `unknown`） | control interrupt，超时结束进程 | MCP 子进程拿到的会话号 |
| Codex | 独立于接手方的 app-server；不覆盖用户审批与沙箱设置 | `turn/steer` | 先拒绝待决审批，再 `turn/interrupt` | MCP elicitation 上抛；代理进程的 cwd 是否为线程 cwd；会话号元数据 |
| agy | 非接手模式；目录按成员固定 | 返回假，排下一轮 | `session/cancel`，超时结束进程 | 独立 `--gemini_dir` 下用户登录、MCP 与权限设置；并发共享设置 |

`steer` 契约：真为已接受，假为确定未接受（排队，开新一轮，见 13.4「追加」），抛异常为不明（记 `unknown`，不重发）。只有能力表为 `confirmed` 的厂商（Codex）的真才记 `injected` 并前进游标；Claude 为 `receipt`（T-156，实测 2.1.339）：真即 CLI 已排队，记 `injected`。追加在工具边界并入同一回合；若在最后一段文字时才到，CLI 先交出本回合的结果，再把追加单独跑一遍，驱动扣住前一份结果，等追加的 `completed` 后以两份回答拼成的文本结束回合；追加排队 15 秒仍未 `started` 时用已到的结果结束，不无限等待。不发回执的旧 CLI 退回写入即真。agy 为 `never`，恒为排队。`interrupt` 返回不代表已停止：以回合终止事件为准，超过 `console.stop_confirm_seconds` 记 `unconfirmed`，该会话在确认结束或进程被回收前不接新回合。

**环境。** 成员环境按接手方的清理名单去掉父 Agent 标记和全部 `ORCHESTRA_*`，但**不加** `ORCHESTRA_DELEGATED`。

**MCP。** 沿用用户已注册的个人 `orchestra` 服务，不写用户配置。用户未注册时，仅对该会话注入同名条目；同名时只生效一份。不带工程指挥工具。

**SessionHost。** 每个成员最多一个活进程和一个活动回合。前台名额 `console.max_live_sessions` 与 `concurrency`（ask 队列）相互独立；满时回收最久空闲者，全部忙碌则发言排队。运行中、待批、有排队消息的不回收。回收只关进程，保留会话号。默认值为暂定（见 13.8），不代表厂商缓存时限，也不是全机硬上限。

各包之间的接口全部在 `kernel/console/ports.py`（W0 所有，改动须经 W0 责任人），供装配和并行施工使用。摘要：

```python
class SessionHost(Protocol):  # W3
    async def deliver(self, member: MemberId, round_number: int) -> TurnId | None: ...
    async def steer(self, turn: TurnId, message: MessageId) -> SteerResult: ...
    async def stop(self, turn: TurnId) -> None: ...
    async def release(self, member: MemberId, reason: ReleaseReason) -> None: ...
    async def recover(self) -> None: ...  # writes restart_payloads, calls no driver
    async def close(self) -> None: ...


class ApprovalBroker(Protocol):  # W7
    async def ask(self, binding: ApprovalBinding, prompt: ApprovalPrompt) -> str: ...
    async def resolve(self, approval: ApprovalRef, option_id: str) -> ApprovalOutcome: ...
    async def cancel_turn(self, turn: TurnId) -> None: ...


class MemberDriverFactory(Protocol):  # W4a-c
    def __call__(self, launch: MemberLaunch) -> MemberSession: ...
```

另有 W2 的 `ConsoleBodies`（私有存储）、`ConsoleCommands`、`ConsoleQueries`，W5 的 `ParentResolver`，W6 装配用的 `ConsoleParts`。`deliver` 经事件报告结果，返回值只是回合编号（需要等待时为空）。

| 包 | 提供 | 使用 |
|---|---|---|
| W1 | `DeliveryBuilder` | 仅 schemas |
| W2 | `ConsoleBodies`、`ConsoleCommands`、`ConsoleQueries` | `EventSink` |
| W3 | `SessionHost` | W1、W2 存储、`MemberDriverFactory`、`ApprovalBroker` |
| W4a～c | `MemberDriverFactory` | `drivers/member.py` |
| W5 | `ParentResolver` 接入 | `reducers.console.parent_for` |
| W6 | `ConsoleParts` 装配 | 以上全部；W3、W4、W7 落地前用假实现 |
| W7 | `ApprovalBroker` | `EventSink`、W2 存储 |

**假实现约定。** 测试共用 `tests/console_support.py`：`ConsoleRun`（在内存里按规则写事件并回放）、`MemoryBodies`、`RecordingHost`、`RefusingBroker`。驱动用 `drivers/fake.py` 的 `FakeDriver`，新增脚本步 `SendFailure`、`NeedsApproval(prompt, allowed, refused)`，参数 `steer_results`、`ignore_interrupt`，以及 `attach_approval(task, callback)`。各包不另写同类桩；缺能力时报告 W0 责任人。

### 13.6 身份与归属

MCP 代理沿用 `mcp/session.py` 从宿主环境或元数据取会话号，不接受模型参数。AskService 受理时查询一个注入的纯接口：

```python
ParentResolver = Callable[[AskSource], AskParent | None]
```

匹配条件：`entry` 为 MCP，且 `(vendor, session)` 等于某成员当前代次的绑定。成员有活动回合时带 `turn`。匹配不到返回 `None`。`can_see` 不变：成员只能看到自己会话提交的请求。

若某厂商拿不到会话号，该成员读不到自己的请求，其委派能力记为不可用（门槛 P-A）。备选是按会话注入一个服务签发的标识变量，需要单独设计评审，不默认采用。

子任务状态由 `AskRecord` 推导：`queued`→已派发，`running`→运行，终态且 `delivered_at` 空→完成待取，非空→已交回，`cancelled`、`failed` 照实。`notified_at` 不算已交回。页面读取不写回执。

**子代理的目录。** 授权目录仍是代理的 `host_cwd`。它必须等于成员的工作目录；独立对话用 `%LOCALAPPDATA%\Orchestra\chats\<对话>`，放在状态目录之外，避免成员工作目录包含令牌。

**记录文件与默认型号（T-164、T-165）。** 每次投递前，`TurnRunner.prepare_dispatch` 把对话全部未封存的消息写入 `<状态目录>/console/history/<c>.md`（`console/history.py`，原子替换；写入失败只记日志，不影响投递）。本包 `omitted` 非空，或该成员的会话丢失后由新会话替换时（`generation > 0` 且没有续接），包文本开头加一行文件路径，其余情况不加。`member_grant` 两档都把记录目录列入 `read_dirs`。成员 `model` 为空时，启动时按厂商读取 `ask-defaults.json` 的默认型号（`personal.member_default_model`）；没设或读取失败时为空，由 CLI 自己的默认决定。`_LiveSession` 记录的仍是成员自己的设置，改默认型号不会导致每轮重启。

**成员审批（T-158）。** 对话设置 `manual`、`auto` 或跟随全局；全局默认 `auto`。两者都是事件，不写用户的 `config.yaml`。启动时 `effective_approval` 定下模式，`preauth.member_grant` 转成一个 `DelegateGrant`：`manual` 只把上传目录 `<状态目录>/console/uploads` 和记录目录设为只读放行；`auto` 取 `delegates.permissions` 的接手方授权（不超过 extended，`off` 仍为 `off`）再放行成员自己的 `orchestra` 四个工具。三家落地沿用 T-105：Claude `--settings` + `--add-dir`；Codex 线程 `config`（`approvalsReviewer` 仍为 `user`），`auto` 时线程另发接手方的 `workspace-write` 和 `on-request`，否则用户没写沙箱时 Codex 退回只读、写入仍要审批（T-161，用户显式的 `read-only` 和更严策略照旧）；agy 每成员一个 `_app/<成员>/settings.json`，只合并用户 `permissions`。第 3 类拒绝和用户、组织的拒绝规则不变，不开厂商 Auto 或 `auto_review`。成员目录在受保护目录下时（无项目对话在 `<配置目录>/chats/<c>`），`personal.protected_around` 把该目录换成通往成员目录的路径两旁的全部条目，加上 Orchestra 自己的文件名（`config.yaml`、`token` 等）。改设置只写事件；下一轮 `_prepare_session_locked` 发现模式不同，就像改型号那样回收空闲进程并原生续接。

### 13.7 接口

全部在 `/api/v1/console`，`kernel/console/api.py` 导出 `CONSOLE_ROUTES` 并入 `PERSONAL_ROUTES`。沿用令牌认证和现有错误格式（原因与下一步）。项目服务不注册。

| 方法与路径 | 作用 |
|---|---|
| `GET /projects`，`POST /projects` | 列出、登记目录 |
| `GET /conversations`，`POST /conversations` | 列出、新建 |
| `GET /conversations/{c}?after_seq=` | 成员、消息正文、回合、缺口、子任务；盲答未揭晓的内容不返回 |
| `PATCH /conversations/{c}` | 改名、移动、隐藏；忙碌时 409（`busy_reason`） |
| `POST /conversations/{c}/members`，`PATCH /members/{m}` | 加成员，改型号与强度（下一轮生效） |
| `POST /members/{m}:resend-history` | 游标归零 |
| `POST /conversations/{c}/messages` | 发言（`MessageBody`），返回轮次、顺序、追加结果 |
| `POST /turns/{t}:stop` | 请求停止 |
| `GET /approvals`，`POST /approvals/{a}:resolve` | 待批与答复（`ResolveBody{option_id}`，返回 `ResolveResult`）；已关闭、过期、属于已结束回合的返回 409 |
| `POST /uploads` | 附件 |
| `POST /projects:browse` | 在服务进程弹出置顶的系统文件夹选择器（T-164），返回 `{path}`，取消时为 `null`；已有对话框时 409，缺 Tk 时 503 |
| `GET /settings`，`PUT /settings` | 全局默认审批模式（T-158） |
| `PUT /conversations/{c}/approval` | 对话审批模式，`null` 表示跟随全局（T-158） |
| `GET /conversations/{c}/stream` | 本对话的文本增量（SSE，不落盘，盲答过滤） |

响应模型同在 `schemas/console.py`，W0 冻结并给出样例 JSON 供前端使用：

| 模型 | 内容 |
|---|---|
| `ConversationView` | 对话、项目、`members: MemberView[]`、`messages: MessageView[]`、`turns: TurnView[]`、`delegations: DelegationView[]`、`latest_seq` |
| `MemberView` | id、vendor、model、effort、状态（idle、queued、running、stopping、awaiting_approval、paused、unavailable）、name、reason、resets_at、generation、delegate（委派能力） |
| `MessageView` | id、seq、author、round、text、chars、quotes、attachments、收件人顺序、mode、turn、sealed、revealed_seq；封存时正文为空、chars 为空 |
| `TurnView` | turn、member、round、phase、outcome?、reason_code?、resets_at?、stopping、partial_text?、partial_offset、steps（封存时为空）、omitted（个数）、message? |
| `DelegationView` | ask_id、parent、target、状态（13.6）、model；T-171 起另有作图字段（全部有默认值，旧数据照常显示）：effort、accepted_seq、request_key、accepted_at、started_at、finished_at、delivered_at、delivered_seq、continue_from、denied_count、denied（最多 3 条简述）、reason。不含提示词、回答、工作目录 |
| `ApprovalView` | approval、binding、prompt（`ApprovalPrompt`）、opened_at、expires_at |
| `PostResult` | message、round、order、`steer: SteerResult?`、duplicate |
| `ResolveResult` | approval、outcome |
| `StreamFrame` | turn、offset、text、seq（SSE 每帧一条，按 `offset` 去重续接） |

样例在 `tests/fixtures/console/*.json`，由 `tests/console_fixtures.py` 生成，单测校验与模型一致：对话列表与详情（含揭晓前后）、发言的五种结果（新轮次、排队、注入、不明、重复）、待批列表、允许与拒绝、四种错误（功能关闭、对话忙碌、审批过期、旧回合审批）、增量流帧。`after_seq` 规则见 13.4「封存」。

通用 `GET /stream` 只带 13.4 的元数据事件。Orchestra MCP 工具不提供群聊读取。

**登录 cookie（T-160）。** `POST /api/v1/console/session` 必须带 Bearer，返回 `orchestra_console` cookie：值是 `HMAC-SHA256(令牌, "console-session-v1")`，HttpOnly、SameSite=Strict、`Path=/api/v1`、30 天，换令牌即全部失效。`GET` 同路径供页面探测。它是个人服务路由（在 `kernel/api.py`，与 Console 是否开启无关），不在 `/console` 路由表里。认证中间件：带 `Authorization` 的请求只按 Bearer 判断，行为不变；不带的才看 cookie，且必须同时有 `X-Orchestra-Console: 1`，有 `Origin` 时须是 `http://127.0.0.1:<端口>` 或 `http://localhost:<端口>`；Host 检查照旧，不开 CORS。只带 cookie 的请求不能续期 cookie。项目服务忽略 cookie。

**信任范围。** 审批答复用同一个本机令牌。成员有 Shell 时，同账号进程原则上能读令牌并调用答复接口，这与现有工程审批和 COOP-08 的本机信任假设相同，不是隔离边界。盲答同样只保证系统不传递，不隔离共享文件和本机存储。

### 13.8 配置与前端

`config.yaml` 增加（数值暂定，待用户确认后定稿）：

```yaml
console:
  enabled: false            # M-A 验收前默认关闭
  port: 47615               # fixed personal port (T-160); a taken port falls back to a free one
  max_live_sessions: 6
  idle_minutes: {claude: 30, codex: 10, agy: 5}
  max_delivery_chars: 200000
  stop_confirm_seconds: 30
  approval_minutes: 30      # expiry counts as refusal
  progress_seconds: 2       # progress events and partial-answer checkpoints, at most
```

前端源码在 `frontend/console/`（Vue 3、TypeScript 严格模式、Vite，不引入状态框架、UI 套件和绘图库）。构建产物到 `src/orchestra/console/static/v2/`，入口 `app.html`，`base: './'`（`index.html` 会被个人服务重映射，不能用）。产物不入 Git，用 hatch `artifacts` 打进 wheel；缺产物时该地址返回原因和构建命令。类型检查用 `vue-tsc --noEmit`。页面运行时只加载本地资源。

**打开页面（T-160）。** `orchestra chat` 在服务没运行时先按 `service start` 启动，再用 `os.startfile` 打开 `http://127.0.0.1:<端口>/v2/app.html#token=<令牌>`，终端和日志里不出现令牌。`service run` 不带 `--port` 时用 `console.port`；被占用时记一条警告并退回随机端口，显式 `--port`（含 0）不替换。页面 `establishSession()` 依次尝试三种方式：先读 `#token=` 并立即 `history.replaceState` 抹掉，换 cookie；再用桌面桥或 sessionStorage 里已有的令牌；最后用 `GET /session` 探测旧 cookie。cookie 模式下请求不带 Bearer，所有请求（含 SSE）带 `X-Orchestra-Console: 1`。遇到 401 时退出 cookie 模式，回到粘贴令牌的弹窗。

**第二阶段的决定（T-168、T-169、T-171）。** 不提供"从对话中移除成员"：不被选中的成员不运行、不耗额度，移除要新增删除接口。**命名（T-168）：** `TitleService` 用 bare 会话（无工具、不读项目规则、空临时目录）问一次，不写委托记录；用户改过的标题不覆盖（写入前在写锁下用 `expect_title` 再核对）；删除对话时若有回合在跑则拒绝，否则关闭成员进程；新路由 `POST /console/conversations/{c}:suggest-title`。**型号（T-171）：** `titles.TITLE_PREFERRED = (Vendor.AGY, "hydrogen")` 先试，用目录里的最低强度；agy 不可用、目录没有 hydrogen 或这次命名失败时，回落到 `choose_title_model` 的 Claude 最便宜型号，只再试一次。键是常量，不读用户全局配置，不经过 `ensure_quota`。**agy 额度（T-169）：** 按需读取（`agy -p /usage`），不再定时读。隐藏控制台已试过并回退：agy 的子进程用 `CREATE_NEW_CONSOLE` 时默认终端仍会接管出窗，只有改用户的全局终端设置才能避免，而这不允许。

**委托流程图（T-171）。** 数据只来自 `AskRecord` 及其事件，由 `DelegationView` 送到页面。分组严格按事件：`accepted_seq`（`ask.accepted` 事件的 seq，加发起成员）相同为同时发起；`delivered_seq` 相同为同一次 `ask.delivered`（`delivered` 级）交回。`delivered_seq` 由 `reducers/asks.delivered` 用 `ctx.seq` 写入 `AskRecord`，`notified` 级不写，旧记录为空，按各自单独送达。时间戳只用于排行先后，不判分组；不从回答文字推断任何关系。布局是纯函数 `frontend/console/src/utils/delegationGraph.ts`（输入委托列表，输出行、道、线段、节点，不碰 DOM 和时钟），渲染在 `DelegationGraph.vue`（手写 SVG，无新依赖），面板用紧凑版，`DelegationGraphModal.vue` 用同一函数显示完整版。行：发起、完成（含失败与被拒）、送达各占一行，行高按所含委托数（每个委托一行文字）固定，不按真实时间；水平线走在行的第一行中线。排道：先算同时存活的道数，再按事件顺序给每个委托选空闲道，代价是它的发起线和并回线会穿过的、仍存活的内侧道数；同价时选最外侧（所以后开始的在内侧）或被继续的那条道；同一次发起里，留得最久的先选、排在最外，先结束的在内侧。并回后道即可复用。躲不开的交叉，由竖线在交叉处画小跨弧（`hops`）。已完成未送达的一段画淡色，运行中的道画到底且不画并回，`continue_from` 画虚线（被继续的道仍存活时，虚线从那条道水平分出，否则从主线分出并优先复用它的道）。旧数据缺字段时，按编号逐个依次排成发起、完成、并回。

**能力目录（T-172，COOP-20）。** `DirectoryModel` 新增 `capability_items`（每项 `CapabilityItem`：name、layer、value、source、note）、`usable_now`、`usable_reason`；`VendorDirectory` 新增 `delegate_capabilities`（第二层）与 `current`（第三层）。旧字段保留，`capabilities` 填取值为"是"的能力名。三层：`model`（型号本身，`model_directory.model_capabilities`，如看图、思考强度）；`delegate`（厂商 CLI 作为后台委托时，声明表在 `drivers/delegate_caps.py`，每项引用依据，如 `notes/a0-preauth-probe.md`）；`config`（当前配置与状态，查询时现算：厂商是否启用即 `concurrency.<vendor>` > 0、是否暂停、不能再调用 Orchestra、可用目录为会话目录加 `extra_dirs`、写文件与 Shell 取决于 `delegates.permissions.level`、委托没有审批，授权外的操作被拒）。取值 yes/no/unknown，来源 measured/vendor_declared/unknown/config。新探针测到某项时，改 `delegate_caps.py` 里那一条。`ask_models` 默认返回精简文本（每厂商一行能力和一行额度，每型号一行强度、看图、能否用），`detail: true` 返回完整 JSON；`GET /models` 和 `orchestra models --json` 始终是完整视图。查询只读内存状态，不触发额度读取。

**委托回执（T-173）。** `AskItem.receipt`（`AskReceipt`，可选）：工作目录是 Git 工作树时，`kernel/effects/worktree_changes.py` 在 `_run_one` 开始前和 `_end` 时各跑一次 `git status --porcelain -z --untracked-files=all`（只读，`GIT_OPTIONAL_LOCKS=0`，20 秒超时，隐藏窗口，在线程里跑），两次状态不同的路径即 `changes`（回执列前 30 条，私有 `result.json` 存前 200 条和总数），附 `changes_note` 说明这是运行期间工作目录的变化、其他写入也算、运行前已改过又被改的文件分不出。不是 Git 目录或 git 失败时省略。未成功的委托另带 `steps`、`resumes_at`（厂商已记录的 `paused_until` / `resume_at`，仍在将来才给，不读额度）、`can_continue` 与 `continuation`（来自 `continue_error`）。路径只在私有结果里，`AskRecord` 与事件日志不含。送达通知的一行摘要加改动文件数与能否续接，回合结束通知列前 10 个路径。

**默认型号与强度（T-174）。** `ask-defaults.json` 的 `default_models.<vendor>` 存目录键（`model`）和可选的 `effort`，旧文件照常读取。成员没指定型号时，`member_default_model` 用 `ModelDirectory` 把键解析成型号 id（与委托的 `resolve_model` 一致），目录里没有这个键时记警告并用 CLI 自带默认。默认强度经 `ModelDirectory.usable_effort` 校验，成员和委托在没指定强度、且型号列出该档时才使用。`PUT /models/defaults/{vendor}` 接受可选 `effort`（型号未列出的档返回 422，省略即清除），`GET /models` 的 `VendorDirectory.default_effort` 显示它；CLI 为 `orchestra models set-default --effort`。强度由 `model_directory.sort_efforts` 按 `EFFORT_ORDER`（none、minimal、low、medium、high、xhigh、max，未知档排后）统一排序。回执的 `steps` 是驱动记录的工具调用次数，不是任务步骤。

**聊天内容搜索（T-176）。** `GET /console/search?q=&limit=`（只读，要令牌，`mcp` 入口拒绝；`q` 1–200 字，`limit` 1–50，默认 20）在 `kernel/console/search.py`：`plan_search` 按内核状态挑出可搜的消息（跳过 `sealed` 与 `hidden`），`run_search` 在线程里读 console store 的正文做不区分大小写的子串匹配，返回标题命中与消息命中（片段前后各 40 字），新的在前。前端防抖 250 ms；点消息命中后 `focusTarget` 经 `LiveConsoleApp` → `App` → `ChatTimeline` 定位并闪烁该消息，目标先于对话内容到达时等内容渲染后再定位，优先于"打开对话滚到底"。

**能力实测（T-177）。** `probes/r5_capabilities.py` 以委托相同的方式启动 claude-haiku-5-5、gpt-6-luna、gemini-4-hydrogen（最低强度），只按驱动观察到的工具调用与事件判断，结果与证据摘录在 `notes/r5-capability-probe.md`，`drivers/delegate_caps.py` 的对应条目引用它。

**成员移除（T-179）。** 事件 `console.member_removed`（payload 只有 `member`，只来自 console 入口）把 `ConsoleMember.removed` 置真，成员仍留在 `console.members` 和对话的 `members` 里，供历史作者、引用和委托图解析；状态版本 43。成员正在回答、有未关闭审批或有等待中的回合时（`member_busy_reason`）拒绝（CONFLICT）。已移除的成员不能再 `member_saved`、做收件人（含插话）、`history_reset`、`session_bound`、`turn_dispatched`；`parent_for` 不再把它的旧会话认作父级，它已发出的委托照常结束。路由 `DELETE /console/members/{member}`（204；忙 409；`mcp` 入口 403），事件落盘后以 `ReleaseReason.REMOVED` 关闭进程。`MemberView.removed` 标出它；前端名字一律从全部成员里取，只在收件人、顶部头像、右栏成员列表等可选处过滤，引用处名字后加"（已移除）"。

**界面细节（T-178）。** 通用的 `button:hover` 半透明背景优先级高于"回到最新"按钮自己的规则，悬停时按钮透出下面的文字；现在该按钮悬停为不透明的强调色。右栏两个滚动区在内容和滚动条之间留 8px。

**消息时间（T-180）。** `ConsoleMessage.at` 只取自事件 payload：用户消息取 `console.message_posted.at`，成员回答取写出它的 `console.turn_ended.at`，reducer 不读时钟（ADR-08）。状态版本 44，旧快照作废后从日志重放，历史消息也得到原来的时间。`MessageView.at` 与 `SearchMessageHit.at` 为可选的 `AwareDatetime`（盲答未揭晓时也带时间，不泄露长度和内容）。前端 `utils/time.ts` 的 `formatMessageTime(at, now)` 按浏览器本地时区格式化（今天 `14:05`，今年 `12月3日 14:05`，往年 `2025年12月3日 14:05`），`useMinuteNow` 每分钟刷新 `now` 以便跨过午夜；轮次分隔条、引用条、输入框里待发的引用和搜索结果都显示时间，`at` 为空时退回"第 N 轮"，分隔条悬停仍显示轮次。

**委派交回（T-181）。** 成员经 `ask` 派出的请求在服务解析出 `parent`（成员与回合）时，`ask.accepted` 带 `wake` 标记并记入 `AskRecord.wake`；此前写成的日志没有该标记，重放时不叫醒、不交回。请求结束后，`kernel/console/wake.py` 的 `DelegationWake` 监听事件，按 `DEFAULT_SETTLE_SECONDS`（1 秒）合并同时结束的结果，再写一条 `console.delegation_noticed`（kernel 发出；作者 `orchestra`，只发给该成员，正文沿用钩子通知的回合末规则：1500 字以内全文，否则 600 字摘要加 `ask_get` 提示，至多列 5 条），并设 `AskRecord.notice`。通知的落点由纯函数 `notice_placement` 决定：成员有正在跑且未在停止的回合时经 `SessionHost.steer` 并入（`queued` 进下一轮、`unknown` 不重发）；否则并入尚未开始的那一轮；再否则开一个单人新轮。成员游标越过通知消息时写 `ask.delivered`（`handed_notices`），所以重启前后都只交一次。不叫醒的情形由 `wake_blocker` 给出：成员已移除、对话已删除、用户停止后的 `ConsoleMember.wake_held`、有待处理的审批（审批结束后再看）或没有可用进程；`wakeable_asks` 排除已被 `ask_get`、钩子取走或已进通知的结果，成员正在用 `ask`/`ask_get` 等待的 id 也留给那次调用。`wake_held` 由 `console.stop_requested` 设置，由发给该成员的 `console.message_posted` 清除；用户消息同时交过去所有已结束未交回的结果，重启遗留的结果也走这条路。服务启动时不叫醒，恢复时写的中断记录也不触发。反方向，`personal_asks.claimable` 不再让钩子领取已进通知的结果。状态版本 45；新增 `AskRecord.wake`、`AskRecord.notice`、`ConsoleMember.wake_held`、`ConsoleMessage.asks`，`MessageView.notice` 让前端把通知显示为可展开的系统行，右栏委派状态显示"已交回"。`ask`/`ask_get` 的工具说明写明：短任务就地等待，长任务用 `wait_seconds=0` 后去做别的或结束本轮，在 Orchestra Console 里结果会自动交回，不要轮询。

**委派能力边界补测（T-182）。** R6 探针（`probes/r6_followups.py`，记录见 `notes/r6-delegate-followups.md`）：agy 的 `web_fetch` 为实测"能"（shell 里的 `Invoke-WebRequest`）；Codex 的 shell 说明补上 `.git` 只读、无网络。能力目录不再有"未知"项。

**发布前审计修复（T-184～T-186）。** **默认值：** `ConsoleConfig.enabled` 默认 `True`，模板同步；`orchestra chat` 在打开页面前检查服务的 `console` 能力，没有就报原因和下一步。**命名（T-190 修订）：** `TitleService._make` 不看成员，按 `title_choices` 用本机可用的厂商（有驱动且额度未暂停），先 Hydrogen 后 Claude；没有可用的则用 `brains.local_title`（首个非空行，去掉 Markdown 标记，截到 20 字加省略号），`TitleResult.model` 为 `local`。自动命名（`auto`）在模型全部失败时也改用本地标题，不再停在默认标题；`:suggest-title` 失败仍回 502。首条消息无文字时才回 503。bare 会话不带跳过权限的参数：`AgyDriver._spawn_client` 和 `claude/launch.build_argv` 在 `spec.bare` 时都不加 `--dangerously-skip-permissions`；agy bare 本来就不发 MCP 服务，Claude bare 本来就是 `--tools ""` 加空的严格 MCP 配置。**多实例：** 登录 cookie 名为 `api.session_cookie_name(port)` = `orchestra_console_<port>`，其余性质不变（HttpOnly、SameSite=Strict、值为令牌的 HMAC）；401 的提示改为用 `orchestra chat` 重新登录。`console_chats_root(config_dir, state_dir)`：配置目录和状态目录都是默认值时仍为 `%LOCALAPPDATA%\Orchestra\chats`，否则为同级的 `chats-<状态目录上级名>-<解析后路径的 sha256 前 8 位>`，始终不在状态目录里。**Claude 追加（T-185）：** `_ActiveTurn` 记下开场消息的 uuid 与回执状态，以及本轮是否已有输出；再次暂存结果前先把已暂存的移进 `earlier`。一轮结束时仍是 `queued` 或 `started` 的追加记为遗留命令（未确认的 `written`、`lost` 不记，以免吞掉下一轮的结果）。有遗留命令、收到过回执、而本轮开场消息还没开始也没有输出时，到达的结果属于遗留命令，加 `LATE_LABEL`（匹配到 `queued` 时加 `UNCERTAIN_LABEL`）作为进度发出并接在本轮文本之后；空闲时到达的存起来，放在下一轮文本最前。最终文本顺序：留存的迟到块、之前的段落、本轮回答、本轮中到达的迟到块。不发回执的旧版 CLI 不做任何分流，行为同前。进程退出或重启时清空遗留状态。**恢复时间（T-186）：** `AskFinished.resumes_at`（可选）记录驱动 `RateLimitError.resets_at`，`AskRecord.resumes_at` 同步，`STATE_VERSION` 46。回执的 `resumes_at` 取该值与 `pool.paused_until`、`pool.resume_at` 中仍晚于当前时间的最晚者，都没有则为空；不从回答文字推断。前端 `ComposerDock` 在引用的委托通知会发给其所属成员以外的成员时显示提示，不改投递和可见性规则。

**刷新合并与成员全文（T-191、T-192）。** 前端 `refreshSidebarAndActive` 单飞：进行中再来的事件只置一个标记，结束后补跑恰好一轮。`consoleApi.onServiceReachable` 在任何 HTTP 应答时通知控制器，事件流每收到一条数据也算可达，此时只清除网络错误横幅（`bannerFromNetwork`）。全局事件流仍从 `after=0` 开始。驱动方面，member mode 下一轮文本为本轮全部文字块按序以空行连接：Claude 用 `_ActiveTurn.run_blocks`，每次追加开始时重置，被暂存的较早运行保留其全文（`earlier_text`）；Codex 用 `_SessionState.messages` 记录每条完成的 `agentMessage`。非 member mode（委派）不变：Claude 用 `result.result`，Codex 用最后一条消息。

**发布构建（T-193、T-194）。** 发行名 `orchestra-agents`，版本 `0.1.0b1`，`__init__.py` 按此名读元数据。`ci.yml` 增加前端任务（`npm ci`、`vue-tsc`、vitest、`vite build`），全量检查的时限为 40 分钟（GitHub 的 Windows 机器比本机慢，原来的 15 分钟会在测试中途中断）；`release.yml` 在 `v*` 标签上构建前端、`uv build`，核对标签与 wheel 版本一致且 wheel 含 Console，再用 `gh release create` 发布（带 a/b/rc 后缀时为预发布），只有发布任务有写权限。sdist 不含 `tests/`、`scripts/`。`scripts/export_public.py` 只复制已跟踪文件，排除清单写在脚本里；隐私扫描在运行时读取家目录、仓库位置和 git 身份，脚本本身不含个人信息；断链报错，指向私有文件的链接改为纯文字；通过后 `git init` 并暂存，不提交。live 测试用的 MCP 回声服务移到 `tests/live/`。README 英文为主，另有 `README.zh-CN.md`，截图在 `docs/images/`。

**成员记录里的名字（T-195）。** `delivery.author_label(author, names)` 与 `history.py` 共用：成员写成 `显示名（编号）`，用户与 Orchestra 不变，未知编号只写编号。`TurnRunner` 每次投递用 `member_names` 从会话全部成员（含已移除）构造名字表，传给 `DeliveryBuilder`（端口新增可选参数 `names`）和 `render_history`。

**发布审核后的加固（T-197）。** `export_public.py` 在 `select` 之前调用 `check_clean`：`git status --porcelain --untracked-files=no` 非空就报错退出，导出内容因此总对应一个提交。CI 与 Release 的第三方 Action 固定到提交 SHA。Release 的校验步骤除版本与标签一致外，还要求 `src/orchestra/console/static/` 下每个文件都在 wheel 里，且 `app.html` 的每个引用都是本地相对路径并能在 wheel 中找到。KaTeX 字体按 OFL-1.1 单独声明，许可全文在 `licenses/`，经 `license-files` 进入 wheel 的 dist-info 和 sdist。

**公开 CI 暴露的问题（T-198、T-199）。** GitHub 的 Windows 机器与本机有三处差别：typer 在 GitHub Actions 上强制给帮助文字上色，测试用 `support.plain` 去色后再比较；机器慢，个人服务启动后自行读取的 `quota.snapshot` 和尚未结束的请求会被测试看到，断言改为不依赖它们是否已经发生；临时目录的权限条目不带继承标记，`/inheritance:r` 去不掉。最后一项是产品缺口：`restrict_to_current_user` 原来会留下直接设在文件上的条目，现在先 `/reset` 再授权。

### 13.9 真机门槛（全部未验证）

| 编号 | 问题 | 不通过时 |
|---|---|---|
| P-A | 三家无头直连会话里，MCP 代理能否拿到与驱动一致的会话号 | 该家委派标为不可用 |
| P-B | 代理进程的工作目录是否为成员目录（重点是 Codex 共享 app-server） | 该家委派标为不可用，或改为每成员一个进程 |
| P-C | 成员模式下的登录、用户设置、唯一一份 MCP（重点是 agy 目录） | 该家直连标为不可用 |
| P-D | 审批能否上抛并等待真人，含 Codex MCP elicitation | 该类动作保持拒绝 |
| P-E | 追加与停止的真实行为 | 按排队与「结果未确认」呈现 |
| P-F | 回收后恢复：权限、MCP、型号是否按新参数生效 | 恢复失败时提示新开 |
