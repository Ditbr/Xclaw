# Xclaw Android

Xclaw Android 在应用进程内运行 Go `tsnet` 用户态节点，通过 Tailnet 访问看板。手机可继续使用自己的网络配置，应用无需启用 Android 系统 VPN。WebView 通过随机端口上的回环代理加载看板，一次性票据用于建立会话，Dashboard Token 由代理添加到 API 请求。看板地址、密钥、主机名和备用 DNS 保存在由 Android Keystore 保护的加密偏好设置中。

## 下载 APK

1. 从 [Android 最新版 Release](https://github.com/Ditbr/Xclaw/releases/tag/android-latest) 下载正式签名的 `xclaw-android-arm64.apk`。
2. 在 Android 8.0 或更新版本的 ARM64 设备上打开 APK。若系统询问安装来源，按系统提示允许用于打开该文件的应用安装。
3. 测试构建可从 GitHub **Actions → Android APK → Artifacts** 下载 `xclaw-android-apk`。构建产物保留 30 天。用于 x86_64 模拟器的双架构构建可在 **Run workflow** 中选择。

以前安装的 APK 若使用了不同签名（包括 CI 的调试包），首次安装正式签名版前需要卸载旧版。卸载会清除本地配置，请先记录重新配置所需的信息。安装正式版后，使用同一密钥签名且版本号更高的 APK 可以覆盖安装并保留应用数据。参见 [Android 应用签名说明](https://developer.android.com/studio/publish/app-signing)。

## 固定签名配置

如果已有可以覆盖已发布正式版的应用签名密钥，请继续使用该密钥。首次发布时，在仓库外生成一次密钥并保管备份。`keytool` 会交互提示输入密码。

```sh
mkdir -p -m 700 "$HOME/.xclaw-signing"
umask 077
keytool -genkeypair -storetype JKS -keystore "$HOME/.xclaw-signing/xclaw-release.jks" \
  -alias xclaw-release -keyalg RSA -keysize 3072 -validity 10000
```

在仓库的 **Settings → Secrets and variables → Actions** 中配置以下四个 Repository Secrets。可用 GitHub CLI 将密钥文件的 Base64 编码通过标准输入直接写入 Secret。

```sh
base64 < "$HOME/.xclaw-signing/xclaw-release.jks" | tr -d '\r\n' | gh secret set ANDROID_KEYSTORE_BASE64
```

| Secret | 值 |
| --- | --- |
| `ANDROID_KEYSTORE_BASE64` | 仓库外签名库的 Base64 编码 |
| `ANDROID_KEYSTORE_PASSWORD` | 签名库密码 |
| `ANDROID_KEY_ALIAS` | 签名密钥别名 |
| `ANDROID_KEY_PASSWORD` | 签名密钥密码 |

四项齐全时，`main` 上的 Android 工作流会构建、校验并发布正式签名 APK 与 `update-manifest.json`。`versionCode` 为 `100 + GITHUB_RUN_NUMBER`，`versionName` 为 `0.1.<GITHUB_RUN_NUMBER>`。PR 和缺少签名 Secrets 的构建会上传调试 Artifact。`android-latest` 使用可替换的 Release 附件，仓库需允许编辑已发布的附件。参见 [GitHub Releases 管理说明](https://docs.github.com/en/repositories/releasing-projects-on-github/managing-releases-in-a-repository)。

本地正式构建通过环境变量 `XCLAW_SIGNING_KEYSTORE_PATH`、`XCLAW_SIGNING_STORE_PASSWORD`、`XCLAW_SIGNING_KEY_ALIAS` 和 `XCLAW_SIGNING_KEY_PASSWORD` 注入签名配置。`XCLAW_VERSION_CODE`、`XCLAW_VERSION_NAME` 和 `XCLAW_UPDATE_MANIFEST_URL` 可覆盖本地的构建版本与默认更新清单。签名文件、密码和 Base64 内容都应保存在仓库外。

## App 内自更新

1. 冷启动解锁后，App 会在后台检查一次。点顶部的「发现新版本」可打开更新区域，也可以随时在「设置 → 应用更新」点「检查更新」。
2. 点击「下载并安装」查看进度。App 会通过 HTTPS 下载，并校验安装包的 SHA-256、包名、版本号和签名，再打开系统安装器。
3. 首次用 Xclaw 安装更新时，在系统设置中为 Xclaw 开启「允许安装来自此来源的应用」，返回后在系统安装器中确认覆盖安装。

「更新源 / 镜像前缀（可选）」留空时使用 GitHub Releases。可以填写以 `.json` 结尾的完整 HTTPS 清单地址，也可填写支持拼接完整目标 URL 的 HTTPS 镜像前缀，例如 `https://mirror.invalid/`。镜像前缀会同时用于默认清单和 APK 下载。检查更新使用当前输入，点「保存」后冷启动也会使用该地址。

## 首次连接

1. 打开「前往配置」，填写实际看板地址。看板启用了 API 认证时，填写 Dashboard Token。
2. 可选填入 Tailscale Auth Key 完成自动注册。若留空，保存后点击「打开 Tailscale 授权登录」，在浏览器完成登录后返回应用。若 Tailnet 要求批准新节点，请在管理后台批准该节点。
3. 在「设置 → 连接诊断」查看本机 Tailscale IP 和到目标节点的直连或 DERP 中继状态。先访问一次看板，再检查连接方式。
4. DNS 通过 Android 的默认网络更新。可在「备用 DNS」输入逗号分隔的 IPv4 或 IPv6 地址，应用会在系统 DNS 无响应或解析服务出错时按填写顺序尝试。如果组织使用专用 DNS，请填写组织允许的服务器。
5. 可启用生物识别锁保护冷启动。看板的「导出诊断 JSON」会打开原生保存和分享选项。

Tailscale 新 Tailnet 默认使用 180 天的节点密钥有效期。若需要让受信任的应用节点长期运行，可在管理后台的 **Machines** 页面找到该节点，在菜单中选择 **Disable key expiry**。保留过期策略时，节点到期后按应用提示重新登录。Auth Key 的到期时间由创建该密钥时的配置决定。

## 远程登录 NapCat WebUI

1. 在「设置」填写 Tailnet 内可访问的 **NapCat WebUI 地址**，例如 `https://your-host.invalid:6099`。填写服务根地址，端口按实际部署填写。可选填写 **NapCat WebUI Token** 以便一键填入登录页。两项均保存在 Android 加密偏好设置中。
2. 保存设置并连接 Tailscale。可在「设置 → 连接诊断」点「测试 NapCat」，查看 `/webui/` 的 HTTP 状态码和响应耗时。
3. 点看板顶栏的「QQ 登录」。需要登录 WebUI 时，可点「填 Token」。页面未找到输入框时，应用会将 Token 复制到剪贴板，供手动粘贴。
4. 在 NapCat 页面打开扫码登录后，点「存二维码」。Android 10 及以上保存到相册的 `Pictures/Xclaw`，可用 QQ 扫一扫从相册选取。Android 8–9 会打开系统分享面板，可选支持保存图片的应用。

NapCat 和看板通过同一个 Tailscale 节点访问，各自使用独立的回环端口和会话。内置移动端适配层（`res/raw/napcat_mobile.js`）会自动处理日志工具栏换行、固定宽组件限宽、二维码白色静区与 React Token 填入。清空 NapCat 地址并保存即可关闭入口。

## 本地构建

使用 Go 1.27.5 或更高版本、JDK 17、Gradle 8.10.2、Android SDK Platform 35、Build Tools 35.0.0 和 Android NDK。设置 `ANDROID_HOME` 与 `ANDROID_NDK_HOME` 后，从仓库根目录运行以下命令。

```sh
cd mobile/android/tsbridge
go mod tidy
go test -v -race ./...
mobile_version="$(go list -m -f '{{.Version}}' golang.org/x/mobile)"
go install "golang.org/x/mobile/cmd/gomobile@$mobile_version" "golang.org/x/mobile/cmd/gobind@$mobile_version"
export PATH="$(go env GOPATH)/bin:$PATH"
mkdir -p ../app/libs
gomobile bind -target=android/arm64 -androidapi 26 \
  -ldflags="-s -w -extldflags=-Wl,-z,max-page-size=16384" -o ../app/libs/xclawts.aar .

cd ..
gradle testDebugUnitTest assembleDebug --no-daemon
```

APK 位于 `app/build/outputs/apk/debug/app-debug.apk`。如需同时支持 x86_64，将 `-target` 改为 `android/arm64,android/amd64`。`gomobile`、`gobind` 和绑定运行库使用 Go 模块记录的同一兼容版本。

未生成 AAR 时也可运行 Gradle 单测或构建界面预览 APK。该构建会在连接时提示缺少桥接库。应用自身声明网络访问和网络状态权限。合并后的清单还包含 AndroidX Biometric 声明的生物识别权限，以及 AndroidX Core 的应用内接收器签名权限。
