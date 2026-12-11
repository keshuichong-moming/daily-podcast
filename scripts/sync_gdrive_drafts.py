#!/usr/bin/env python3
"""《打瞌睡早报》Google 云盘云端稿件自动抓取与落盘脚本。

配合“云端 Gemini 定时任务 -> 保存 Google 文档到 Google 云盘”工作流使用：
1. 优先使用本机已登录的独立 Chrome（`~/.config/daily-podcast/chrome-profile`，默认端口 9333）
   以“新开专属标签页、用完仅关闭该标签页”的方式无感访问 Google 云盘（零额外 OAuth 密钥、
   脱离 Antigravity 也能由 launchd 长期无人值守运行）；若当前环境存在可用 `gdrive` CLI 且
   显式启用 `--use-gdrive-cli`，也可直接走 CLI。
2. 宽容扫描三个位置：
   - `打瞌睡早报/每日成稿` 文件夹
   - `打瞌睡早报` 根目录
   - Google 云盘全盘搜索当期北京时间日期（防云端 Gemini 误保存到云盘根目录）
3. 导出时对 `===SCRIPT===` 走纯文本导出（无 Markdown 符号干扰），对 `===NOTES===` 与
   `===HISTORY===` 走 Markdown 导出（保留节目笔记里的完整超链接 URL），并兼容标题分段与双文档配对。
4. 通过防半成品字数校验（≥800 非空白汉字/字符）后，按顺序原子写入：
   `episodes/YYYY-MM-DD-script.txt` -> `episodes/YYYY-MM-DD-notes.md` -> `history.md` -> `episodes/YYYY-MM-DD.ready`。
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from aistudio_web_tts import (  # noqa: E402
    DEFAULT_CHROME_BIN,
    DEFAULT_DEBUG_PORT,
    DEFAULT_PROFILE_DIR,
    _cdp_alive,
    _cdp_list_pages,
    _find_free_port,
    _goto_with_retry,
    _is_profile_cdp_running,
    _port_in_use,
)
from channel_config import load_channel_config, resolve_repo_dir  # noqa: E402

TZ_BJ = datetime.timezone(datetime.timedelta(hours=8))

DEFAULT_GDRIVE_CONFIG = {
    "root_folder_id": "1GkYziSadnPdj_5b5Xf8pwBvylKvYQVZR",
    "drafts_folder_id": "1rQCY2jZULLeooO1WGjg2DDGgk9z_pivs",
    "audio_archive_folder_id": "1B9AXA4E7jffPVmsptnYH4bOz__6GrxQd",
    "rules_doc_id": "17khDbQ5vELg-6Qbf4j5hLt8Xj2tw0_r0njFbrv8jPes",
    "preferences_doc_id": "1Fjs1Ged_BAv1z1ixnPqI9mr0-kGxrNjD9A5EQRDnCSU",
    "history_doc_id": "1C-jO4jwCRE-IrX-RIkN8bPOiqkymnG_BnD71wEud-sQ",
}

_DATE_RE = re.compile(r"(20\d{2}-\d{2}-\d{2})")
_IGNORE_TITLES = ("写稿规则", "口味档案", "已播历史", "每日成稿", "音频归档", "我的云端硬盘")
_SCRIPT_MARKER_RE = re.compile(r"(?im)^\s*(?:\\|[#>*`\s])*={2,}\s*SCRIPT\s*={2,}\s*$")
_NOTES_MARKER_RE = re.compile(r"(?im)^\s*(?:\\|[#>*`\s])*={2,}\s*NOTES\s*={2,}\s*$")
_HISTORY_MARKER_RE = re.compile(r"(?im)^\s*(?:\\|[#>*`\s])*={2,}\s*HISTORY\s*={2,}\s*$")


def log(msg: str) -> None:
    now = datetime.datetime.now(TZ_BJ).strftime("%Y-%m-%d %H:%M:%S+08")
    print(f"[{now}] [gdrive-sync] {msg}", flush=True)


def load_gdrive_config(repo_dir: Path, channel_cfg_path: Path) -> dict[str, str]:
    cfg = dict(DEFAULT_GDRIVE_CONFIG)
    if channel_cfg_path.exists():
        try:
            raw = json.loads(channel_cfg_path.read_text(encoding="utf-8"))
            gd = raw.get("gdrive")
            if isinstance(gd, dict):
                for k, v in gd.items():
                    if isinstance(v, str) and v.strip():
                        cfg[k] = v.strip()
        except Exception:
            pass
    return cfg


def load_sync_state(state_path: Path) -> dict[str, Any]:
    if state_path.exists():
        try:
            data = json.loads(state_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {"last_check_ts": 0.0, "imported_docs": {}}


def save_sync_state(state_path: Path, data: dict[str, Any]) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = state_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, state_path)


def has_built_episode(channel, stem: str) -> bool:
    mp3 = channel.episodes_path / f"{stem}.mp3"
    if mp3.exists() and mp3.stat().st_size > 1024:
        return True
    manifest = channel.state_path.parent / f"{channel.id}-audio-manifest.json"
    if manifest.exists():
        try:
            data = json.loads(manifest.read_text(encoding="utf-8"))
            if isinstance(data, dict) and stem in data:
                return True
        except Exception:
            pass
    return False


def _infer_slot_from_text(text: str) -> str:
    """从文件名、标题或正文中识别双更栏目槽位：kuaibao（每日快报）或 haowu（好物专题）。"""
    low = (text or "").lower()
    if any(k in low for k in ("每日快报", "快报", "kuaibao", "briefing")):
        return "kuaibao"
    if any(k in low for k in ("好物专题", "好物推荐", "好物", "专题", "haowu", "topic")):
        return "haowu"
    return ""


def _legacy_episode_slot(channel, date_str: str) -> str:
    """兼容无后缀旧期（如 2026-12-08），判断该期实际属于快报还是好物专题，避免同日重复抓同一栏目。"""
    if not (has_built_episode(channel, date_str) or (channel.episodes_path / f"{date_str}.ready").exists()):
        return ""
    notes_p = channel.episodes_path / f"{date_str}-notes.md"
    if notes_p.exists():
        try:
            first = notes_p.read_text(encoding="utf-8").splitlines()[0]
            slot = _infer_slot_from_text(first)
            if slot:
                return slot
        except Exception:
            pass
    script_p = channel.episodes_path / f"{date_str}-script.txt"
    if script_p.exists():
        try:
            raw = script_p.read_text(encoding="utf-8")
            if "老周：" in raw and "小夏：" in raw:
                return "haowu"
            return "kuaibao"
        except Exception:
            pass
    return ""


def is_slot_covered(channel, date_str: str, slot: str) -> bool:
    """判断指定日期的某个栏目槽位（kuaibao / haowu）是否已有成品或待配音 .ready。"""
    stem = f"{date_str}-{slot}"
    if has_built_episode(channel, stem) or (channel.episodes_path / f"{stem}.ready").exists():
        return True
    if _legacy_episode_slot(channel, date_str) == slot:
        return True
    return False


def missing_slots_for_date(channel, date_str: str) -> list[str]:
    return [slot for slot in ("kuaibao", "haowu") if not is_slot_covered(channel, date_str, slot)]


def should_poll_now(channel, sync_state: dict[str, Any], force: bool) -> tuple[bool, str]:
    if force:
        return True, "强制立即检查"
    now_bj = datetime.datetime.now(TZ_BJ)
    # 夜间休眠窗（默认北京时间 23:30–05:05）：云端最早 05:00 才开工，半夜绝不每 10 分钟空拉 Chrome
    quiet_enabled = os.environ.get("GDRIVE_QUIET_HOURS", "1").strip().lower() not in ("0", "false", "no")
    if quiet_enabled:
        bj_hm = now_bj.hour * 60 + now_bj.minute
        if bj_hm < 5 * 60 + 5 or bj_hm >= 23 * 60 + 30:
            return False, f"夜间休眠窗（北京时间 {now_bj.strftime('%H:%M')}，仅 05:05–23:30 巡检云盘），静默跳过"

    today_date = now_bj.strftime("%Y-%m-%d")
    now_ts = time.time()
    last_ts = float(sync_state.get("last_check_ts") or 0.0)
    elapsed = now_ts - last_ts

    missing = missing_slots_for_date(channel, today_date)

    # 今日双更（每日快报 + 好物专题）均已到位：不主动冷启动 Chrome 弹窗，仅在 Chrome 已开且满 60 分钟时顺带巡检
    if not missing:
        if _cdp_alive(DEFAULT_DEBUG_PORT) and _cdp_list_pages(DEFAULT_DEBUG_PORT) and elapsed >= 3600:
            return True, f"今日({today_date})双更均已到位，复用运行中 Chrome 顺带巡检"
        return False, f"今日({today_date})双更均已到位，跳过云盘轮询以节省资源"

    min_interval = int(os.environ.get("GDRIVE_POLL_INTERVAL_SEC", "600"))
    if elapsed < min_interval:
        return False, f"距上次云盘检查仅 {int(elapsed)}s (<{min_interval}s)，等待下次巡检"
    return True, f"今日({today_date})尚缺栏目 {missing}，开始检查 Google 云盘"


def clean_exported_text(raw: str) -> str:
    txt = raw.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    # 清理 Google Docs 导出时可能产生的零宽字符与不间断空格
    txt = txt.replace("\u200b", "").replace("\xa0", " ")
    return txt.strip()


def _strip_md_for_speech(text: str) -> str:
    """清理口播稿中 Google Docs 导出残留的转义字符，并规范化 [COLD_OPEN]/[SECTION:] 与双人轮次断行。"""
    lines: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if line.startswith("```"):
            continue
        # 还原 Google Docs 导出对中括号/尖括号/竖线的反斜杠转义
        line = re.sub(r"\\([\[\]<>|_*#`\-])", r"\1", line)
        # 去掉整行包裹的加粗标记
        line = re.sub(r"\*\*([^*]+)\*\*", r"\1", line)
        lines.append(line)
    out = "\n".join(lines)

    # 云端 Google Doc 有时会把 [COLD_OPEN] / [SECTION: ...] 与正文粘在同一行，强制拆为独占一行
    out = re.sub(r"[ \t]*(\[COLD_OPEN\])[ \t]*", r"\n\n\1\n", out)
    out = re.sub(r"[ \t]*(\[SECTION\s*[:：][^\]]+\])[ \t]*", r"\n\n\1\n", out)

    # 双人专题若同一段落中连续粘了多轮“老周：... 小夏：...”，自动在每轮角色前缀前断行
    out = re.sub(r"(?<=[^\n])[ \t]+((?:老周|小夏)\s*[:：])", r"\n\1", out)
    # 兜底：若角色前缀紧贴在中文标点后无空格也断行
    out = re.sub(r"([。？！…])((?:老周|小夏)\s*[:：])", r"\1\n\2", out)

    # 清理每行首尾空白并压缩多余空行
    cleaned_lines = [ln.strip() for ln in out.splitlines()]
    out = "\n".join(cleaned_lines)
    out = re.sub(r"\n{3,}", "\n\n", out)
    return out.strip()


def _count_pure_speech_chars(script_text: str) -> int:
    total = 0
    for line in script_text.splitlines():
        s = line.strip()
        if not s:
            continue
        if s == "[COLD_OPEN]" or re.match(r"^\[SECTION\s*[:：].*\]$", s):
            continue
        s = re.sub(r"^(?:老周|小夏|主讲|搭档)\s*[:：]\s*", "", s)
        s = re.sub(r"<[a-zA-Z0-9 _-]+>", "", s)
        s = re.sub(r"\s+", "", s)
        total += len(s)
    return total


def _extract_sections_by_markers(text: str) -> tuple[str, str, str]:
    """按 ===SCRIPT=== / ===NOTES=== / ===HISTORY=== 切分文本。"""
    m_s = _SCRIPT_MARKER_RE.search(text)
    m_n = _NOTES_MARKER_RE.search(text)
    m_h = _HISTORY_MARKER_RE.search(text)
    if not m_s:
        return "", "", ""

    markers: list[tuple[int, int, str]] = [(m_s.start(), m_s.end(), "script")]
    if m_n:
        markers.append((m_n.start(), m_n.end(), "notes"))
    if m_h:
        markers.append((m_h.start(), m_h.end(), "history"))
    markers.sort(key=lambda x: x[0])

    parts: dict[str, str] = {"script": "", "notes": "", "history": ""}
    for i, (_, end_pos, name) in enumerate(markers):
        next_start = markers[i + 1][0] if i + 1 < len(markers) else len(text)
        parts[name] = text[end_pos:next_start].strip()
    return parts["script"], parts["notes"], parts["history"]


def _fallback_split_single_doc(txt_body: str, md_body: str) -> tuple[str, str, str]:
    """当云端模型漏写 ===SCRIPT=== 标记时，尝试按 [COLD_OPEN] 与 # 【每日快报/好物专题】智能切分。"""
    # 尝试匹配 Markdown 标题切分（如 ## 口播稿 / ## 节目笔记）
    m_script_hdr = re.search(r"(?im)^#{1,3}\s*(?:一、\s*)?(?:口播稿|播客口播稿|正文脚本)\s*$", txt_body)
    m_notes_hdr = re.search(r"(?im)^#{1,3}\s*(?:二、\s*)?(?:节目笔记|Shownotes|单集笔记)\s*$", txt_body)
    m_hist_hdr = re.search(r"(?im)^#{1,3}\s*(?:三、\s*)?(?:历史记录|已播历史)\s*$", txt_body)

    if m_script_hdr and m_notes_hdr and m_notes_hdr.start() > m_script_hdr.end():
        script = txt_body[m_script_hdr.end() : m_notes_hdr.start()].strip()
        notes_end = m_hist_hdr.start() if (m_hist_hdr and m_hist_hdr.start() > m_notes_hdr.end()) else len(txt_body)
        notes = txt_body[m_notes_hdr.end() : notes_end].strip()
        hist = txt_body[m_hist_hdr.end() :].strip() if (m_hist_hdr and m_hist_hdr.start() > m_notes_hdr.end()) else ""
        # 如果 md_body 里也能定位节目笔记，则取 md_body 的笔记段以保留超链接
        if md_body:
            mn2 = re.search(r"(?im)^#{1,3}\s*(?:二、\s*)?(?:节目笔记|Shownotes|单集笔记)\s*$", md_body)
            mh2 = re.search(r"(?im)^#{1,3}\s*(?:三、\s*)?(?:历史记录|已播历史)\s*$", md_body)
            if mn2:
                end2 = mh2.start() if (mh2 and mh2.start() > mn2.end()) else len(md_body)
                notes = md_body[mn2.end() : end2].strip()
        return script, notes, hist

    # 再兜底：从 [COLD_OPEN] 开始到 `# 【每日快报】` / `# 【好物专题】` 之前视作口播稿
    m_cold = re.search(r"(?m)^\s*\[COLD_OPEN\]", txt_body)
    m_title = re.search(r"(?m)^\s*#?\s*【(?:每日快报|好物专题)】", txt_body)
    if m_cold and m_title and m_title.start() > m_cold.start():
        script = txt_body[m_cold.start() : m_title.start()].strip()
        notes = txt_body[m_title.start() :].strip()
        if md_body:
            mt2 = re.search(r"(?m)^\s*#?\s*【(?:每日快报|好物专题)】", md_body)
            if mt2:
                notes = md_body[mt2.start() :].strip()
        return script, notes, ""

    # 纯口播稿文档（只有 [COLD_OPEN] 和 [SECTION:]）
    if m_cold:
        return txt_body[m_cold.start() :].strip(), "", ""
    return "", "", ""


