# Xclaw Android

Xclaw Android 在应用进程内运行 Go `tsnet` 用户态节点，通过 Tailnet 访问看板。手机可继续使用自己的网络配置，应用无需启用 Android 系统 VPN。WebView 通过随机端口上的回环代理加载看板，一次性票据用于建立会话，Dashboard Token 由代理添加到 API 请求。看板地址、密钥、主机名和备用 DNS 保存在由 Android Keystore 保护的加密偏好设置中。

## 下载 APK

1. 打开本仓库的 GitHub **Actions → Android APK**，选择一次成功的构建。
2. 在该运行的 **Artifacts** 中下载 `xclaw-android-apk`，解压得到 `xclaw-android-arm64.apk`。构建产物保留 30 天。
3. 在 Android 8.0 或更新版本的 ARM64 设备上打开 APK。若系统询问安装来源，按系统提示允许用于打开该文件的应用安装。
4. x86_64 模拟器可通过 **Run workflow** 选择双架构构建，产物文件名相同。

## 首次连接

1. 打开「前往配置」，填写实际看板地址。看板启用了 API 认证时，填写 Dashboard Token。
2. 可选填入 Tailscale Auth Key 完成自动注册。若留空，保存后点击「打开 Tailscale 授权登录」，在浏览器完成登录后返回应用。若 Tailnet 要求批准新节点，请在管理后台批准该节点。
3. 在「设置 → 连接诊断」查看本机 Tailscale IP 和到目标节点的直连或 DERP 中继状态。先访问一次看板，再检查连接方式。
4. DNS 通过 Android 的默认网络更新。可在「备用 DNS」输入逗号分隔的 IPv4 或 IPv6 地址，应用会在系统 DNS 无响应或解析服务出错时按填写顺序尝试。如果组织使用专用 DNS，请填写组织允许的服务器。
5. 可启用生物识别锁保护冷启动。看板的「导出诊断 JSON」会打开原生保存和分享选项。

Tailscale 新 Tailnet 默认使用 180 天的节点密钥有效期。若需要让受信任的应用节点长期运行，可在管理后台的 **Machines** 页面找到该节点，在菜单中选择 **Disable key expiry**。保留过期策略时，节点到期后按应用提示重新登录。Auth Key 的到期时间由创建该密钥时的配置决定。

## 本地构建

使用 Go 1.24（至少 1.24.4）、JDK 17、Gradle 8.10.2、Android SDK Platform 35、Build Tools 35.0.0 和 Android NDK。设置 `ANDROID_HOME` 与 `ANDROID_NDK_HOME` 后，从仓库根目录运行以下命令。

```sh
cd mobile/android/tsbridge
go mod tidy
go test -v -race ./...
mobile_version="$(go list -m -f '{{.Version}}' golang.org/x/mobile)"
go install "golang.org/x/mobile/cmd/gomobile@$mobile_version" "golang.org/x/mobile/cmd/gobind@$mobile_version"
export PATH="$(go env GOPATH)/bin:$PATH"
mkdir -p ../app/libs
gomobile init
gomobile bind -target=android/arm64 -androidapi 26 \
  -ldflags="-s -w -extldflags=-Wl,-z,max-page-size=16384" -o ../app/libs/xclawts.aar .

cd ..
gradle testDebugUnitTest assembleDebug --no-daemon
```

APK 位于 `app/build/outputs/apk/debug/app-debug.apk`。如需同时支持 x86_64，将 `-target` 改为 `android/arm64,android/amd64`。`gomobile`、`gobind` 和绑定运行库使用 Go 模块记录的同一兼容版本。

未生成 AAR 时也可运行 Gradle 单测或构建界面预览 APK。该构建会在连接时提示缺少桥接库。应用自身声明网络访问和网络状态权限。合并后的清单还包含 AndroidX Biometric 声明的生物识别权限，以及 AndroidX Core 的应用内接收器签名权限。
