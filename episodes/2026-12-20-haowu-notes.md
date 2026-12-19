# 【好物专题】不交网盘会员费、两台电脑自动同步文件夹：开源神器 Syncthing

本期介绍的实用工具是 Syncthing（开源免费的跨平台点对点文件同步软件，MPL-2.0 协议，支持 Windows、macOS、Linux 等多平台，GitHub 星标超 9.1 万，个人与商用均免费，无需账号且无存储容量上限）。

* **官方网站与全平台下载**：[Syncthing Downloads](https://syncthing.net/downloads/)
* **GitHub 开源仓库（核心版）**：[syncthing/syncthing](https://github.com/syncthing/syncthing)
* **版本更新日志（当前最新 v2.2.0）**：[Syncthing Releases](https://github.com/syncthing/syncthing/releases)
* **macOS 原生状态栏版本（推荐 Mac 用户）**：[syncthing/syncthing-macos](https://github.com/syncthing/syncthing-macos)

**适用场景**：

* 家里电脑、公司电脑、笔记本之间自动保持指定文件夹一致，告别 U 盘拷贝、聊天软件互传和商业网盘续费
* 对工作方案、财务表格或私人照片隐私要求较高，希望数据只保存在自己授权的设备硬盘上，传输全程加密且不经过第三方网盘服务器
* 与此前介绍过的局域网临时快传工具不同，Syncthing 专注于后台静默、持续的文件夹自动同步；v2.2.0 已新增回收站与简易历史版本的空间上限配置，并修复了安全问题

**注意事项**：

* **需要设备同时在线**：没有中央云端暂存，两台设备必须同时开机联网才能同步（常见解法是在家里保留一台常开台式机或小主机作为中转）。
* **同步不等于备份**：一端误删或文件损坏会同步到其他设备，务必在设置里手动开启文件版本控制（回收站/历史版本默认关闭），并配合独立的备份习惯。
* **冲突与分享边界**：离线同时编辑同一文件会保留冲突副本（文件名带 sync-conflict 标记）需手动合并；不支持生成公开分享链接发给外部客户。
* **手机端与上手门槛**：移动端为社区第三方维护（安卓常用 Syncthing-Fork，iOS 常用 Synctrain 等且受苹果后台机制限制）；初次配对需交换设备 ID 或扫码，设置网页界面偏朴素。
