# 【好物专题】告别反复复制粘贴：开源免费的跨平台文本展开神器 Espanso

本期介绍的实用工具是 Espanso（开源免费的跨平台文本展开工具，GPL-3.0 协议，支持 Windows、macOS 与 Linux，完全本地运行、无广告、无付费订阅层）。

* **官方网站**：[Espanso 官网](https://espanso.org/)
* **全平台下载与安装页**：[Espanso Installation](https://espanso.org/install/)
* **快速入门与配置指南**：[Espanso Getting Started](https://espanso.org/docs/get-started/)
* **GitHub 开源仓库（当前最新 v2.4.1）**：[espanso/espanso](https://github.com/espanso/espanso)
* **版本更新日志**：[Espanso Releases](https://github.com/espanso/espanso/releases)

**适用场景**：

* 系统级全局短语替换：在邮件、文档、网页表单、聊天软件等任意输入框中，敲下简短触发词（如 :mail）即可自动展开为邮箱、公司开票抬头、收货地址或常用回复模板，解决系统自带文字替换在部分应用中失效的问题
* 支持动态内容与弹窗表单：可自动插入当前日期与不同时区时间、剪贴板内容，或在插入前弹出填空框询问收件人姓名与具体数值
* 忘掉触发词时可随时按快捷键（Windows 为 Alt+Space，macOS 为 Option+Space）唤出快速搜索条查找并插入

**注意事项**：

* **无可视化管理界面**：目前需直接编辑本地纯文本配置文件（如 match/base.yml）添加与修改短语，保存后自动生效；完全不想碰配置文件的用户建议选择带图形界面的同类工具。
* **隐私红线**：配置文件为本地明文存储，**切勿将密码、恢复码或密钥写入短语文件中**。
* **同步与平台边界**：仅支持桌面端（无手机 App），且不自带云端同步（多设备间需自行同步配置文件夹）。Windows 版暂不支持 ARM 架构（x64 含免安装便携版，首次运行可能弹出 SmartScreen 提示，选择"更多信息 → 仍要运行"）；macOS 在升级至 v2.4.1 等新版后，若替换失效可能需重新授予辅助功能权限。
