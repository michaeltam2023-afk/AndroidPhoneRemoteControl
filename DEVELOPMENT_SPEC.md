# Android 设备群控平台开发规格（M1）

**状态：** 开发基线  
**配套文档：** [顶层功能设计](TOP_LEVEL_FUNCTIONAL_DESIGN.md)  
**目标版本：** M1 / 局域网最小可用版本  

## 1. 目标、范围与非目标

### 1.1 M1 目标

在同一 Wi-Fi 局域网内，由一台 Windows PC 管理最多 10 台安装普通 Android Agent APK 的 Android 设备，实现：

1. 安全配对、设备注册、在线状态和断线重连。
2. 硬件、系统、网络、Agent 及已安装软件版本信息采集，并保存至 PC 本地数据库。
3. 通过 Android 系统确认界面发起 APK 安装、卸载和版本核验。
4. 版本化配置下发及回执。
5. 受限 YAML/JSON 脚本的批量执行、日志、任务状态与结果证据。
6. PC GUI 全程异步，不因网络、数据库、文件传输或任务执行阻塞界面。
7. 保留可迁移至互联网控制平面的身份、消息和任务模型。

### 1.2 M1 基线环境

| 项目 | 规定 |
| --- | --- |
| 控制端 | Windows 10/11，Python 3.12+ |
| Android 设备 | 小米 8 青春版 |
| 系统基线 | Android 9（Pie）+ 官方稳定版 MIUI 11；记录且固定完整构建号 |
| 设备模式 | 普通 Android Agent APK；不使用 Device Owner，不依赖 root 或解锁 Bootloader |
| 网络 | 同一受信任 Wi-Fi；PC 和设备可相互访问；Agent 主动连接 PC |
| 规模 | 1 PC / 最多 10 台在线设备；默认任务并发为 3，范围 1–10 |
| 时间与时区 | PC 使用本地时区显示；通信及数据库以 UTC ISO-8601 保存 |

### 1.3 非目标

- M1 不实现实时投屏、录屏、人工远程触控或 WebRTC。
- M1 不支持互联网远程连接、多 PC 协作、多操作员界面或多租户。
- M1 不依赖 root、解锁 Bootloader、私有系统 API 或修改系统分区。
- M1 不以无线 ADB、scrcpy、uiautomator2 作为正式控制通道。
- M1 不允许任意 Shell、动态 Dex、动态原生库或未签名脚本执行。

**无线 ADB 定位：** 仅用于开发和故障排查。Android 11+ 的无线调试不能替代 Agent：它需要人工开启/配对，连接和端口不稳定，且不适用于无人值守和后续互联网架构。

## 2. 架构与职责

```mermaid
flowchart LR
  User["本机操作员"] --> UI["PC GUI\nPySide6 + qasync"]
  UI --> Core["Control Core\nasyncio"]
  Core --> DB["SQLite\n设备/任务/审计"]
  Core --> Files["PC Artifact Store\nAPK/日志/截图"]
  Core --> WSS["本机 WSS Agent Gateway"]
  A1["Android Agent 01"] -->|"Agent 主动 TLS 连接"| WSS
  A2["Android Agent 02"] -->|"Agent 主动 TLS 连接"| WSS
  A10["Android Agent 10"] -->|"Agent 主动 TLS 连接"| WSS
```

### 2.1 PC 控制端模块

| 模块 | 职责 | 技术要求 |
| --- | --- | --- |
| GUI | 设备、任务、应用包、脚本、日志、设置等页面 | PySide6；使用 qasync 驱动同一事件循环 |
| Control Core | 业务编排、权限/状态校验、任务调度 | Python `asyncio`；不得执行阻塞 I/O |
| Agent Gateway | 接收 Agent WSS 连接，认证、收发消息、心跳管理 | `asyncio` WebSocket；每台设备一个会话 |
| Pairing Service | 生成配对二维码/短码，确认设备公钥和证书指纹 | 一次性凭据、过期、审核 |
| Task Scheduler | 按设备串行、跨设备受控并发投递任务 | 默认 3；每设备同时仅一个执行任务 |
| Inventory Service | 处理设备快照和软件清单，生成版本差异 | 异步写入 SQLite |
| Artifact Service | 保存 APK、脚本附件、日志包、任务截图 | SHA-256 去重；文件 I/O 放入异步线程池 |
| Audit Service | 记录用户动作、命令、任务生命周期与异常 | 只追加，不允许 UI 修改 |