def _clean_md_notes(notes_md: str) -> str:
    """清理 Google Docs Markdown 导出给笔记带来的标题加粗与行尾多余空格，保留所有超链接。"""
    lines = []
    for raw in notes_md.splitlines():
        line = raw.rstrip()
        # 还原 Google Docs 对常见符号的误转义（保留 Markdown 链接语法）
        line = re.sub(r"\\([:._\-~*#])", r"\1", line)
        # `# **标题**` -> `# 标题`
        m = re.match(r"^(#{1,3})\s+\*\*(.+?)\*\*\s*$", line)
        if m:
            line = f"{m.group(1)} {m.group(2).strip()}"
        lines.append(line)
    out = "\n".join(lines).strip()
    out = re.sub(r"\n{3,}", "\n\n", out)
    return out


def parse_cloud_document(txt_body: str, md_body: str) -> tuple[str, str, str]:
    """解析单篇云端稿件，返回 (script_txt, notes_md, history_block)。"""
    txt_clean = clean_exported_text(txt_body)
    md_clean = clean_exported_text(md_body) if md_body else ""

    script_txt, notes_txt, hist_txt = _extract_sections_by_markers(txt_clean)
    script_md, notes_md, hist_md = _extract_sections_by_markers(md_clean) if md_clean else ("", "", "")

    # 口播稿优先用纯文本，缺省时兜底用 md；笔记优先用 md（保超链接）；历史优先用纯文本（URL 无反斜杠转义）
    if not script_txt and script_md:
        script_txt = script_md
    if notes_md:
        notes_txt = _clean_md_notes(notes_md)
    if not hist_txt and hist_md:
        hist_txt = _clean_md_notes(hist_md)

    if not script_txt:
        script_txt, notes_txt, hist_txt = _fallback_split_single_doc(txt_clean or md_clean, md_clean)

    script_txt = _strip_md_for_speech(script_txt) if script_txt else ""
    notes_txt = notes_txt.strip() if notes_txt else ""
    hist_txt = hist_txt.strip() if hist_txt else ""

    # 确保 notes 首行有 `# ` 标题标记（Google Docs txt 导出可能吞掉 `#`）
    if notes_txt:
        nlines = notes_txt.splitlines()
        first = nlines[0].strip()
        if first and not first.startswith("#"):
            nlines[0] = f"# {first}"
            notes_txt = "\n".join(nlines)

    return script_txt, notes_txt, hist_txt


