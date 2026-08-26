# P3-C APK 分块交付与交互式安装

P3-C 在 P3-A 的受控 APK 制品和 P3-B 的持久任务队列之上实现 `app.install`。普通 Android Agent 不使用 root、ADB、隐藏 API 或静默安装；每台设备均由 Android `PackageInstaller` 的系统界面确认。

## 任务创建

操作员在“任务”页选择已导入、状态为 `ready` 的 APK 与在线设备。控制端只接受 `artifact_id`，并从 P3-A 制品记录固化如下参数：

```json
{
  "artifact_id": "UUID",
  "sha256": "64 位小写十六进制",
  "size_bytes": 123456,
  "package_name": "com.example.app",
  "version_name": "1.2.3",
  "version_code": 123,
  "certificate_sha256": "64 位小写十六进制"
}
```

因此 GUI 输入、后续数据库记录和传输内容不能替换包名、版本或哈希。创建任务前会显示完整 APK SHA-256、目标版本和“需设备端人工确认”的二次确认提示。

## WSS 分块协议

所有消息沿用同一个安装任务 `request_id`，并通过已配对的 TLS WebSocket 会话发送。二进制 APK 不直接进入任务消息，而是按以下顺序交付：

1. `task.dispatch`（`kind: "app.install"`）
2. Agent 持久化执行记录并发送 `task.accepted`
3. PC 发送 `artifact.transfer.start`
4. PC 按序号从零开始发送 `artifact.transfer.chunk`
5. PC 发送 `artifact.transfer.complete`
6. Agent 校验成功后发送 `artifact.transfer.ack`，否则发送 `artifact.transfer.failed`

`start` 含固化任务参数、`chunk_size` 和 `total_chunks`。每个 `chunk` 含 `task_id`、`execution_id`、`artifact_id`、`sha256`、`sequence`、`total_chunks` 及 `data_base64`。完成消息再次给出制品 ID、哈希、总字节数和块数。

当 SHA-256 已通过但 APK 归档元数据不匹配时，`artifact.transfer.failed` 可包含如下 `metadata_verification` 诊断对象。控制端校验 `expected` 与该安装任务的固化参数完全一致后，将其写入任务事件、任务结果和 Agent 日志；不会记录 APK 路径或内容。

```json
{
  "expected": {
    "package_name": "com.example.app",
    "version_name": "1.2.3",
    "version_code": 123,
    "certificate_sha256": "<控制端导入时的证书摘要>"
  },
  "actual": {
    "package_name": "com.example.app",
    "version_name": "1.2.3",
    "version_code": 123,
    "certificate_sha256": ["<设备解析到的全部 APK 内容签名证书摘要>"]
  },
  "mismatches": ["certificate_sha256"]
}
```

`mismatches` 仅为 `package_name`、`version_name`、`version_code`、`certificate_sha256` 或 `archive_parse`；若 Android 无法解析归档，`actual` 为空且该列表为 `["archive_parse"]`。

控制通道的消息上限仍是 256 KiB；原始块固定为 180 KiB，Base64 与 JSON 信封后仍保留余量。控制端在每次发送前再次测量 UTF-8 信封长度，超限即拒绝发送。`ArtifactProvider` 继续是唯一内容读取抽象，未来切换对象存储预签名 URL 不改变任务参数或设备侧校验。

## 设备侧安全边界

Agent 以单一顺序队列处理任务和分块消息，防止并发消息打乱顺序。APK 仅写入应用私有缓存目录，并执行：

1. 校验任务、执行、制品 ID 和分块序号；拒绝漏块、重复块、越界块或 Base64 错误。
2. 校验接收大小与 SHA-256。
3. 使用 `PackageManager.getPackageArchiveInfo` 校验 APK 的包名、`versionName`、`versionCode` 和签名证书 SHA-256。
4. 仅对完全匹配的 APK 建立 `PackageInstaller` 安装会话。

若“安装未知应用”能力未授予，安装任务以 `PACKAGE_INSTALL_FAILED` 结束，不会尝试绕过系统设置。`STATUS_PENDING_USER_ACTION` 会把任务置为 `awaiting_user_confirmation` 并拉起 Android 官方确认页；用户取消为 `cancelled/USER_CANCELLED`。安装成功后，Agent 使用 `PackageManager` 重新查询包名及版本，版本不匹配报告 `PACKAGE_INSTALL_VERIFICATION_FAILED`。

传输错误使用 `ARTIFACT_TRANSFER_*` 明细并终结为 `ARTIFACT_TRANSFER_FAILED`；这些事件和完整的设备执行结果会写入任务审计记录。元数据校验失败同时返回期望值、实际值和不一致字段，以便区分导入工具、APK 签名轮换和设备侧解析兼容性问题。

## 重连与幂等

`idempotency_key` 和任务检查点保存在 Android Keystore 支持的加密偏好中。连接中断后，Agent 会重放已接受的任务；控制端收到重复 `task.accepted` 时，从 `artifact.transfer.start` 重新开始该制品的确定性传输。未完成的私有缓存文件不会被直接安装。