### 2.2 Android Agent 模块

| 模块 | 职责 |
| --- | --- |
| Bootstrap Activity | 首次打开、扫描配对二维码、引导并检查必要系统授权、显示连接状态 |
| Permission Diagnostics | 检查无障碍服务、通知、未知来源安装许可、MIUI 自启动/电池优化和网络状态 |
| ConnectionService | 前台服务；维护 WSS 连接、心跳、网络切换和指数退避重连 |
| Command Dispatcher | 校验消息、去重、入队、回执状态 |
| Task Executor | 串行执行任务，持久化检查点，输出步骤日志与结果 |
| Script Interpreter | 解析并运行受限 DSL；提供白名单动作与资源限制 |
| Package Manager | 通过系统安装器/卸载器发起交互式 APK 安装、卸载，并在确认后核验版本 |
| Inventory Collector | 收集硬件、系统、Agent、网络和安装软件清单 |
| Configuration Store | 保存并原子应用版本化配置，支持回滚 |
| Log Collector | 收集 Agent 日志和任务日志，批量上传 |

### 2.3 进程与线程规则

- PC 只有一个 Qt + `asyncio` 事件循环；以 `qasync.QEventLoop` 接管应用事件循环。
- 网络、SQLite、文件哈希、压缩和大文件复制不得在 GUI 回调中同步执行。
- 原生 CPU 密集型工作（哈希、压缩）使用 `asyncio.to_thread()` 或受限线程池；不得直接阻塞事件循环。
- GUI 状态只由主事件循环更新；后台协程通过信号或队列提交状态变更。
- Android 的网络与任务执行使用 Kotlin Coroutines；任何主线程 I/O 均为缺陷。

## 3. 普通 Agent 安装、授权与设备准备

### 3.1 设备准备清单

1. 获取并记录经验证的官方 MIUI 11 固件：构建号、SHA-256、Android 安全补丁日期。
2. 完成系统初始设置，连接受信任 Wi-Fi，并安装经签名校验的 Agent APK。
3. 首次打开 Agent，扫描控制端二维码并完成设备审核。
4. 逐台按 Agent 引导人工授予无障碍服务、通知、MIUI 自启动、忽略电池优化及（如需安装 APK）“安装未知应用”权限。
5. 检查前台服务、网络、安装应用和脚本自动化所需能力；上传第一份设备快照。
6. 保存设备标签、物理编号和固件基线；关闭未经回归验证的系统自动更新。

### 3.2 必做的 Phase 0 技术验证

下列事项未通过前，不进入批量功能开发：

| 编号 | 验证 | 通过标准 |
| --- | --- | --- |
| P0-01 | 普通 Agent 首次授权 | 安装后可完成配对；无障碍、通知、自启动/电池优化状态均可检测并显示 |
| P0-02 | Agent 保活与重连 | Wi-Fi 断开/恢复、Agent 被系统回收后，60 秒内恢复连接 |
| P0-03 | 交互式 APK 安装 | Agent 拉起 Android 系统安装确认；确认后可准确返回安装成功/取消/失败 |
| P0-04 | 交互式卸载与版本核验 | Agent 拉起系统卸载确认；确认后准确回传包名与版本状态 |
| P0-05 | 脚本自动化 | 至少完成启动应用、等待、点击、输入、断言、截图证据的一条链路 |
| P0-06 | 信息采集 | 设备、系统和已安装应用字段可稳定采集，重复采集可得出增删改差异 |

P0-03 和 P0-04 的系统确认是 M1 的既定行为，而非降级。若目标固件阻止 Agent 发起相应系统页面，M1 仅报告 `CAPABILITY_UNAVAILABLE`，不得通过 root、ADB 常驻连接或绕过系统授权实现。

## 4. PC GUI 功能规格

### 4.1 页面与最低功能

