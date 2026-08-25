# P3-A APK 制品导入与本地存储

P3-A 仅建立后续安装任务的可信 APK 输入，不会向设备发送 APK，也不会触发安装确认界面。

## 导入流程

1. 操作员从“APK 制品”页选择本地 `.apk` 文件。
2. 控制端在异步工作线程复制到 `data/artifacts/.tmp/`，边复制边计算 SHA-256。
3. 仅接受包含 `AndroidManifest.xml` 的 APK ZIP；使用 Android SDK Build Tools 的 `aapt` 解析包名、`versionName`、`versionCode` 与应用名，使用 `apksigner verify --print-certs` 校验签名并提取 SHA-256 证书摘要。
4. 内容原子移动至 `data/artifacts/sha256/<前两位>/<第三四位>/<完整哈希>`，外部文件名和路径绝不参与最终存储路径。
5. SQLite `artifacts` 保存不可变元数据。相同内容哈希复用同一制品记录和物理文件；每次导入动作仍写入审计事件。

导入、哈希、解包和 SDK 命令均不在 Qt 主线程执行。临时文件在成功、失败或重复导入后都会清理。

## 运行前提

控制端进程需能找到 Android SDK Build Tools：

```powershell
$env:ANDROID_SDK_ROOT = 'D:\Android\SDK'
$env:JAVA_HOME = 'D:\jdk-17.0.20.8-hotspot'
ahrc-console --database .\data\ahrc.sqlite3 --advertise-host 192.168.20.113
```

SDK 根目录下需要有同一 Build Tools 版本的 `aapt` 和 `apksigner`。`apksigner` 同时需要可用的 JDK；若缺失或 APK 未签名，导入会被拒绝而不会写入制品记录。

## 为后续传输保留的抽象

`ArtifactProvider` 提供按制品 ID 获取元数据和不超过 256 KiB 的内容分块迭代。后续 P3-C 的 WSS 分块投递直接使用此抽象；迁移到对象存储预签名 URL 时无需修改任务协议。
