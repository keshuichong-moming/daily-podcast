# 【好物专题】年底清硬盘别交查重过路费：开源免费的离线重复文件清理神器 Czkawka / Krokiet

本期介绍的实用工具是 Czkawka 及其官方推荐的新一代跨平台图形界面 **Krokiet**（基于 Rust 编写、完全离线运行的开源文件查重与清理工具，支持 Windows、macOS、Linux，亦有社区安卓端 Cedinia，无广告、无付费版、不联网收集任何统计数据）。

* **GitHub 开源仓库**：[qarmin/czkawka](https://github.com/qarmin/czkawka)
* **官方安装包下载页（含最新 v12.0.2）**：[Czkawka Releases](https://github.com/qarmin/czkawka/releases)
* **Krokiet 界面说明与 macOS/Windows 配置指引**：[Krokiet README](https://github.com/qarmin/czkawka/blob/master/krokiet/README.md)

**适用场景**：

* 年底电脑/移动硬盘大扫除，快速揪出散落各处的完全重复文件（支持按文件名、大小或内容校验值比对），扫描速度极快且自带缓存，二次扫描更快
* 清理不同分辨率、加了水印或经过压缩的**相似图片**，新版 Krokiet 提供图片对比查看功能，并把"移至回收站"与"永久删除"拆成两个独立按钮
* 一站式附带查找最大文件、空文件夹、空文件、临时文件、损坏文件、扩展名错误文件及清除照片隐私信息（Exif）等十余项实用清理工具

**注意事项**：

* **新手下载建议**：旧版 Czkawka GTK 界面已于 v12.0 停止发布新安装包，请优先选择带 krokiet 字样的版本（如 Windows 的 windows_krokiet_on_windows_skia_opengl.exe，Apple Silicon Mac 的 mac_krokiet_arm64.dmg）。
* **macOS 首次打开提示**：由于预编译版本未购买苹果开发者签名，Mac 首次运行需在"系统设置 → 隐私与安全性"中手动点击"仍要打开"；官方预编译包仅提供 Apple Silicon 版本，Intel Mac 需通过 Homebrew 安装。
* **扫描边界与安全习惯**：相似视频查找需系统额外安装 ffmpeg；相似图片偶发将黑白图与彩色图判为相似，且对未下载到本地的云盘占位文件效果不佳。清理前务必人工核对并优先选择**移至回收站**（网络驱动器可能不经回收站）。
