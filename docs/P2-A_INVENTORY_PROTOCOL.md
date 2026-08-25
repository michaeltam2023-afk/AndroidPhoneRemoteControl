# P2-A 设备清单协议

所有消息沿用 `DEVELOPMENT_SPEC.md` 第 6.3 节的 JSON 信封：`protocol_version=1`、`message_id`、`request_id`、`sent_at` 均为必填；已配对设备还必须携带与会话一致的 `device_id`。传输为 WSS 文本帧，完整信封不得超过 256 KiB。

## `inventory.collect`（PC → Agent）

```json
{
  "type": "inventory.collect",
  "request_id": "uuid",
  "payload": { "include_apps": true }
}
```

`include_apps` 可省略，省略时为 `true`；存在时必须是布尔值。Agent 以同一 `request_id` 返回报告。PC 只向当前在线且已认证的会话投递请求，并写入审计事件。

## `inventory.report`（Agent → PC）

```json
{
  "type": "inventory.report",
  "request_id": "uuid",
  "payload": {
    "collected_at": "2026-08-25T12:00:00.000Z",
    "hardware": {},
    "system": {},
    "network": {},
    "agent": {},
    "applications_included": true,
    "applications": []
  }
}
```

`collected_at` 和应用的 `first_install_at` / `last_update_at` 都是带时区的 ISO-8601 UTC 时间。`hardware`、`system`、`network`、`agent` 均为对象，且核心字段由 PC 严格校验：

- 硬件：品牌、制造商、型号、设备代号、ABI、CPU 核数、内存、总/可用存储、电量与充电状态。
- 系统：Android/API、安全补丁、构建号、时区、语言。
- 网络：连接类型、本机 IP、Wi-Fi SSID、信号等级。
- Agent：包名、版本、协议版本、启动时间、能力、无障碍/通知/未知来源安装/电池优化状态。
- 软件：包名、应用名、版本、首次/最后安装时间、系统应用标志；最多 2,000 条，包名不得重复。

可选字段采集不到时必须为 `null`，并带同级 `<field>_unavailable_reason`。若软件清单未被采集，`applications_included=false`、`applications=[]`，且必须给出 `applications_unavailable_reason`；PC 不会据此把先前应用标记为已卸载。

为保证完整信封可发送，`inventory.report` 的 payload 上限为 255 KiB。若完整软件清单超限，Agent 报告 `applications_included=false` 和 `report_too_large`，而不是截断清单。

PC 为每份报告创建不可变的 `device_snapshots` 记录；当且仅当完整软件清单存在时，才在同一 SQLite 事务内更新 `installed_apps` 当前状态并计算新增、移除和版本/属性变化。
