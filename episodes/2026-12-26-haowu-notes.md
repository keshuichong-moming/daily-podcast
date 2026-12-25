# 【好物专题】跨品牌手机电脑打通：开源免费的无线遥控与联动神器 KDE Connect

本期介绍的实用工具是 **KDE Connect**（开源免费、无需账号、不经过云端服务器的跨平台设备联动工具，支持 Linux、Windows、macOS、Android 与 iOS，在同一个局域网 Wi-Fi 下直接加密通信）。

* **官方网站与全平台下载**：[KDE Connect Download](https://kdeconnect.kde.org/download.html)
* **项目介绍与社区说明**：[KDE Community Wiki - KDEConnect](https://community.kde.org/KDEConnect)
* **GitHub 镜像仓库**：[KDE/kdeconnect-kde](https://github.com/KDE/kdeconnect-kde)

**适用场景**：

* **安卓 + Mac / Windows 混搭党福音**：镜像手机通知与验证码到电脑、互传文件与网页链接、电脑一键让静音手机响铃（找手机）
* **手机变电脑遥控器**：充当无线触控板、无线键盘、PPT 演示翻页笔及音乐/视频媒体遥控器（特别适合笔记本接电视追剧或会议室投屏）
* **轻量且隐私友好**：常驻后台资源占用极低，纯本地 Wi-Fi 直连，可在设置里按需单独开关每个插件（通知、剪贴板、遥控等）

**注意事项**：

* **网络前提**：双方必须处于同一局域网（同一 Wi-Fi）；切换移动数据、连接访客隔离网络或被防火墙拦截时无法发现设备（默认使用 UDP/TCP 端口 1714–1764）。
* **不支持投屏操作手机 App**：定位是用手机遥控电脑及双向传信息，不像微软 Phone Link 那样支持在电脑窗口里打开手机应用或直接拨打语音电话。
* **平台权限差异**：受新版 Android 隐私限制，剪贴板从"电脑 → 手机"为自动同步，而"手机 → 电脑"常需在 App 内手动点击推送；iOS 版（iOS 16+）虽可从 App Store 获取，但受系统后台限制功能远少于 Android 端，苹果全家桶用户优先使用原生生态功能即可。
