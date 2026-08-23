# AHRC — Android 设备群控平台

当前实现为 `DEVELOPMENT_SPEC.md` 的 P1 控制端基线，包含配对、注册、WSS 会话、心跳持久化及基础 PySide6 GUI。Android Agent、库存采集和任务调度仍属于后续切片。

## 开发环境

需要 Python 3.12+。创建虚拟环境后安装项目：

```powershell
python -m pip install -e .
$env:PYTHONPATH = "src"
python -m unittest discover -s tests -v
```

## 桌面控制台

启动本地控制台：

```powershell
ahrc-console --database .\data\ahrc.sqlite3
```

控制台现含两个 P1 页面：

- **设备**：异步加载、搜索和增量更新已注册设备的状态、型号、最后在线时间与配置版本。
- **配对**：生成 5 分钟有效的二维码载荷、查看待审核 Agent 请求并确认批准或拒绝。

配对页要求输入服务端证书 SHA-256 指纹。证书生成和 Agent 端的凭据接收协议仍是后续 P1 工作；批准动作当前已创建设备记录和凭据哈希，但不会替代安全的 Agent 凭据交付流程。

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
