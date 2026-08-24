# AHRC Android Agent（P0/P1 基线）

该工程面向 Android 9（API 28）及以上设备，首个实现切片覆盖：

- Android Keystore 生成不可导出的设备身份密钥；
- 解析控制端配对二维码 JSON，校验服务端叶证书 SHA-256 指纹；
- 在已钉扎 TLS WSS 会话中提交配对请求，并仅在该会话中接收一次性设备凭据；
- 使用 Android Keystore 支持的加密存储保存配对后的凭据；
- 以前台服务维持连接、30 秒心跳、带抖动的 1/2/4/8/16/30/60 秒重连退避；
- 显示无障碍、通知、未知来源安装和电池优化状态。

## 构建

使用 Android Studio 打开 `android-agent/`，并配置：

- JDK 17；
- Android SDK Platform 37（或完整的 36.1 平台）与对应 Build Tools；
- 已连接的 API 28+ 测试设备。

工程以 `compileSdk = 37` 构建、以 `targetSdk = 35` 运行，且仍保持 `minSdk = 28`（Android 9）。工程使用 AGP 9.1.1 与 Gradle 9.3.1，兼容仅安装 API 36/37 的开发环境；`targetSdk` 维持在 35，避免在 P0 阶段引入未在目标机型验证的 Android 16 行为变化。构建后在设备上安装 `app` 变体。首次使用时，控制端应以手机可达的地址启动：

```powershell
ahrc-console --advertise-host 192.168.1.20
```

将控制端配对页生成的二维码 JSON 粘贴到 Agent 后请求配对。当前 P0 界面提供粘贴入口以先验证信任、注册、凭据交付和重连链路；CameraX/ML Kit 扫码和 AccessibilityService 自动化属于后续切片。

## 安全边界

Agent 不接受明文控制端地址；配对载荷必须为 `wss://`，并且 TLS 对端叶证书 DER SHA-256 必须与二维码中的指纹一致。批准后，控制端只会对仍存活的同一条 TLS 配对连接投递凭据；断开连接则批准回滚。
