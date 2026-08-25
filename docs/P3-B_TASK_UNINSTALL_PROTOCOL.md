# P3-B 任务调度与交互式卸载

P3-B 建立 M1 的持久任务队列，并先实现 `app.uninstall`。普通 Android Agent **不会**使用 root、ADB、隐藏 API 或静默卸载；每次卸载均由 Android `PackageInstaller` 的系统确认界面完成。

## 调度规则

- 一个逻辑任务在 `tasks` 中保存；每个目标设备生成一个 `task_executions` 记录。
- 默认全局同时投递不超过 3 个执行实例（可配置范围 1–10）；每台设备始终只允许一个活动实例。
- 离线设备保留 `queued`，其 Agent 完成 `agent.hello` 后由网关触发调度。
- 控制端重启时，尚未收到 `task.accepted` 的 `dispatched` 实例会退回 `queued`；已接受或正在执行的实例等待 Agent 利用其加密检查点回传当前状态。
- 每设备的 `idempotency_key` 唯一。Agent 收到相同键时只重发已保存状态，不会再次请求卸载。

## `task.dispatch`

控制端向已认证设备发送：

```json
{
  "task_id": "uuid",
  "execution_id": "uuid",
  "kind": "app.uninstall",
  "idempotency_key": "uuid",
  "timeout_seconds": 600,
  "parameters": {"package_name": "com.example.app"}
}
```

`package_name` 必须是至少两段的合法 Android 包名，超时范围为 30–3600 秒。当前 P3-B 只接受这一种 `kind`。

## Agent 生命周期回执

| 消息 | 负载要点 | 含义 |
| --- | --- | --- |
| `task.accepted` | `task_id`、`execution_id`、`idempotency_key`、`accepted_at` | Agent 已将请求写入 Keystore 加密存储。 |
| `task.progress` | `state` 为 `running` 或 `awaiting_user_confirmation`、`occurred_at` | 已请求系统卸载，或正等待设备前的人工确认。 |
| `task.completed` | `status` 为 `succeeded`、`failed` 或 `cancelled`，以及 `result` | 系统结果已到达，且成功时已使用 `PackageManager` 验证包不存在。 |

失败和取消包含结构化 `error_code`、`error_message`。典型错误包括 `USER_CANCELLED`、`PACKAGE_UNINSTALL_FAILED`、`PACKAGE_UNINSTALL_VERIFICATION_FAILED`、`CAPABILITY_UNAVAILABLE` 与 `AGENT_SELF_UNINSTALL_FORBIDDEN`。Agent 自身包名会被拒绝，以保证结果能够回传。系统取消映射为 `cancelled`，不会被误报为成功。

Android 的状态 receiver 仅在应用内注册（`exported=false`），并将记录写入 Keystore 加密偏好存储。网络断开期间状态不会丢失；下次 WSS 会话建立后 Agent 会重放 `accepted`、进度或最终结果，让控制端完成对账。

## 操作员界面

“任务”页只显示可勾选的在线设备。创建前会列出目标数量、设备名和不可逆影响，要求二次确认；创建任务后，可查看每台设备的投递、系统确认、完成时间、错误和验证结果。

P3-B 不包含 APK 上传、分块交付和安装任务；这些属于后续 P3-C，以便把文件完整性校验与安装确认单独验证。
