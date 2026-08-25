# AHRC — Android 设备群控平台

当前实现覆盖 P1、P2-A/P2-B/P2-C、P3-A/P3-B/P3-C：配对、注册、WSS 会话、设备清单采集、版本化配置下发/回执、结构化日志上报、APK 受控导入、分块交付，以及交互式安装/卸载任务调度。

`android-agent/` 现已包含 P0/P1 Android Agent 的初始 Kotlin 实现（配对、证书钉扎、前台 WSS 服务及重连）；具体构建与验证步骤见 [Android Agent README](android-agent/README.md)。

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
ahrc-console --database .\data\ahrc.sqlite3 --advertise-host 192.168.1.20
```

控制台现含以下页面：

- **设备**：异步加载、搜索和增量更新已注册设备的状态、型号、最后在线时间与配置版本。
- **配对**：生成 5 分钟有效的二维码载荷、查看待审核 Agent 请求并确认批准或拒绝。
- **配置**：编辑受校验的 JSON 配置、向在线设备下发并查看成功或结构化失败回执。
- **设备日志**：按设备和级别查询 Agent 上报的结构化日志，并查看请求链路与安全详情。
- **APK 制品**：异步导入、哈希去重并解析已签名 APK 的包名、版本与签名证书；安装任务仅能引用状态为就绪的受控制品。
- **任务**：选择在线设备创建批量 `app.install` 或 `app.uninstall`。安装 APK 采用小于 256 KiB 的 WSS JSON 分块传输，设备完整校验哈希、大小、包名、版本和证书后才请求系统安装确认；所有安装和卸载均由 Android 系统界面确认。

设备页可请求立即采集并查看最新硬件、系统、网络、Agent 快照及应用变更；协议分别见 [P2-A](docs/P2-A_INVENTORY_PROTOCOL.md)、[P2-B](docs/P2-B_CONFIGURATION_PROTOCOL.md) 与 [P2-C](docs/P2-C_LOG_PROTOCOL.md)。

APK 制品存储与 Android SDK 前提见 [P3-A](docs/P3-A_ARTIFACT_STORAGE.md)；卸载任务协议见 [P3-B](docs/P3-B_TASK_UNINSTALL_PROTOCOL.md)；分块交付和交互式安装边界见 [P3-C](docs/P3-C_APK_INSTALL_PROTOCOL.md)。

首次启动会在 `data/certificates/` 生成本地 CA、WSS 服务端证书及私钥，并自动把叶证书 SHA-256 指纹填入配对二维码。请在首台设备配对前，用 `--advertise-host` 指定 PC 可被手机访问的局域网 IPv4 地址；该地址会写入证书 SAN。证书私钥不进入源码库，应仅由本机用户帐户访问。

批准操作只会在发起配对请求的 Agent WSS 连接仍然存活时成功：凭据通过该条已钉扎服务器证书的 TLS 会话以 `pairing.approved` 一次性交付，控制端只持久化哈希。若连接已断开，批准会回滚，操作员需等待 Agent 重新提交配对请求。

## 已实现的安全边界

- 协议 v1 的 UTF-8 JSON 信封校验，最大 256 KiB；未知版本和消息类型拒绝。
- 五分钟、一次性且连续五次失败即失效的配对密钥。
- PC 首次启动生成并复用本地 CA/服务端证书；二维码携带叶证书 SHA-256 指纹。
- 操作员审核后签发稳定 `device_id` 与一次性交付的设备凭据；控制端仅存凭据哈希，且只向仍存活的已钉扎 TLS 配对会话投递。
- TLS 1.2+ WSS 网关适配器；设备通过凭据认证后才能建立会话。
- SQLite WAL 的异步访问封装；会话、设备状态与审计事件均写入本地库。

独立启动网关（桌面控制台已默认内嵌网关）：

```powershell
ahrc-gateway --advertise-host 192.168.1.20
```

## 日志

桌面控制台底部会显示最近 300 行本机日志，可使用“清空日志”按钮清除当前显示；日志始终写入本地文件。Agent 日志独立持久化在 SQLite，可在“设备日志”页查询。默认使用 `DEBUG` 级别，文件路径为 `data/logs/ahrc.log`，单个文件达到 10 MB 时自动轮换，并保留 14 天。

将 [ahrc.toml.example](ahrc.toml.example) 复制为 `data/ahrc.toml` 后，可分别设置界面和文件的最小输出级别：

```toml
[logging]
ui_level = "INFO"
file_level = "DEBUG"
file_path = "data/logs/ahrc.log"
```

两种启动命令均可通过 `--config <path>` 指向其他 TOML 配置文件。
