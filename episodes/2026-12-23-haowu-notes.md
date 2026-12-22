# 【好物专题】大视频发不出去？开源老牌本地视频瘦身神器 HandBrake

本期介绍的实用工具是 **HandBrake**（开源免费、社区志愿维护超过二十年的跨平台视频转码与压缩工具，支持 Windows、macOS 与 Linux，完全本地离线处理、无水印、无账号、无广告）。

* **唯一官方网站与下载页**：[HandBrake 官网](https://handbrake.fr/)
* **GitHub 开源仓库**：[HandBrake/HandBrake](https://github.com/HandBrake/HandBrake)
* **官方版本发布页（2026 年 12 月持续更新）**：[HandBrake Releases](https://github.com/HandBrake/HandBrake/releases)

**适用场景**：

* 给手机拍摄的 4K 视频、会议长录屏或教学演示"挤水分"瘦身，大幅缩小体积以便通过聊天软件、邮件或网盘分享，且保留良好清晰度
* 与此前介绍过的无损快剪工具 LosslessCut 形成互补：先无损掐头去尾剪短，再用 HandBrake 压缩体积；内置现成预设（如 Social、Fast 1080p）及**短片预览**功能，避免盲等压废
* 支持队列批量处理及硬件加速编码（Intel QSV、NVIDIA NVENC、AMD VCN、Apple VideoToolbox），显著缩短压制时间并降低风扇噪音

**注意事项**：

* **认准官方下载渠道**：网络上存在不少第三方修改版或捆绑软件的镜像站，请务必仅从 handbrake.fr 或官方 GitHub Releases 下载安装包。
* **输出格式与功能边界**：仅支持导出 MP4、MKV、WebM 三种视频容器，不支持导出 AVI 或单独提取纯音频文件（如 MP3）；不支持直接读取带防拷贝保护的商业 DVD/蓝光光盘。
* **上手门槛与硬件需求**：界面选项较多，新手直接选用内置预设并开启硬件加速即可，无需手动调整 RF 等参数。处理 HD 视频建议 16 GB 内存、4K 视频建议 32 GB 内存；新版 Windows 客户端需配合 .NET 10 Desktop Runtime 使用。