def ensure_history_updated(history_path: Path, stem: str, notes_md: str, hist_block: str) -> None:
    """将当期记录写入根目录 history.md（按精确 stem 判重，支持同日双更独立记录）。"""
    existing = history_path.read_text(encoding="utf-8") if history_path.exists() else "# 已播项目与主题记录\n"
    if re.search(rf"(?m)^##\s+{re.escape(stem)}(?:\s|$)", existing):
        return

    title_line = ""
    for ln in notes_md.splitlines():
        if ln.strip().startswith("#"):
            title_line = ln.strip().lstrip("#").strip()
            break

    block = hist_block.strip()
    if block:
        # 无论云端首行写成 `## YYYY-MM-DD ...`、`# YYYY-MM-DD ...` 还是纯 `YYYY-MM-DD ...`，统一规范为单行 `## {stem} ...`，绝不重复标题行
        lines = block.splitlines()
        first_clean = re.sub(r"^\s*#+\s*", "", lines[0]).strip() if lines else ""
        m_hdr = re.match(r"^(20\d{2}-\d{2}-\d{2}(?:-[a-z0-9]+)?)(.*)$", first_clean, re.I)
        if m_hdr:
            rest = m_hdr.group(2).strip()
            lines[0] = f"## {stem} {rest or title_line or '打瞌睡早报'}".rstrip()
            block = "\n".join(lines)
        else:
            block = f"## {stem} {title_line or '打瞌睡早报'}\n{block}"
    else:
        block = f"## {stem} {title_line or '打瞌睡早报'}\n- 主题：{title_line or stem}"

    new_content = existing.rstrip() + "\n\n" + block.strip() + "\n"
    tmp = history_path.with_suffix(".tmp")
    tmp.write_text(new_content, encoding="utf-8")
    os.replace(tmp, history_path)


