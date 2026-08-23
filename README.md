# AHRC — Android 设备群控平台

当前实现为 `DEVELOPMENT_SPEC.md` 的 P1 控制端基线，聚焦配对、注册、WSS 会话和心跳持久化。Android Agent 与 PySide6 GUI 仍属于后续切片。

## 开发环境

需要 Python 3.12+。创建虚拟环境后安装项目：

```powershell
python -m pip install -e .
$env:PYTHONPATH = "src"
python -m unittest discover -s tests -v
```

## 已实现的安全边界

- 协议 v1 的 UTF-8 JSON 信封校验，最大 256 KiB；未知版本和消息类型拒绝。
- 五分钟、一次性且连续五次失败即失效的配对密钥。
- 操作员审核后签发稳定 `device_id` 与一次性返回的设备凭据；控制端仅存凭据哈希。
- TLS 1.2+ WSS 网关适配器；设备通过凭据认证后才能建立会话。
- SQLite WAL 的异步访问封装；会话、设备状态与审计事件均写入本地库。

启动网关（需由部署脚本生成并保护证书私钥）：

```powershell
ahrc-gateway --cert .\secrets\server.crt --key .\secrets\server.key
```
