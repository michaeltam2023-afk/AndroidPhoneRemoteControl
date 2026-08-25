# P2-C Agent 结构化日志协议

`log.batch` 使用协议 v1 的 WSS JSON 信封。日志只能由已认证的 Agent 发往 PC；PC 回应同一 `request_id` 的 `session.ack`，Agent 收到该回执后才从本地队列删除相应事件。

## 发送策略与安全边界

- Agent 在加密 SharedPreferences 中保留待发送事件；离线、进程重启或发送未获回执时保留并重传。
- 每 5 秒上传一次待发送日志；累计达到 64 KiB 时立即尝试上传。单批最多 60 KiB，低于协议信封的 256 KiB 上限。
- 每个事件都有稳定的 UUID `event_id`。PC 按该 ID 幂等写入，重复上传不会产生重复日志。
- 待发送队列最大 512 KiB；超过该上限时按时间丢弃最旧事件，避免离线设备无限占用存储。
- `details` 不得包含设备凭据、配对密钥、密码、令牌或 Authorization 值。PC 对这些已知敏感字段名直接拒绝整个批次。

## `log.batch` 负载

```json
{
  "entries": [
    {
      "event_id": "b2b46d50-30f3-4ee8-968e-74e9eebee3b7",
      "occurred_at": "2026-08-25T12:00:00Z",
      "level": "INFO",
      "component": "inventory",
      "request_id": "b7a7a77c-a8b1-48c5-822f-60f60c6d3b85",
      "task_id": null,
      "event_code": "INVENTORY_REPORT_SENT",
      "message": "Inventory report sent to the control plane",
      "details": {"include_apps": true}
    }
  ]
}
```

约束如下：

| 字段 | 规则 |
| --- | --- |
| `entries` | 非空数组，最多 256 项，编码后最多 240 KiB。 |
| `event_id`、`request_id` | UUID；`event_id` 是持久化去重键。 |
| `occurred_at` | 含时区的 ISO-8601 UTC 时间。 |
| `level` | `DEBUG`、`INFO`、`WARNING` 或 `ERROR`。Agent 使用已下发 `log_level` 作为最小记录级别。 |
| `component` | 小写字母开头，后续可含小写字母、数字、`.`、`_`、`-`，最长 64 字符。 |
| `task_id` | 可选 UUID；P2 尚无任务执行器时为 `null`。 |
| `event_code` | 大写字母开头的稳定事件码，最长 64 字符。 |
| `message` | 非空、最多 4,096 字符的安全诊断文字。 |
| `details` | 可选 JSON 对象，最多 8 KiB，禁止凭据材料。 |

## 控制端持久化与查询

PC 将事件写入 SQLite `agent_log_events`，保存设备、发生/接收时间、级别、组件、请求链路、可选任务 ID、事件码、消息与结构化详情；`event_id` 为主键。每个接受的批次均生成仅含接收/重复计数的审计记录，不把原始日志内容复制进审计表。

控制台的“设备日志”页按设备、级别查询最近 300 条事件；选择一条可查看请求 ID、任务 ID、控制端接收时间及详情。
