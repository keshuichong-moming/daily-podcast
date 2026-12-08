---
name: podcast-ops
description: 管理《每日开源播客》（本目录）：用户说"我想听…""最近关注…""少讲…""改风格/字数"时改口味与规则文件；用户问"今天的稿子好了吗""播客没更新"时做检查与排障；需要重建或调试桌面版 Gemini 定时写稿任务时按本技能操作。
---

# 《每日开源播客》运维技能

## 一、整条流水线怎么跑（先理解再动手）

1. **云端写稿（彻底脱离本机桌面 App 卡死风险）**：每天由**云端 Gemini 定时任务**在云端运行，直接读取 Google 云盘 `打瞌睡早报` 文件夹（ID: `1GkYziSadnPdj_5b5Xf8pwBvylKvYQVZR`）里的《写稿规则》《口味档案》《已播历史》，写好后在 `打瞌睡早报/每日成稿` 文件夹中保存 1 篇名为 `YYYY-MM-DD 打瞌睡早报` 的 Google 文档（正文含 `===SCRIPT===`、`===NOTES===`、`===HISTORY===`）。日期一律用北京时间。
2. **本机自动抓取云盘稿件**：本机守护脚本 `scripts/local_autopublish.sh` 每 5 分钟巡检时，先调用 `scripts/sync_gdrive_drafts.py`（复用独立 Chrome 登录态、新开专属标签页并在拉完后立刻关闭该页，已出片当天自动休眠不弹窗），自动从 Google 云盘抓取新稿并拆分落盘为 `episodes/YYYY-MM-DD-script.txt`、`episodes/YYYY-MM-DD-notes.md`、更新 `history.md`，最后写 `episodes/YYYY-MM-DD.ready`。（同时向下兼容本地直接放 `.ready`。）
3. **本机 AI Studio 网页端纯免费配音（不走免费 API）**：守护脚本检测到顶层 `episodes/*.ready` 后，默认锁定 `TTS_SOURCE=web`（且强制 `ALLOW_WTL_FALLBACK=false`），使用本机独立 Chrome（`~/.config/daily-podcast/chrome-profile`，端口 `9333`）走 AI Studio 网页端 `Gemini 3.8 Flash TTS` 合成原声音频。
   - **多标签隔离**：若端口 `9333` 已有 Chrome 运行（含用户其他任务），只新开一个专属标签页执行合成，跑完仅关闭该标签页，绝不触碰用户原有标签页或整个窗口；若端口被无关进程占用则自动顺延空闲端口冷启动。
4. **防仓库膨胀的音频分发 + 双云盘永久归档**：
   - 在线分发默认走 `storage.backend = "github-release"`：新期 `.mp3` 自动上传到仓库的 GitHub Release 资产（tag: `episodes-audio`，原生 HTTPS + Range 206，不占 `.git` 历史体积；历史已提交的老期无缝保留不断链）；若未来极空间绑好固定公网 HTTPS 域名，也可一键切换 `storage.backend = "zspace"`。
   - 同步调用 `scripts/archive_audio.py` 将成品 `.mp3` 双保险永久归档到 **Google 云盘 `打瞌睡早报/音频归档`（30 TB）** 与 **本地极空间 NAS（官方 `zspace-cli`）**。
   - 最后仅提交轻量的文本与元数据（`script/notes/history/feed/index/.state/*.json`）推送到 GitHub Pages。日志：`~/Library/Logs/daily-podcast-autopush.log`。
5. `episodes/_test/` 是试写区，守护脚本不会处理，也不进 git。

**关键结论：Gemini 每天都会重新读文件，所以日常调整只改文件，不用碰 Gemini，也不用重建定时任务。**

## 二、日常：用户发来新需求时改哪个文件

| 用户说的话 | 改哪里 | 怎么改 |
|---|---|---|
| "我最近想听 X""多关注 X" | `preferences.md` 的【重点关注】 | 追加一项，保持一行一个方向 |
| "别再讲 Y""Y 太多了" | `preferences.md` 的【尽量过滤】 | 追加一项 |
| "明天/这几天专门讲讲 Z"（临时点播） | `preferences.md` 末尾新增或更新【近期点播】小节 | 写成 `- YYYY-MM-DD 起：Z（用户点播，优先选题）`；该主题在 `history.md` 出现过一次后，下次改文件时把这条删掉 |
| 语气、节目结构、字数、禁用词、时长 | `写稿规则.md` 对应章节 | 只改那一节，保留其他章节原样 |

改完后：
- 用一两句话告诉用户改了哪一行、明天几点生效（本机 17:00 的那一期开始）。
- 不要把用户的话原封不动堆进去；整理成和文件现有风格一致的短条目。
- 如果新要求和现有条目冲突（比如【尽量过滤】里有它），先改掉冲突的那条。

## 三、红线（任何时候都不要做）