| 页面 | 最低功能 |
| --- | --- |
| 总览 | 在线/离线数量、运行中任务、失败任务、最近告警和连接地址 |
| 设备 | 列表、搜索、标签、详情、最新快照、软件清单、连接/能力状态 |
| 配对 | 创建 5 分钟有效的配对二维码/短码，显示待审核设备，允许批准/拒绝/吊销 |
| 分组 | 静态分组创建、编辑、成员批量添加/移除 |
| 任务 | 创建任务、选择设备/分组、设置变量/并发/超时/重试，查看逐设备状态 |
| 脚本 | 导入、校验、版本化、查看权限声明、试运行和历史结果 |
| 应用包 | 导入 APK、计算 SHA-256、读取包名/版本、选择设备批量安装/卸载 |
| 配置 | 编辑版本化 JSON、选择范围、下发、查看每设备回执、回滚到前一版本 |
| 日志与审计 | 按设备/任务/级别/时间过滤，导出诊断包和任务报告 |
| 设置 | PC 服务端口、证书指纹、存储目录、并发上限、日志保留期 |

### 4.2 交互约束

- 任何批量操作先展示目标设备数、设备列表摘要和不可逆影响，再要求确认。
- 任务创建后可取消未投递任务；已运行任务收到取消请求后应在当前安全步骤结束后停止。
- 单台设备的任务由 Agent 串行处理，PC 不应并发下发冲突任务。
- M1 不制作“设备占用锁”界面；以每设备单一任务队列保证一致性。数据模型保留可选 `lease_id` 字段，供后续多人协作扩展。
- UI 列表刷新采用增量模型更新，禁止为每条日志重绘整个设备列表。

## 5. Android Agent 功能规格

### 5.1 Agent 状态机

```mermaid
stateDiagram-v2
  [*] --> Unprovisioned
  Unprovisioned --> Pairing: Agent 已安装且完成最低本地授权
  Pairing --> PendingApproval: 提交配对请求
  PendingApproval --> Online: PC 批准并签发凭据
  PendingApproval --> Pairing: 拒绝或配对过期
  Online --> Executing: 接收任务
  Executing --> Online: 完成/失败/取消
  Online --> Reconnecting: 断网或会话失效
  Reconnecting --> Online: 重连成功
  Reconnecting --> Offline: 长时间不可达
  Offline --> Reconnecting: 网络恢复
```

### 5.2 前台服务和重连

- 已配对设备的 `ConnectionService` 使用前台服务，展示可见、低干扰的“Agent 已连接/正在重连”通知。
- 网络可用时立即尝试连接；失败采用 1、2、4、8、16、30、60 秒指数退避并加入随机抖动。
- 网络切换、进程重启或 WebSocket 关闭后，从持久化检查点恢复会话。
- 连续 15 分钟无法连接时，上报/记录 `offline`；恢复后先同步能力、配置版本和未完成任务状态。

### 5.3 设备清单采集

每次配对成功、Agent 启动、配置变更后及每 24 小时采集一次；PC 也可发起 `inventory.collect`。

| 分类 | 必填字段 |
| --- | --- |
| 身份 | `device_id`、品牌、型号、设备代号、序列号（若系统允许） |
| 硬件 | CPU ABI、核心数、内存总量、总/可用存储、电池等级/充电状态 |
| 系统 | Android 版本、API Level、安全补丁日期、MIUI/ROM 构建号、时区、语言 |
| 网络 | Wi-Fi SSID（如有权限）、本地 IP、信号等级、连接类型 |
| Agent | packageName、versionName、versionCode、协议版本、无障碍/通知/未知来源安装/电池优化状态、最后启动时间 |
| 软件 | 包名、应用名、versionName、versionCode、首次/最后安装时间、是否系统应用 |

采集失败字段使用 `null` 并附带 `unavailable_reason`；不得以空字符串伪造有效值。

### 5.4 配置模型

配置文件为 JSON，包含 `config_id`、`version`、`issued_at`、`payload_sha256` 和 `payload`。仅在整体校验成功后原子替换当前配置。

```json
{
  "config_id": "agent-default",
  "version": 3,
  "payload": {
    "heartbeat_seconds": 30,
    "inventory_interval_hours": 24,
    "log_level": "INFO",
    "allowed_script_ids": ["sample-login-check"]
  }
}
```

