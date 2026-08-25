# AHRC Android Agent（P0/P1、P2 与 P3-B 基线）

该工程面向 Android 9（API 28）及以上设备，首个实现切片覆盖：

- Android Keystore 生成不可导出的设备身份密钥；
- 解析控制端配对二维码 JSON，校验服务端叶证书 SHA-256 指纹；
- 在已钉扎 TLS WSS 会话中提交配对请求，并仅在该会话中接收一次性设备凭据；
- 使用 Android Keystore 支持的加密存储保存配对后的凭据；
- 以前台服务维持连接、30 秒心跳、带抖动的 1/2/4/8/16/30/60 秒重连退避；
- 显示无障碍、通知、未知来源安装和电池优化状态。
- 采集硬件、系统、网络、Agent 与安装应用清单，并在启动、PC 请求、配置变更和 24 小时周期时上报；
- 校验、加密原子保存版本化配置，并返回成功或结构化失败回执。
- 在加密持久队列中保存结构化运行日志，每 5 秒或累计 64 KiB 经 WSS 上报；控制端确认后删除，断线重传按事件 ID 去重。
- 接收加密持久化、幂等的 `app.uninstall` 任务；仅通过 Android `PackageInstaller` 发起系统确认卸载，并以 `PackageManager` 核验包已不存在后上报结果。

## 构建

使用 Android Studio 打开 `android-agent/`，并配置：

- JDK 17；
- Android SDK Platform 37（或完整的 36.1 平台）与对应 Build Tools；
- 已连接的 API 28+ 测试设备。

工程以 `compileSdk = 37` 构建、以 `targetSdk = 35` 运行，且仍保持 `minSdk = 28`（Android 9）。工程使用 AGP 9.1.1 与 Gradle 9.3.1，兼容仅安装 API 36/37 的开发环境；`targetSdk` 维持在 35，避免在 P0 阶段引入未在目标机型验证的 Android 16 行为变化。构建后在设备上安装 `app` 变体。首次使用时，控制端应以手机可达的地址启动：

### 本地一键构建

使用以下命令构建 Debug APK：

```powershell
./build.bat
# 或直接执行 PowerShell 脚本：
./scripts/build.ps1
```

脚本优先读取与本文件同目录的 `build.local.psd1`，未设置的值才读取系统环境变量。首次配置可复制示例文件：

```powershell
Copy-Item ./build.local.psd1.example ./build.local.psd1
```

在 `build.local.psd1` 中填写 `JAVA_HOME` 与 `ANDROID_SDK_ROOT`；该本地文件已被 Git 忽略，不会提交。脚本会校验 JDK、API 37 平台与 Gradle Wrapper，并输出 APK 的绝对路径。需要清理后构建时使用 `./scripts/build.ps1 -Clean`；离线构建使用 `-Offline`。如必须经本地代理下载 Gradle 依赖，可在本地配置填写 `GRADLE_PROXY_HOST` 与 `GRADLE_PROXY_PORT`。`-Variant Release` 可生成未签名的 Release APK；正式分发前仍须配置专用签名密钥。

### GitHub 自动构建

仓库内的 `.github/workflows/android-agent-debug.yml` 在修改 `android-agent/` 时自动执行，也可在 Actions 页面手动触发。工作流在 Ubuntu 上安装 JDK 17、Android Platform 37、Build Tools 36.0.0，并复用同一个 `scripts/build.ps1` 构建；完成后会上传 `ahrc-agent-debug-apk` 制品。

```powershell
ahrc-console --advertise-host 192.168.1.20
```

将控制端配对页生成的二维码 JSON 粘贴到 Agent 后请求配对。当前 P0 界面提供粘贴入口以先验证信任、注册、凭据交付和重连链路；CameraX/ML Kit 扫码和 AccessibilityService 自动化属于后续切片。

## P3-B 卸载验证

在控制台“任务”页选择在线设备，输入非 Agent 自身的测试应用包名并确认创建。手机会显示 Android 系统卸载确认界面；确认、取消和失败都会显示为独立任务结果。不得卸载 `com.ahrc.agent`，以免中断后续回传；也不要依赖 ADB 或 root 作为替代通道。

## 安全边界

Agent 不接受明文控制端地址；配对载荷必须为 `wss://`，并且 TLS 对端叶证书 DER SHA-256 必须与二维码中的指纹一致。批准后，控制端只会对仍存活的同一条 TLS 配对连接投递凭据；断开连接则批准回滚。