class ChromeDriveSession:
    """复用独立 Chrome 9333 登录态（新开独立标签页、用完仅关自己那页），免额外 OAuth 抓取 Google Drive。"""

    def __init__(
        self,
        chrome_bin: str = DEFAULT_CHROME_BIN,
        profile_dir: Path = DEFAULT_PROFILE_DIR,
        debug_port: int = DEFAULT_DEBUG_PORT,
    ) -> None:
        self.chrome_bin = chrome_bin
        self.profile_dir = profile_dir
        self.debug_port = debug_port
        self._proc: subprocess.Popen | None = None
        self._we_launched = False
        self._we_created_page = False
        self._active_port = debug_port
        self._pw = None
        self._browser = None
        self._ctx = None
        self._page = None

    def __enter__(self) -> "ChromeDriveSession":
        from playwright.sync_api import sync_playwright

        start_url = "https://drive.google.com/drive/my-drive"
        reusing = False
        pages_before: list[dict[str, Any]] = []

        if _cdp_alive(self.debug_port):
            if _is_profile_cdp_running(self.profile_dir, self.debug_port):
                reusing = True
                pages_before = _cdp_list_pages(self.debug_port)
            else:
                self._active_port = _find_free_port(self.debug_port + 1)
        elif _port_in_use(self.debug_port):
            self._active_port = _find_free_port(self.debug_port + 1)

        if reusing:
            if not pages_before:
                subprocess.Popen(
                    [
                        self.chrome_bin,
                        f"--user-data-dir={self.profile_dir}",
                        f"--remote-debugging-port={self._active_port}",
                        "--no-first-run",
                        "--no-default-browser-check",
                        start_url,
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                for _ in range(30):
                    if _cdp_list_pages(self._active_port):
                        break
                    time.sleep(0.5)
        else:
            self._we_launched = True
            self._proc = subprocess.Popen(
                [
                    self.chrome_bin,
                    f"--user-data-dir={self.profile_dir}",
                    f"--remote-debugging-port={self._active_port}",
                    "--no-first-run",
                    "--no-default-browser-check",
                    start_url,
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            for _ in range(36):
                if _cdp_alive(self._active_port) and _cdp_list_pages(self._active_port):
                    break
                time.sleep(0.5)
            else:
                self._close_launched_chrome()
                raise RuntimeError(f"独立 Chrome 启动超时（port {self._active_port}）")

        try:
            self._pw = sync_playwright().start()
            self._browser = self._pw.chromium.connect_over_cdp(f"http://127.0.0.1:{self._active_port}")
            self._ctx = self._browser.contexts[0] if self._browser.contexts else self._browser.new_context()
            if reusing and pages_before:
                # 复用外部 Chrome 时强制新开独立标签页，绝不碰用户原有标签页
                self._page = self._ctx.new_page()
            else:
                self._page = self._ctx.pages[-1] if self._ctx.pages else self._ctx.new_page()
            self._we_created_page = True
            return self
        except Exception:
            self.__exit__(None, None, None)
            raise

    def _close_launched_chrome(self) -> None:
        if self._we_launched and self._proc is not None:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=8)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
            self._proc = None

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        if not self._we_launched and self._we_created_page and self._page is not None:
            try:
                if not self._page.is_closed():
                    self._page.close()
            except Exception:
                pass
        try:
            if self._pw is not None:
                self._pw.stop()
        except Exception:
            pass
        self._pw = None
        self._browser = None
        self._ctx = None
        self._page = None
        self._we_created_page = False
        self._close_launched_chrome()

    def list_url_items(self, url: str, wait_ms: int = 4000) -> list[dict[str, str]]:
        assert self._page is not None
        _goto_with_retry(self._page, url, attempts=3, timeout_ms=30000)
        self._page.wait_for_timeout(wait_ms)
        if "accounts.google.com" in self._page.url:
            raise RuntimeError("Google 云盘登录态已失效，请在独立 Chrome 重新登录一次")
        items = self._page.evaluate(
            """() => {
            const out = [];
            const seen = new Set();
            document.querySelectorAll('[data-id]').forEach(el => {
                const id = (el.getAttribute('data-id') || '').trim();
                if (!id || id.length < 15 || seen.has(id)) return;
                const raw = (el.getAttribute('aria-label') || el.innerText || '').replace(/\\s+/g, ' ').trim();
                if (!raw) return;
                // 优先取网格/列表行中的真实文档名节点
                const nameNode = el.querySelector('[data-tooltip], .KL4NAf, .Q5txwe');
                const title = (nameNode ? (nameNode.getAttribute('data-tooltip') || nameNode.innerText) : raw).replace(/\\s+/g, ' ').trim();
                seen.add(id);
                out.push({id, title: title.slice(0, 160), raw: raw.slice(0, 220)});
            });
            return out;
        }"""
        )
        return items if isinstance(items, list) else []

    def _download_via_chrome_page(self, url: str) -> str:
        """走 Chrome 浏览器原生网络栈触发文件下载，彻底规避 Playwright Node 层跨代理 ECONNRESET。"""
        import tempfile

        assert self._page is not None
        with self._page.expect_download(timeout=28000) as dl_info:
            try:
                self._page.goto(url, timeout=25000)
            except Exception:
                # 触发附件下载时 page.goto 会抛出 Download is starting，属于正常预期
                pass
        dl = dl_info.value
        tmp = Path(tempfile.gettempdir()) / f"daily_podcast_export_{os.getpid()}_{int(time.time() * 1000)}.tmp"
        try:
            dl.save_as(str(tmp))
            body = tmp.read_text(encoding="utf-8", errors="replace")
            if body.lstrip().startswith("<!DOCTYPE html") or "<html" in body[:200].lower():
                return ""
            return body
        finally:
            tmp.unlink(missing_ok=True)

    def _fetch_export_url(self, url: str) -> str:
        """优先走 Chrome 原生下载通道（带重试），失败再回退 Playwright request。"""
        for attempt in range(2):
            try:
                body = self._download_via_chrome_page(url)
                if body:
                    return body
            except Exception:
                time.sleep(1.2 * (attempt + 1))

        assert self._ctx is not None
        for attempt in range(2):
            try:
                resp = self._ctx.request.get(url, timeout=25000)
                if resp.status == 200:
                    ct = (resp.headers.get("content-type") or "").lower()
                    body = resp.text()
                    if "text/html" not in ct and not body.lstrip().startswith("<!DOCTYPE html"):
                        return body
            except Exception:
                time.sleep(1.5 * (attempt + 1))
        return ""

    def export_doc(self, file_id: str) -> tuple[str, str]:
        """同时导出 Google Doc 的纯文本（给口播稿）和 Markdown（保留笔记超链接），若为普通上传文本则直下。"""
        txt = self._fetch_export_url(f"https://docs.google.com/document/d/{file_id}/export?format=txt")
        md = self._fetch_export_url(f"https://docs.google.com/document/d/{file_id}/export?format=md")

        # 若不是原生 Google Doc（比如云端直接上传了 .txt / .md 普通文件），回退到 Drive 直下
        if not txt and not md:
            body = self._fetch_export_url(f"https://drive.google.com/uc?export=download&id={file_id}")
            if body:
                txt = body
                md = body
        return txt, md


def sync_via_chrome(
    repo_dir: Path,
    channel,
    gd_cfg: dict[str, str],
    sync_state: dict[str, Any],
    target_date: str = "",
    lookback_days: int = 3,
    force: bool = False,
) -> list[str]:
    """扫描云端文件夹与搜索结果，抓取新稿件并落盘返回成功落地的 stem 列表。"""
    now_bj = datetime.datetime.now(TZ_BJ).date()
    if target_date:
        allowed_dates = {target_date}
    else:
        allowed_dates = {
            (now_bj - datetime.timedelta(days=d)).strftime("%Y-%m-%d")
            for d in range(max(1, lookback_days))
        }

    imported_stems: list[str] = []
    imported_docs: dict[str, Any] = sync_state.setdefault("imported_docs", {})

    with ChromeDriveSession() as drive:
        candidates: dict[str, dict[str, str]] = {}
        scan_urls = []
        if gd_cfg.get("drafts_folder_id"):
            scan_urls.append(f"https://drive.google.com/drive/folders/{gd_cfg['drafts_folder_id']}")
        if gd_cfg.get("root_folder_id"):
            scan_urls.append(f"https://drive.google.com/drive/folders/{gd_cfg['root_folder_id']}")

        for u in scan_urls:
            for item in drive.list_url_items(u):
                candidates[item["id"]] = item

        # 若今日尚缺任一栏目在专属文件夹中未发现，全盘搜索一次今日日期兜底（防云端 Gemini 丢到云盘根目录）
        search_date = target_date or now_bj.strftime("%Y-%m-%d")
        need_search = False
        if missing_slots_for_date(channel, search_date):
            matched_for_search = [
                it for it in candidates.values()
                if search_date in (it.get("title", "") + " " + it.get("raw", ""))
                and not re.search(r"\.(mp3|wav|m4a|zip)\b", it.get("title", "") + " " + it.get("raw", ""), re.I)
            ]
            # 若待补槽位比专属目录已见到的当日文档数还多，全盘搜一次兜底
            if len(matched_for_search) < 2:
                need_search = True
        if need_search:
            search_url = f"https://drive.google.com/drive/search?q={search_date}"
            for item in drive.list_url_items(search_url, wait_ms=4500):
                candidates.setdefault(item["id"], item)

        already_imported_ids: set[str] = set()
        if not force:
            for rec in imported_docs.values():
                if isinstance(rec, dict):
                    for did in rec.get("doc_ids") or []:
                        already_imported_ids.add(str(did))

        # 收集近 N 天所有候选文档，按 (日期, 栏目槽位) 独立处理（支持每日双更：kuaibao + haowu）
        skip_ids = {
            gd_cfg.get("root_folder_id", ""),
            gd_cfg.get("drafts_folder_id", ""),
            gd_cfg.get("audio_archive_folder_id", ""),
            gd_cfg.get("rules_doc_id", ""),
            gd_cfg.get("preferences_doc_id", ""),
            gd_cfg.get("history_doc_id", ""),
        }
        eligible_docs: list[tuple[str, str, dict[str, str]]] = []
        for fid, it in candidates.items():
            if fid in skip_ids or fid in already_imported_ids:
                continue
            title = it.get("title", "")
            raw = it.get("raw", "")
            if any(ig in title for ig in _IGNORE_TITLES):
                continue
            if re.search(r"\.(mp3|wav|m4a|zip)\b", title + " " + raw, re.I):
                continue
            m = _DATE_RE.search(title) or _DATE_RE.search(raw)
            if not m:
                continue
            dt_str = m.group(1)
            if dt_str not in allowed_dates:
                continue
            hint_slot = _infer_slot_from_text(title) or _infer_slot_from_text(raw)
            eligible_docs.append((dt_str, hint_slot, it))

        # 按日期与标题稳定排序，逐篇导出并落盘
        eligible_docs.sort(key=lambda x: (x[0], x[1], x[2].get("title", "")))
        for dt_str, hint_slot, doc_item in eligible_docs:
            # 已知槽位且该槽位已覆盖，直接跳过，免多余网络导出
            if not force and hint_slot and is_slot_covered(channel, dt_str, hint_slot):
                continue

            raw_txt, raw_md = drive.export_doc(doc_item["id"])
            if not (raw_txt or raw_md):
                continue
            script_txt, notes_md, hist_block = parse_cloud_document(raw_txt, raw_md)
            pure_chars = _count_pure_speech_chars(script_txt)
            has_notes = len(notes_md.strip()) >= 80
            has_hist = len(hist_block.strip()) >= 30
            script_ended = bool(re.search(r"[。！？…\"”'’）)\]]\s*$", script_txt.strip()))
            is_complete = pure_chars >= 1200 and has_notes and has_hist and script_ended

            pending_docs: dict[str, Any] = sync_state.setdefault("pending_docs", {})
            doc_id = doc_item["id"]
            if not is_complete:
                now_ts = time.time()
                total_len = len(raw_txt or "") + len(raw_md or "")
                prev = pending_docs.get(doc_id) if isinstance(pending_docs.get(doc_id), dict) else None
                if prev and prev.get("total_len") == total_len:
                    stable_sec = now_ts - float(prev.get("stable_since_ts") or now_ts)
                else:
                    pending_docs[doc_id] = {
                        "total_len": total_len,
                        "stable_since_ts": now_ts,
                        "pure_chars": pure_chars,
                    }
                    stable_sec = 0.0

                # 仅当正文已 ≥1200 字且整篇文档连续 25 分钟不再增长（说明云端已彻底写完但可能漏了三段标记）才兜底放行
                if not (pure_chars >= 1200 and stable_sec >= 1500):
                    log(
                        f"跳过 {doc_item.get('title', dt_str)}：云端文档疑似仍在流式写入中"
                        f"（有效字数={pure_chars}, notes={len(notes_md.strip())}, history={len(hist_block.strip())}, "
                        f"句尾完整={script_ended}, 静置={int(stable_sec)}s），等待完整后抓取"
                    )
                    continue
                log(
                    f"放行 {doc_item.get('title', dt_str)}：虽缺少部分尾段标记但文档已静置 {int(stable_sec)}s 不再增长"
                )
            pending_docs.pop(doc_id, None)

            # 结合文件名与正文内容精确判定栏目槽位（kuaibao / haowu）
            is_dialog = "老周：" in script_txt and "小夏：" in script_txt
            slot = (
                hint_slot
                or _infer_slot_from_text(notes_md.splitlines()[0] if notes_md else "")
                or ("haowu" if is_dialog else "kuaibao")
            )
            if not force and is_slot_covered(channel, dt_str, slot):
                continue

            stem = f"{dt_str}-{slot}"
            if not notes_md:
                mode_tag = "【好物专题】" if slot == "haowu" else "【每日快报】"
                notes_md = f"# {mode_tag}打瞌睡早报 {dt_str}\n\n本期稿件由云端自动同步生成。\n"

            channel.episodes_path.mkdir(parents=True, exist_ok=True)
            script_path = channel.episodes_path / f"{stem}-script.txt"
            notes_path = channel.episodes_path / f"{stem}-notes.md"
            ready_file = channel.episodes_path / f"{stem}.ready"

            script_path.write_text(script_txt.rstrip() + "\n", encoding="utf-8")
            notes_path.write_text(notes_md.rstrip() + "\n", encoding="utf-8")
            ensure_history_updated(channel.history_path, stem, notes_md, hist_block)

            title_first = notes_md.splitlines()[0].lstrip("#").strip() if notes_md else stem
            now_str = datetime.datetime.now(TZ_BJ).strftime("%Y-%m-%d %H:%M:%S+08")
            ready_file.write_text(f"{now_str} | gdrive | {title_first}\n", encoding="utf-8")

            imported_docs[stem] = {
                "doc_ids": [doc_item["id"]],
                "imported_at": now_str,
                "chars": pure_chars,
                "title": title_first,
            }
            imported_stems.append(stem)
            log(f"成功从 Google 云盘抓取 {stem}（{pure_chars} 字，标题：{title_first[:42]}），已生成 .ready")

    return imported_stems


def main() -> int:
    parser = argparse.ArgumentParser(description="从 Google 云盘自动抓取云端 Gemini 播客稿件到本地")
    parser.add_argument("--repo-dir", default="", help="播客仓库根目录")
    parser.add_argument("--channel", default="", help="频道配置 JSON 路径")
    parser.add_argument("--date", default="", help="只抓取指定北京时间日期 YYYY-MM-DD")
    parser.add_argument("--now", action="store_true", help="忽略 10 分钟轮询节流立即检查（不覆盖已抓期次）")
    parser.add_argument("--force", action="store_true", help="强制重新抓取并覆盖已有期次")
    parser.add_argument("--lookback-days", type=int, default=3, help="默认回看天数（含今日）")
    args = parser.parse_args()

    repo_dir = resolve_repo_dir(args.repo_dir)
    cfg_rel = args.channel or os.environ.get("PODCAST_CHANNEL", "") or "channels/daily-open-source.json"
    cfg_path = Path(cfg_rel) if Path(cfg_rel).is_absolute() else (repo_dir / cfg_rel)
    channel = load_channel_config(repo_dir, str(cfg_path))
    gd_cfg = load_gdrive_config(repo_dir, cfg_path)

    state_path = channel.state_path.parent / "gdrive_sync_state.json"
    sync_state = load_sync_state(state_path)

    do_poll, reason = should_poll_now(channel, sync_state, force=bool(args.now or args.force or args.date))
    if not do_poll:
        return 0

    log(reason)
    sync_state["last_check_ts"] = time.time()
    save_sync_state(state_path, sync_state)

    try:
        imported = sync_via_chrome(
            repo_dir=repo_dir,
            channel=channel,
            gd_cfg=gd_cfg,
            sync_state=sync_state,
            target_date=args.date.strip(),
            lookback_days=args.lookback_days,
            force=bool(args.force),
        )
        sync_state["last_check_ts"] = time.time()
        sync_state["last_result"] = f"ok:{len(imported)}"
        save_sync_state(state_path, sync_state)
        if not imported:
            log("本次云盘巡检未发现待抓取的新正式稿")
        return 0
    except Exception as e:
        log(f"云盘抓取异常（不阻断本地流程）: {type(e).__name__}: {str(e)[:180]}")
        sync_state["last_result"] = f"err:{type(e).__name__}"
        save_sync_state(state_path, sync_state)
        return 0


if __name__ == "__main__":
    sys.exit(main())