保留当前版本和前一版本。应用失败时不覆盖有效配置，并返回 `config.apply.failed` 与结构化错误。

## 6. 通信、配对与安全

### 6.1 传输选择

M1 使用 Agent 到 PC 的 `WSS` 长连接，PC 本机监听可配置端口。所有业务协议独立于 IP 地址和局域网发现；未来只需将控制端地址改为云控制平面地址。

局域网发现可使用 mDNS 作为便利功能，但正式配对必须通过二维码或短码，不能因为发现到 IP 而建立信任。

### 6.2 配对流程

1. PC 生成 `pairing_id`、256 位随机一次性密钥、过期时间（5 分钟）和本机 TLS 证书 SHA-256 指纹。
2. 二维码包含控制端 WSS 地址、`pairing_id`、一次性密钥和证书指纹。
3. Agent 扫码后验证证书指纹，生成 Android Keystore 密钥对，提交公钥、硬件摘要和能力清单。
4. PC 显示待审核设备。操作员批准后生成稳定的 UUID `device_id`，并下发设备凭据。
5. Agent 仅信任绑定的控制端公钥/证书指纹，后续使用设备凭据完成认证。
6. 吊销设备时，PC 标记凭据失效；Agent 下次连接被拒绝并清除远程任务能力。

### 6.3 消息信封

所有 WSS 文本消息使用 UTF-8 JSON，二进制附件不经控制通道传输。最大单消息为 256 KiB；日志按批次拆分。

```json
{
  "protocol_version": 1,
  "message_id": "uuid",
  "type": "task.accepted",
  "sent_at": "2026-08-23T12:00:00Z",
  "device_id": "uuid",
  "request_id": "uuid",
  "payload": {}
}
```

| 字段 | 规则 |
| --- | --- |
| `protocol_version` | M1 固定为 1；未知大版本拒绝连接 |
| `message_id` | 全局 UUID；接收方保存近期 ID 用于去重 |
| `type` | 小写点分命名，例如 `inventory.report` |
| `sent_at` | UTC ISO-8601；仅用于诊断，不可作为任务排序唯一依据 |
| `device_id` | 配对完成后的消息必须存在且与会话匹配 |
| `request_id` | 一个请求链路内保持不变；日志和审计必须带该字段 |

### 6.4 M1 消息类型

| 方向 | 类型 | 用途 |
| --- | --- | --- |
| Agent → PC | `agent.hello` | 会话建立、版本和能力上报 |
| 双向 | `session.heartbeat` / `session.ack` | 在线状态与时钟诊断 |
| PC → Agent | `task.dispatch` / `task.cancel` | 投递或取消具体设备任务 |
| Agent → PC | `task.accepted` / `task.progress` / `task.completed` | 任务生命周期 |
| PC → Agent | `inventory.collect` | 发起立即采集 |
| Agent → PC | `inventory.report` | 设备快照及软件清单 |
| PC → Agent | `config.apply` | 下发版本化配置 |
| Agent → PC | `config.applied` / `config.apply.failed` | 配置回执 |
| Agent → PC | `log.batch` | Agent/任务日志批量上传 |
| 双向 | `error` | 协议或业务错误 |

### 6.5 安全约束

- WSS 是唯一正式控制通道；禁止明文 HTTP、UDP 控制指令和基于 IP 白名单的身份认证。
- PC 首次启动生成本地 CA/服务端证书；私钥不进入源码库，证书指纹由二维码传递并由 Agent 固定。
- 设备私钥只保存于 Android Keystore；控制端数据库只保存公钥指纹和凭据元数据。
- 配对密钥一次性使用且 5 分钟过期；连续失败 5 次后该会话失效。
- 任务、脚本、配置和 APK 均需 SHA-256 校验；不匹配即拒绝执行。
- M1 本机操作员使用本地系统会话；每个发起动作仍写入 `audit_events`。互联网版本再增加账号、RBAC、审批和数据访问授权。

## 7. 任务调度与状态模型

### 7.1 任务对象