- 不要碰 `.mp3`、`feed.xml`、`index.html`、`.state/`、`.github/`、`scripts/`，这些归守护脚本和 CI 管。
- 不要手动编辑 `history.md` 已有的记录（Gemini 正式稿会自己追加）；唯一例外是用户明确让你修某一条。
- 不要手动 git commit / push 播客产物，守护脚本会做；改 `preferences.md`、`写稿规则.md` 只需保存文件即可生效。
- 不要调用任何付费接口或付费 TTS；守护脚本已强制 `ALLOW_WTL_FALLBACK=false`。
- 不要在 `写稿规则.md` 里加让 Gemini 运行终端命令或用 @Git 的内容，无人值守时会卡住等确认。

## 四、检查与排障

### 检查某一期（只读、免费）
```bash
python3 .agents/skills/podcast-ops/check_episode.py 2026-12-01          # 正式稿
python3 .agents/skills/podcast-ops/check_episode.py 2026-12-01 --test   # 试写稿
```
会检查：三个文件是否齐、结构标记（`[COLD_OPEN]` / `[SECTION: ...]`）、老周×小夏双人互动轮次、口播稿纯正文非空白字数 1500–2700、禁用词、Markdown 符号/网址/编号列表（豁免40个 `<...>` 标签，拦非法标签与未闭合 `|`）、笔记标题行、history.md 记录、mp3 是否已生成。

### 播客没更新时按顺序排查
1. 北京时间当天 06:30 后 `episodes/<北京日期>-script.txt` 不存在 → Gemini 没跑：Mac 是否开机/唤醒、Gemini 是否在运行（见第五节核对定时任务）。
2. 稿子在但没有 `.ready` → Gemini 写到一半中断；看 Gemini 里该任务这次运行的对话记录。
3. 有 `.ready` 但没有 `.mp3` → 守护脚本问题，看 `~/Library/Logs/daily-podcast-autopush.log` 最后几十行。
4. 有 `.mp3` 但播客客户端没更新 → 看日志里 git push 是否成功、`feed.xml` 是否有当天条目。
5. 稿子质量问题（禁用词、超字数、选题重复）→ 用 check_episode.py 定位，再改 `写稿规则.md` 对应章节，把规则写得更明确。

### 只听试写稿效果（免费、不发布）
```bash
bash scripts/local_autopublish.sh --test-dry-run YYYY-MM-DD
```
只把 `episodes/_test/YYYY-MM-DD-script.txt` 合成为 `episodes/_test/YYYY-MM-DD.mp3`，不改正式文件、不推送。

## 五、需要动 Gemini 本身时（少见：重建、调时间、调试）

这一步需要能操作 Mac 桌面应用（不是浏览器）。如果你没有桌面控制能力，就把下面步骤原样发给用户，请用户自己点。

### 当前正确状态（2026-11-30 设好并验证）
- Gemini → 左栏 Scheduled → **Active** 里有「每日生成开源播客正式稿」，显示 `Daily · Runs on 工作台的MacBook Pro`（必须是本机，不能是云端）。
- 点进去：Repeat = Daily，Time = 5:00 PM，Ends = Never。
- **Paused** 里的「每日开源播客写稿」是以前不满意的旧版本，保持暂停，不要恢复；用户要删再删。
- Gemini → Settings → General：`Open at login` 开。
- Gemini → Settings → Tasks：`Use task mode to hand off work` 开，`Keep this Mac awake to run tasks` 开。

### 重建/试写的操作路径
1. 左栏 New chat → 输入框下方切到 **Task**（不是 Chat）。
2. 点输入框里的 **Folders** 下拉 → 选「播客 ~/播客」（列表没有时点 Add new folder… 选 /Users/admin/播客，系统权限弹窗由用户点）。
   注意：Folders 是原生弹出菜单，后台点击会被自动关掉，需要前台操作。
3. 粘贴任务指令发送。指令模板（试写 + 建定时任务）：
   > 请在本地文件夹 /Users/admin/播客 中做两件事（不要用 @Git，不要运行终端命令，不要碰 .mp3、feed.xml、index.html）：一、立刻试写一期：读取 写稿规则.md、preferences.md、history.md，严格按规则写，依次存 episodes/_test/YYYY-MM-DD-script.txt、episodes/_test/YYYY-MM-DD-notes.md，最后写 episodes/_test/YYYY-MM-DD.ready，试写不改 history.md。二、试写完后在这条对话里建每天重复的定时任务：每天本机时间 17:00（北京时间次日 06:00）按 写稿规则.md 写正式稿，依次存 episodes/YYYY-MM-DD-script.txt、episodes/YYYY-MM-DD-notes.md，追加 history.md，最后写 episodes/YYYY-MM-DD.ready。
   只试写不建任务时，删掉第二件事。
4. 等 3–6 分钟，回复底部出现定时任务卡片（带 Daily 标签）即完成。
5. 验收：`check_episode.py <日期> --test` 全部通过；Scheduled 页面按「当前正确状态」逐条核对；如果 Active 里出现两条播客任务，把多的那条暂停，避免一天写两期。

### 改时间
在 Scheduled 里点开任务 → Time 改 → Save。改时间不影响内容，内容永远由文件决定。
