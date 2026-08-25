# P2-B 版本化配置协议

配置消息使用协议 v1 的 WSS JSON 信封，并沿用同一个 `request_id` 完成下发与回执关联。配置内容的 SHA-256 基于 UTF-8 JSON 紧凑表示计算：键按 Unicode 代码点排序、分隔符为 `,` 和 `:`、不转义非 ASCII 字符。

## `config.apply`（PC → Agent）

```json
{
  "config_id": "agent-default",
  "version": 3,
  "issued_at": "2026-08-25T12:00:00.000Z",
  "payload_sha256": "<64 位小写 SHA-256>",
  "payload": {
    "heartbeat_seconds": 30,
    "inventory_interval_hours": 24,
    "log_level": "INFO",
    "allowed_script_ids": ["sample-login-check"]
  }
}
```

`config_id` 为 1–64 位小写字母、数字和连字符，首字符为小写字母；`version` 为正整数。同一 ID 的低版本不能覆盖当前版本；同一版本仅可重复应用内容哈希相同的配置。

当前 M1 payload 必须包含：

- `heartbeat_seconds`：5–3,600 秒整数；
- `inventory_interval_hours`：1–168 小时整数；
- `log_level`：`DEBUG`、`INFO`、`WARNING` 或 `ERROR`；
- `allowed_script_ids`：最多 100 个不重复 ID。

Agent 先完整校验 ID、时间、字段范围和哈希，再用加密 SharedPreferences 的一次 `commit()` 原子保存当前配置，同时保留前一版本。成功后新心跳/清单周期在下一轮调度生效，并触发一次库存上报。

## 回执（Agent → PC）

成功使用 `config.applied`：

```json
{
  "config_id": "agent-default",
  "version": 3,
  "payload_sha256": "<64 位小写 SHA-256>",
  "applied_at": "2026-08-25T12:00:03.000Z",
  "already_applied": false
}
```

失败使用 `config.apply.failed`，字段为相同的 ID、版本、哈希，以及 `error_code`、`error_message`、`failed_at`。PC 只接受与已下发 `request_id` 和配置哈希完全一致的回执；所有下发和回执写入审计，设备最新成功版本更新至 `devices.current_config_version`。