```json
{
  "task_id": "uuid",
  "kind": "script.execute",
  "target_device_ids": ["uuid"],
  "artifact_id": "optional-uuid",
  "parameters": {},
  "idempotency_key": "uuid",
  "timeout_seconds": 600,
  "max_attempts": 1,
  "created_at": "2026-08-23T12:00:00Z"
}
```

- 一个批量操作生成一个逻辑任务和多个 `task_executions`，每台设备独立追踪。
- PC 同时最多投递 `global_concurrency` 个执行实例；默认值为 3。
- 同一设备必须串行执行。该规则代替 M1 的设备锁 UI，防止安装、配置和脚本互相干扰。
- `idempotency_key` 在设备维度唯一；Agent 对已完成键返回上次结果，不重复执行有副作用操作。

### 7.2 执行状态

```mermaid
stateDiagram-v2
  [*] --> queued
  queued --> dispatched
  dispatched --> accepted
  accepted --> running
  accepted --> awaiting_user_confirmation
  awaiting_user_confirmation --> running: 用户确认
  awaiting_user_confirmation --> cancelled: 用户取消
  awaiting_user_confirmation --> timed_out
  running --> succeeded
  running --> failed
  running --> cancelled
  queued --> cancelled
  dispatched --> timed_out
  accepted --> timed_out
  running --> timed_out
```

状态为终态后不可回退。PC 与 Agent 断线期间，PC 可显示 `dispatched` 或 `accepted`；重连后依据 Agent 的持久化执行记录对账。

### 7.3 M1 任务类型

| `kind` | 参数 | 成功条件 |
| --- | --- | --- |
| `inventory.collect` | `include_apps` | 生成有效设备快照 |
| `config.apply` | `config_artifact_id` | Agent 回执指定版本已原子应用 |
| `app.install` | APK artifact、预期包名/版本 | 已在设备端完成系统确认，且 PackageManager 版本匹配 |
| `app.uninstall` | 包名 | 已在设备端完成系统确认，且包不存在或符合预期状态 |
| `script.execute` | 脚本 artifact、变量 | 所有脚本步骤成功，或按脚本声明完成 |
| `agent.diagnostics` | 日志时间范围 | 诊断包已生成并完成哈希校验 |

## 8. 脚本 DSL 规格

### 8.1 原则

- 脚本采用 YAML 或 JSON；导入后转为标准 JSON 并计算内容哈希。
- 每份脚本声明版本、最小 Agent 版本、所需能力、变量模式、最大执行时间。
- 解释器仅允许白名单动作；无反射、Shell、任意 JavaScript、文件系统路径和自定义网络目标。
- 单脚本默认最大 10 分钟，单步默认最大 30 秒，循环最大 50 次；超限失败。

### 8.2 支持动作

| 动作 | 说明 |
| --- | --- |
| `launch` | 启动指定包名或 Activity |
| `wait_text` / `wait_id` | 等待无障碍节点出现 |
| `tap_text` / `tap_id` | 点击唯一匹配节点 |
| `input_text` | 向已聚焦输入控件输入变量或文本 |
| `swipe` | 按坐标执行滑动，限制坐标在屏幕范围内 |
| `back` / `home` | 系统导航动作 |
| `assert_text` / `assert_id` | 断言页面状态 |
| `wait` | 有上限的延时 |
| `if` / `repeat` | 有上限的条件和循环 |
| `screenshot` | 保存当前步骤证据；M1 不作实时传输 |
| `log` | 输出结构化脚本日志 |

所有 UI 自动化动作依赖 AccessibilityService。若服务未授权或不可用，任务返回 `CAPABILITY_UNAVAILABLE`，不得使用替代绕过方式。

### 8.3 示例

```yaml
version: 1
id: sample-login-check
min_agent_version: 0.1.0
required_capabilities: [accessibility]
timeout_seconds: 180
variables:
  account: {type: string, required: true}
steps:
  - launch: com.example.app
  - wait_text: {value: 登录, timeout_seconds: 15}
  - tap_text: 登录
  - input_text: "${account}"
  - screenshot: login-state
  - assert_text: 欢迎
```

## 9. 文件与制品规格

### 9.1 本地制品存储

M1 的制品保存在 PC 本地受控目录，路径不得由外部输入决定。建议布局：

```text
data/
  artifacts/
    sha256/ab/cd/<hash>
  reports/
  exports/
```

