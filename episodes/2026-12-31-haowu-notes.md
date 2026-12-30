# 【好物专题】Audacity 4：二十五年最大界面翻新，免费开源的音频剪辑老大哥

本期聊聊刚刚完成 25 年来最大重构的经典开源音频编辑工具 **Audacity**（项目名：audacity/audacity，4.0.0 发布于 2026 年 9 月 3 日，当前最新修复版 4.0.2 发布于 2026 年 11 月 2 日）。
核实来源与官方地址
* GitHub 开源仓库：[audacity/audacity](https://github.com/audacity/audacity)
* 官方版本发布页：[Audacity Releases](https://github.com/audacity/audacity/releases)
* 官方 4.0.0 更新日志：[Audacity 4.0.0 Release Notes](https://www.audacityteam.org/changelog/4.0.0/)
核心亮点
* **界面彻底重构**：放弃沿用二十多年的旧框架，基于 Qt 重写，支持原生高分屏渲染、浅色/深色/高对比度主题、可自由停靠的工具栏，并新增带缩略图的最近项目首页。
* **可切换工作区**：内置 Modern（现代）、Classic（经典）、Music（音乐）三种工作区预设，新手和老用户都能按需精简界面。
* **全新片段剪辑体验**：支持直接选中多个音频片段同步移动、裁剪与拉伸，支持片段编组（Group）、专用分割工具（按 S 键切割），片段可在单声道与立体声轨道之间自由拖动。
* **更顺手的播放与音效**：播放期间可直接拖动进度指针跳转而不中断；支持实时音效预览，兼容 VST3、Nyquist、Linux LV2 与 macOS Audio Units 插件。
* **跨平台免费开源**：覆盖 Windows（x64/ARM64，含 ASIO 支持）、macOS（Apple Silicon/Intel/Universal）与 Linux AppImage，纯本地处理无水印。
真实短板与避坑提醒
* **工程格式单向升级**：Audacity 4 采用新的 .aup4 工程格式。打开旧版 .aup3 工程时不会改动原文件，但转换并保存为 .aup4 后无法再存回 .aup3，多人协作前请先统一版本并留好备份。
* **部分老功能仍在回迁**：4.0 系列暂缺 Time Tracks（时间轨）、Note/MIDI 轨道、独立混音台（Mixer）、Macro Manager 批处理宏脚本、VAMP/LADSPA 插件支持以及 Play-at-speed 调速播放（官方计划在后续 4.1 等版本陆续补回）。
* **不是全功能专业编曲软件**：适合播客、配音、会议录音修剪与基础混音降噪，不适合需要复杂 MIDI 编曲的大型音乐制作流程。
适用人群
* 需要免费、离线、无广告工具来录播客、剪口播、去底噪、拼音频与做铃声的普通用户和创作者
* 习惯旧版批处理宏脚本、混音台或需与旧版 .aup3 工程协作的用户，建议暂留 Audacity 3.x