制品元数据进入 SQLite；物理内容按 SHA-256 去重。写入采取“临时文件 → 计算哈希 → 原子移动”流程，失败时删除临时文件。

### 9.2 APK 处理

1. GUI 导入 APK 后异步计算 SHA-256，并解析包名、`versionName`、`versionCode`、签名证书摘要。
2. 创建安装任务时必须指定预期包名与版本，Agent 执行后使用 PackageManager 核验。
3. Agent 下载/接收 APK 后先校验哈希，再经 `FileProvider` 启动 Android 系统安装确认界面；任务进入 `awaiting_user_confirmation`。
4. 卸载使用 Android 系统卸载确认界面，同样进入 `awaiting_user_confirmation`。
5. 安装、卸载取消或失败必须上报系统错误、包名和操作阶段；不得只返回“失败”。

M1 可使用 WSS 分块传输小型 APK（每块不超过 256 KiB），但接口必须抽象为 `ArtifactProvider`。互联网阶段替换为对象存储预签名 URL，不修改任务协议。

## 10. SQLite 数据模型

建议使用 SQLite WAL 模式与异步访问层。所有表含 `created_at`、`updated_at`（审计表除外）及 UTC 时间戳。

| 表 | 关键列 |
| --- | --- |
| `devices` | `device_id`、名称、品牌、型号、状态、公钥指纹、最后在线、当前配置版本、`lease_id`（预留） |
| `device_sessions` | 会话 ID、设备 ID、连接/断开时间、远端地址、Agent/协议版本、断开原因 |
| `device_snapshots` | 快照 ID、设备 ID、采集时间、硬件/系统/网络 JSON、内容哈希 |
| `installed_apps` | 设备 ID、包名、版本名、versionCode、系统应用标志、首次/最后采集时间 |
| `groups` / `group_members` | 分组及成员关系 |
| `artifacts` | ID、类型、SHA-256、大小、相对路径、元数据 JSON、保留截止时间 |
| `scripts` | 脚本 ID、版本、artifact ID、哈希、能力声明、状态 |
| `configs` | 配置 ID、版本、artifact ID、哈希、状态 |
| `tasks` | 逻辑任务、类型、参数、创建来源、全局状态 |
| `task_executions` | 任务、设备、状态、幂等键、步骤、尝试次数、开始/结束、错误码、结果 JSON |
| `task_events` | 执行 ID、序号、时间、级别、事件类型、内容 JSON |
| `audit_events` | request ID、操作者、本地动作、目标、结果、时间、详情 JSON |
| `pairing_sessions` | 配对 ID、密钥摘要、过期时间、状态、待配对设备信息 |

`task_executions(device_id, idempotency_key)` 建立唯一索引；`installed_apps(device_id, package_name)` 建立唯一索引。

## 11. 错误、日志与可观测性

### 11.1 标准错误码

| 错误码 | 含义 |
| --- | --- |
| `AUTH_FAILED` | 配对、设备凭据或会话认证失败 |
| `PROTOCOL_UNSUPPORTED` | 协议版本不兼容 |
| `DEVICE_OFFLINE` | 任务投递时设备不可达 |
| `CAPABILITY_UNAVAILABLE` | 无障碍、系统安装器、后台运行或所需能力不可用 |
| `VALIDATION_FAILED` | 参数、脚本、配置或哈希校验失败 |
| `TIMEOUT` | 命令或步骤超过时限 |
| `CANCELLED` | 用户或策略取消 |
| `PACKAGE_INSTALL_FAILED` | APK 安装阶段失败 |
| `PACKAGE_UNINSTALL_FAILED` | APK 卸载阶段失败 |
| `SCRIPT_ASSERTION_FAILED` | 脚本断言不成立 |
| `INTERNAL_ERROR` | 未分类内部异常；必须带安全的诊断 ID |

### 11.2 日志规范

- 每条日志至少含：UTC 时间、级别、组件、`device_id`（如适用）、`task_id`（如适用）、`request_id`、事件代码和消息。
- Agent 每 5 秒或累计 64 KiB 上传一次日志批次；任务完成时立即刷新。
- PC 日志按天滚动；原始任务日志、截图和 APK 不写入 Git。
- 默认保留：运行日志 30 天、任务日志/截图 90 天、APK 直到手动删除。后续可配置。

### 11.3 M1 指标

- 在线设备数、过去 24 小时在线率、重连次数。
- 每种任务的成功率、P50/P95 执行时长、超时率和错误码分布。
- Agent 心跳延迟、任务队列长度、PC 磁盘占用、SQLite 写入失败次数。

## 12. 互联网演进约束

M1 虽部署在 PC，但必须遵守下列约束，避免后续重构：

1. Agent 一律主动连接一个可配置的 `control_plane_url`，不得把 PC 局域网 IP 编入任务或设备身份。
2. 稳定身份使用 `device_id` 和设备密钥，绝不使用 MAC、IMEI 或 IP 作为主键。
3. 业务消息和任务状态与传输位置无关；本机 WSS Gateway 可被云端 Gateway 替换。
4. 文件访问通过 `ArtifactProvider` 抽象；后续替换为对象存储预签名 URL。
5. 每个资源从 M1 起保留 `organization_id` 可空字段；互联网版迁移为必填并启用 RBAC。
6. 屏幕能力以 `screen_stream` capability 标识预留；后续使用 WebRTC + TURN，而非 WSS 视频传输。

## 13. 项目阶段与交付物

| 阶段 | 交付物 | 完成标准 |
| --- | --- | --- |
| P0：可行性验证 | 固件基线、普通 Agent 授权说明、6 项 P0 验证报告 | 第 3.2 节全部通过 |
| P1：通信与注册 | PC Gateway、Agent 配对、设备列表、心跳、SQLite | 10 台可配对并稳定在线 8 小时 |
| P2：采集与配置 | Snapshot、软件清单、配置下发/回执、日志 | 可查询历史快照和软件版本差异 |
| P3：应用与任务 | APK 制品、安装/卸载、队列、任务详情、审计 | 10 台批量任务可追溯、可取消、结果准确 |
| P4：脚本自动化 | DSL、解释器、无障碍适配、证据 | 示例脚本可受控并发运行并输出完整报告 |
| P5：稳定性 | 断网、重启、异常恢复、压力测试、安装包 | 满足第 14 节验收 |

## 14. M1 验收标准

1. 10 台小米 8 青春版在相同 Android 9 + MIUI 11 基线上完成 Agent 安装、必要系统授权与配对，并稳定在线 8 小时。
2. 任一设备断开/恢复 Wi-Fi、Agent 进程重启后，60 秒内重连；已接受任务状态不丢失、不重复执行。
3. PC 端能查看并查询每台设备的硬件、系统、Agent 和安装应用版本；两次采集间可显示应用新增、移除和版本变化。
4. 可向目标设备批量下发配置，并显示每台设备的应用版本、成功或结构化失败原因。
5. APK 安装、卸载与版本核验均能逐设备报告；UI 和结果必须准确显示“等待设备端确认”、确认成功、用户取消或系统失败。
6. 一份白名单 DSL 脚本可在 10 台设备上以并发 3 执行，支持超时、失败、取消、日志和截图证据。
7. 在心跳、日志上传、数据库写入和 APK 传输期间，PC GUI 保持响应；不得出现主线程同步 I/O。
8. PC 重启后可恢复设备、制品、任务和审计数据；Agent 重连后状态一致。
9. 未配对设备、过期配对码、错误证书指纹、无效哈希和未知协议版本均被拒绝并生成审计记录。

## 15. 开发前待办

- [ ] 获取并冻结小米 8 青春版的目标 MIUI 11 固件构建号与校验值。
- [ ] 用一台小米 8 青春版完成 Agent 安装、配对和全部必要系统授权，记录逐步操作和失败恢复方式。
- [ ] 验证目标固件上 Agent 拉起系统安装/卸载确认界面的能力，并记录成功、取消和失败回执。
- [ ] 确认 Agent 的应用签名证书、包名和升级签名策略。
- [ ] 搭建最小 WSS 回环连接和二维码配对 PoC。
- [ ] 确认无障碍服务在目标 MIUI 固件上的授权、重启后保持与异常提示行为。
