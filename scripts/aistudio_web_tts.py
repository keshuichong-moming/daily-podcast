#!/usr/bin/env python3
"""《打瞌睡早报》Google AI Studio 网页端免费自动配音模块（本机独立 Chrome CDP）。

设计原则与安全红线：
1. 使用本机真实 `/Applications/Google Chrome.app` + 独立配置目录 `~/.config/daily-podcast/chrome-profile`
   （端口默认 9333），绝不触碰用户日常上网的 Chrome 配置，也绝不使用无头模式、不伪装 UA、不加载任何反检测插件；
2. 首次登录由用户在可见窗口内亲自完成，后续冷启动自动沿用登录态；若遇到未登录、人机验证或 403/429，
   立即停止并回报不可用（绝不绕过），交由上层脚本安全退回官方免费 API；
3. 优先从 `MakerSuiteService/GenerateContent` 流式 JSON/protobuf 响应树中递归提取全部 `audio/l16` base64
   分片并补 44 字节 RIFF WAV 头无损直写；若直取失败或为空，自动回退 CDP `Browser.downloadProgress`
   事件监听下载（最后以磁盘稳定轮询保底），消除固定死等；
4. 若本次启动前 9333 未运行，则由本模块自动拉起、整期合成完毕后自动仅关闭该独立 Chrome 进程，不在桌面留残窗。
"""
from __future__ import annotations

import base64
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import time
import urllib.request
from pathlib import Path
from typing import Any, Callable, Sequence

DEFAULT_CHROME_BIN = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
DEFAULT_PROFILE_DIR = Path.home() / ".config" / "daily-podcast" / "chrome-profile"
DEFAULT_DEBUG_PORT = 9333

DEFAULT_PCM_SAMPLE_RATE = 24000
DEFAULT_PCM_CHANNELS = 1
DEFAULT_PCM_BITS = 16

_XSSI_PREFIX_RE = re.compile(r"^\ufeff?\s*\)\]\}'\s*")
_B64_CHARS_RE = re.compile(r"^[A-Za-z0-9+/=_-]+$")
_DATA_URI_L16_RE = re.compile(r"^data:(audio/l16[^,]*);base64,(.+)$", re.I | re.S)
_RATE_RE = re.compile(r"(?:^|;|\s)rate\s*=\s*(\d+)", re.I)
_CHANNELS_RE = re.compile(r"(?:^|;|\s)channels\s*=\s*(\d+)", re.I)
_CHUNK_LEN_LINE_RE = re.compile(r"\d+\s*(?:\r?\n|$)")


def _wait_visible(locator: Any, timeout_ms: int) -> bool:
    """真正等待元素可见（Playwright 的 Locator.is_visible 已废弃并忽略 timeout 参数）。"""
    try:
        locator.wait_for(state="visible", timeout=timeout_ms)
        return True
    except Exception:
        return False


def _is_visible_now(locator: Any) -> bool:
    """无等待瞬时可见性探针（不传已废弃的 timeout 参数）。"""
    try:
        return bool(locator.is_visible())
    except Exception:
        return False


def _dismiss_overlays(page: Any) -> None:
    """尝试关闭残留的 Angular CDK 抽屉/弹窗，防止主容器被 aria-hidden='true' 锁死。"""
    ov = page.locator(".cdk-overlay-container")
    close_btn = ov.locator(
        "button[aria-label='关闭面板'], button[aria-label='Close'], button[aria-label='close'], "
        "button:has(span:text-is('close'))"
    ).first
    try:
        if _is_visible_now(close_btn):
            close_btn.click(timeout=1500)
            page.wait_for_timeout(200)
    except Exception:
        pass
    for _ in range(3):
        try:
            has_overlay = ov.locator(
                "input:visible, textarea:visible, [role='dialog']:visible, .cdk-overlay-pane:visible"
            ).count() > 0
            if not has_overlay:
                break
            page.keyboard.press("Escape")
            page.wait_for_timeout(220)
            backdrop = ov.locator(".cdk-overlay-backdrop-showing, .cdk-overlay-backdrop").first
            if _is_visible_now(backdrop):
                backdrop.click(position={"x": 8, "y": 8}, force=True, timeout=1200)
                page.wait_for_timeout(220)
        except Exception:
            break


def _goto_with_retry(page: Any, url: str, attempts: int = 3, timeout_ms: int = 30000) -> None:
    """带退避重试的页面跳转，自动扛过代理瞬时 ERR_CONNECTION_RESET / ERR_CONNECTION_CLOSED。"""
    last_err: Exception | None = None
    for i in range(max(1, attempts)):
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
            return
        except Exception as e:
            last_err = e
            if i + 1 < attempts:
                time.sleep(1.8 * (i + 1))
    if last_err is not None:
        raise last_err


def _wait_editor_ready(page: Any, timeout_ms: int = 18000) -> None:
    """轮询等待编辑区文本框或欢迎页 Create new dialog 先出现者，并在需要时自动进入编辑区。"""
    tb = page.get_by_role("textbox", name="Speech block text").first
    create_btn = page.get_by_text("Create new dialog").first
    deadline = time.time() + max(1.0, timeout_ms / 1000.0)
    while time.time() < deadline:
        if _is_visible_now(tb):
            return
        if _is_visible_now(create_btn):
            create_btn.click()
            tb.wait_for(state="visible", timeout=12000)
            page.wait_for_timeout(300)
            return
        page.wait_for_timeout(250)
    # 兜底清理可能遮挡主容器的残留抽屉后再做一次明确 wait_for
    _dismiss_overlays(page)
    if _is_visible_now(create_btn):
        create_btn.click()
    tb.wait_for(state="visible", timeout=8000)


class AIStudioWebUnavailable(RuntimeError):
    """网页通道当前不可用（环境缺失、未登录、遇验证或非 200），应安全回退 API。"""


def _local_urlopen(url: str, timeout: float = 2.0):
    """直连本机 127.0.0.1，绕过系统/环境变量代理。"""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return opener.open(url, timeout=timeout)


def _cdp_version(port: int) -> dict[str, Any] | None:
    try:
        with _local_urlopen(f"http://127.0.0.1:{port}/json/version", timeout=1.5) as r:
            if r.status != 200:
                return None
            data = json.loads(r.read().decode("utf-8", errors="replace"))
            return data if isinstance(data, dict) and data.get("webSocketDebuggerUrl") else None
    except Exception:
        return None


def _cdp_alive(port: int) -> bool:
    return _cdp_version(port) is not None


def _cdp_list_pages(port: int) -> list[dict[str, Any]]:
    try:
        with _local_urlopen(f"http://127.0.0.1:{port}/json/list", timeout=1.5) as r:
            if r.status != 200:
                return []
            data = json.loads(r.read().decode("utf-8", errors="replace"))
            if isinstance(data, list):
                return [t for t in data if isinstance(t, dict) and t.get("type") == "page"]
    except Exception:
        pass
    return []


def _port_in_use(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.3)
        return s.connect_ex(("127.0.0.1", port)) == 0


def _find_free_port(start_port: int, max_scan: int = 20) -> int:
    for p in range(start_port, start_port + max_scan):
        if not _port_in_use(p):
            return p
    return start_port


def _is_profile_cdp_running(profile_dir: Path, port: int) -> bool:
    """检查目标端口是否为当前专用 Chrome 配置目录打开的 CDP 实例。"""
    if not _cdp_alive(port):
        return False
    try:
        out = subprocess.check_output(["ps", "-ax", "-o", "command="], text=True, timeout=3)
        prof_str = str(profile_dir.resolve())
        port_flag = f"--remote-debugging-port={port}"
        for line in out.splitlines():
            if prof_str in line and port_flag in line:
                return True
    except Exception:
        return True
    return False


def _merge_adjacent_turns(turns: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """合并连续相同说话人的台词，确保与 AI Studio 的 Speaker 1 / Speaker 2 交替块一一对应。"""
    merged: list[tuple[str, str]] = []
    for role, text in turns:
        t = text.strip()
        if not t:
            continue
        if merged and merged[-1][0] == role:
            merged[-1] = (role, merged[-1][1] + "\n" + t)
        else:
            merged.append((role, t))
    return merged


def _normalize_styled_turns(
    turns: Sequence[tuple[str, str] | tuple[str, str, str | None]],
    style_main: str = "",
    style_cohost: str = "",
) -> tuple[list[tuple[str, str, str]], bool]:
    """将 2 元组或 3 元组轮次规范化为 (role, text, style) 列表。

    - 同角色相邻且 style 一致时合并；
    - 单角色块中相邻 style 不同时保留独立块（避免丢弃情绪变化）；
    - 双角色块因网页端块位严格按 Speaker 1 / Speaker 2 交替，同角色相邻不同 style 须合并并告警。
    """
    default_main = (style_main or "").strip()
    default_cohost = (style_cohost or "").strip()
    expanded: list[tuple[str, str, str]] = []
    for item in turns:
        if len(item) >= 3:
            role, text, raw_style = item[0], item[1], item[2]
            st = (
                (default_cohost if role == "cohost" else default_main)
                if raw_style is None
                else str(raw_style).strip()
            )
        else:
            role, text = item[0], item[1]
            st = default_cohost if role == "cohost" else default_main
        t = str(text).strip()
        if not t:
            continue
        expanded.append((role, t, st))

    if not expanded:
        return [], False

    is_multi_role = len({r for r, _, _ in expanded}) >= 2
    merged: list[tuple[str, str, str]] = []
    style_conflict_warn = False
    for role, text, st in expanded:
        if merged and merged[-1][0] == role:
            prev_role, prev_text, prev_st = merged[-1]
            if prev_st == st:
                merged[-1] = (prev_role, prev_text + "\n" + text, prev_st)
            elif is_multi_role:
                merged[-1] = (prev_role, prev_text + "\n" + text, prev_st)
                style_conflict_warn = True
            else:
                merged.append((role, text, st))
        else:
            merged.append((role, text, st))
    return merged, style_conflict_warn


def _parse_l16_params(mime: str) -> tuple[int, int]:
    """从 audio/l16 MIME 字符串提取采样率与声道数。"""
    sr = DEFAULT_PCM_SAMPLE_RATE
    ch = DEFAULT_PCM_CHANNELS
    mr = _RATE_RE.search(mime)
    if mr:
        val = int(mr.group(1))
        if 8000 <= val <= 192000:
            sr = val
    mc = _CHANNELS_RE.search(mime)
    if mc:
        val = int(mc.group(1))
        if 1 <= val <= 8:
            ch = val
    return sr, ch


def _decode_base64_strict(raw: str) -> bytes | None:
    """严格解码 base64（不设最小长度阈值，兼容短尾片与 urlsafe base64）。"""
    compact = re.sub(r"\s+", "", raw)
    if not compact or len(compact) % 4 == 1 or not _B64_CHARS_RE.match(compact):
        return None
    pad = (-len(compact)) % 4
    if pad:
        compact += "=" * pad
    try:
        if "-" in compact or "_" in compact:
            return base64.urlsafe_b64decode(compact)
        return base64.b64decode(compact, validate=True)
    except Exception:
        return None


def _iter_json_roots(body_text: str) -> list[Any]:
    """解析单个 JSON 或流式多块 JSON/protobuf 响应体，自动剥离 XSSI 前缀。"""
    cleaned = _XSSI_PREFIX_RE.sub("", body_text).strip()
    if not cleaned:
        return []
    try:
        return [json.loads(cleaned)]
    except Exception:
        pass

    decoder = json.JSONDecoder()
    roots: list[Any] = []
    pos = 0
    n = len(cleaned)
    while pos < n:
        ch = cleaned[pos]
        if ch in " \t\r\n,;":
            pos += 1
            continue
        if cleaned.startswith(")]}'", pos):
            pos += 4
            continue
        if pos == 0 or cleaned[pos - 1] in "\r\n":
            ml = _CHUNK_LEN_LINE_RE.match(cleaned, pos)
            if ml:
                pos = ml.end()
                continue
        if ch in "[{":
            try:
                obj, end = decoder.raw_decode(cleaned, pos)
                roots.append(obj)
                pos = end
                continue
            except json.JSONDecodeError:
                pos += 1
                continue
        next_arr = cleaned.find("[", pos)
        next_obj = cleaned.find("{", pos)
        cands = [p for p in (next_arr, next_obj) if p != -1]
        if not cands:
            break
        pos = min(cands)
    return roots


def build_wav_bytes(
    pcm_bytes: bytes,
    sample_rate: int = DEFAULT_PCM_SAMPLE_RATE,
    channels: int = DEFAULT_PCM_CHANNELS,
    bits_per_sample: int = DEFAULT_PCM_BITS,
) -> bytes:
    """为原始小端 PCM (s16le) 补上标准 44 字节 RIFF/WAVE 头。"""
    bytes_per_sample = bits_per_sample // 8
    byte_rate = sample_rate * channels * bytes_per_sample
    block_align = channels * bytes_per_sample
    data_size = len(pcm_bytes)
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        36 + data_size,
        b"WAVE",
        b"fmt ",
        16,
        1,
        channels,
        sample_rate,
        byte_rate,
        block_align,
        bits_per_sample,
        b"data",
        data_size,
    )
    return header + pcm_bytes


def extract_pcm_from_generate_content_response(body_text: str) -> tuple[bytes, int, int]:
    """从 MakerSuiteService/GenerateContent 响应树递归提取全部 audio/l16 PCM 分片。

    严禁使用字符长度正则截断，确保末尾 20–30ms（如 960B / 1440B）短分片 100% 无损保留。
    返回 (pcm_bytes, sample_rate, channels)。
    """
    roots = _iter_json_roots(body_text)
    if not roots:
        return b"", DEFAULT_PCM_SAMPLE_RATE, DEFAULT_PCM_CHANNELS

    chunks: list[bytes] = []
    sample_rate = DEFAULT_PCM_SAMPLE_RATE
    channels = DEFAULT_PCM_CHANNELS
    got_params = False

    def _record_params(mime: str) -> tuple[int, int]:
        nonlocal sample_rate, channels, got_params
        sr, ch = _parse_l16_params(mime)
        if not got_params:
            sample_rate, channels = sr, ch
            got_params = True
        return sr, ch

    def walk(node: Any) -> None:
        if isinstance(node, str):
            m = _DATA_URI_L16_RE.match(node.strip())
            if m:
                mime, b64_part = m.group(1), m.group(2)
                decoded = _decode_base64_strict(b64_part)
                _, ch = _parse_l16_params(mime)
                if decoded and len(decoded) % (2 * ch) == 0:
                    _record_params(mime)
                    chunks.append(decoded)
            return

        if isinstance(node, dict):
            mime = node.get("mimeType") or node.get("mime_type") or node.get("mime")
            data_val = node.get("data")
            consumed_data = False
            if (
                isinstance(mime, str)
                and mime.strip().lower().startswith("audio/l16")
                and isinstance(data_val, str)
            ):
                decoded = _decode_base64_strict(data_val)
                _, ch = _parse_l16_params(mime)
                if decoded and len(decoded) % (2 * ch) == 0:
                    _record_params(mime)
                    chunks.append(decoded)
                    consumed_data = True
            for k, v in node.items():
                if consumed_data and k == "data":
                    continue
                walk(v)
            return

        if isinstance(node, list):
            i = 0
            length = len(node)
            while i < length:
                elem = node[i]
                if isinstance(elem, str) and elem.strip().lower().startswith("audio/l16"):
                    mime = elem.strip()
                    _, ch = _parse_l16_params(mime)
                    j = i + 1
                    while j < length and node[j] is None:
                        j += 1
                    if j < length and isinstance(node[j], str):
                        cand = node[j]
                        if not cand.strip().lower().startswith("audio/"):
                            decoded = _decode_base64_strict(cand)
                            if decoded and len(decoded) % (2 * ch) == 0:
                                _record_params(mime)
                                chunks.append(decoded)
                                i = j + 1
                                continue
                walk(elem)
                i += 1

    for root in roots:
        walk(root)

    return b"".join(chunks), sample_rate, channels


def extract_wav_from_generate_content_response(body_text: str) -> bytes | None:
    """从 GenerateContent 响应体直取完整 WAV 字节（含 44 字节 RIFF 头）；失败返回 None。"""
    pcm, sr, ch = extract_pcm_from_generate_content_response(body_text)
    if not pcm:
        return None
    if len(pcm) >= 44 and pcm[:4] == b"RIFF" and pcm[8:12] == b"WAVE":
        return pcm
    return build_wav_bytes(pcm, sample_rate=sr, channels=ch, bits_per_sample=DEFAULT_PCM_BITS)


def _voice_matches_label(voice_name: str, label: str) -> bool:
    """词边界精确匹配音色名，避免短名子串误命中。"""
    pattern = rf"(?<![A-Za-z0-9]){re.escape(voice_name.strip())}(?![A-Za-z0-9])"
    return bool(re.search(pattern, label.strip(), re.I))


class AIStudioWebSession:
    """管理独立 Chrome 生命周期与 AI Studio 语音合成页会话。"""

    def __init__(
        self,
        model: str,
        dl_dir: Path,
        log_fn: Callable[[str], None],
        chrome_bin: str = DEFAULT_CHROME_BIN,
        profile_dir: Path = DEFAULT_PROFILE_DIR,
        debug_port: int = DEFAULT_DEBUG_PORT,
    ) -> None:
        self.model = model
        self.dl_dir = dl_dir
        self.log = log_fn
        self.chrome_bin = chrome_bin
        self.profile_dir = profile_dir
        self.debug_port = debug_port

        self._proc: subprocess.Popen | None = None
        self._we_launched = False
        self._we_created_page = False
        self._active_port = debug_port
        self._pw = None
        self._browser = None
        self._browser_cdp = None
        self._page = None
        self._current_voices: dict[int, str] = {}
        self._dl_events: dict[str, dict[str, Any]] = {}
        self._warned_no_block_style = False

    def _on_download_will_begin(self, params: dict[str, Any]) -> None:
        guid = str(params.get("guid") or "")
        if not guid:
            return
        entry = self._dl_events.setdefault(guid, {})
        entry["suggestedFilename"] = str(params.get("suggestedFilename") or "")
        entry.setdefault("state", "inProgress")

    def _on_download_progress(self, params: dict[str, Any]) -> None:
        guid = str(params.get("guid") or "")
        if not guid:
            return
        entry = self._dl_events.setdefault(guid, {})
        entry["state"] = str(params.get("state") or "")
        if params.get("filePath"):
            entry["filePath"] = str(params["filePath"])

    def __enter__(self) -> "AIStudioWebSession":
        if not Path(self.chrome_bin).exists():
            raise AIStudioWebUnavailable(f"未找到本机 Chrome: {self.chrome_bin}")
        if not self.profile_dir.exists():
            raise AIStudioWebUnavailable(f"尚未初始化专用 Chrome 配置目录: {self.profile_dir}")

        try:
            from playwright.sync_api import sync_playwright
        except Exception as e:
            raise AIStudioWebUnavailable(f"未安装 playwright: {e}") from e

        self.dl_dir.mkdir(parents=True, exist_ok=True)
        target_url = f"https://aistudio.google.com/generate-speech?model={self.model}"
        self._we_launched = False
        self._we_created_page = False
        self._active_port = self.debug_port

        reusing_existing_chrome = False
        pages_before: list[dict[str, Any]] = []

        if _cdp_alive(self.debug_port):
            if _is_profile_cdp_running(self.profile_dir, self.debug_port):
                reusing_existing_chrome = True
                pages_before = _cdp_list_pages(self.debug_port)
                self.log(
                    f"  [aistudio-web] 复用已运行的本机专用 Chrome (port={self.debug_port}, 现有标签页={len(pages_before)})，"
                    f"将新开独立标签页互不干扰"
                )
            else:
                alt_port = _find_free_port(self.debug_port + 1)
                self.log(
                    f"  [aistudio-web] 端口 {self.debug_port} 已被其他浏览器/程序占用，"
                    f"自动切换空闲端口 {alt_port} 冷启动专用 Chrome..."
                )
                self._active_port = alt_port
        elif _port_in_use(self.debug_port):
            alt_port = _find_free_port(self.debug_port + 1)
            self.log(
                f"  [aistudio-web] 端口 {self.debug_port} 被非 Chrome 进程占用，"
                f"自动切换空闲端口 {alt_port} 冷启动专用 Chrome..."
            )
            self._active_port = alt_port

        if reusing_existing_chrome:
            # macOS 上用户点红叉关闭全部窗口后，Chrome 主进程仍在监听 CDP 但 /json/list=[]，
            # 直接 connect_over_cdp 会抛 Browser context management is not supported；
            # 先通过单例 IPC 温和唤起一个新窗口加载目标页，不杀原进程。
            if not pages_before:
                self.log(
                    f"  [aistudio-web] 检测到已运行 Chrome 处于无窗口后台态，正在唤起新标签窗口..."
                )
                subprocess.Popen(
                    [
                        self.chrome_bin,
                        f"--user-data-dir={self.profile_dir}",
                        f"--remote-debugging-port={self._active_port}",
                        "--no-first-run",
                        "--no-default-browser-check",
                        target_url,
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                for _ in range(30):
                    if _cdp_list_pages(self._active_port):
                        break
                    time.sleep(0.5)
                else:
                    raise AIStudioWebUnavailable(
                        f"已运行 Chrome 处于无窗空壳态且无法唤起新标签页（port={self._active_port}）"
                    )
        else:
            self._we_launched = True
            self.log(f"  [aistudio-web] 冷启动本机独立配置 Chrome (port={self._active_port})...")
            self._proc = subprocess.Popen(
                [
                    self.chrome_bin,
                    f"--user-data-dir={self.profile_dir}",
                    f"--remote-debugging-port={self._active_port}",
                    "--no-first-run",
                    "--no-default-browser-check",
                    target_url,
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
                raise AIStudioWebUnavailable(f"专用 Chrome 启动超时（port {self._active_port} 未就绪）")

        try:
            self._pw = sync_playwright().start()
            self._browser = self._pw.chromium.connect_over_cdp(f"http://127.0.0.1:{self._active_port}")
            ctx = self._browser.contexts[0] if self._browser.contexts else self._browser.new_context()

            if reusing_existing_chrome and pages_before:
                # 已有活动窗口时，强制新建专属标签页，绝不碰/不跳转用户正在使用的任何其他标签页
                page = ctx.new_page()
                self._we_created_page = True
                _goto_with_retry(page, target_url, attempts=3, timeout_ms=30000)
            else:
                # 自己刚冷启动或刚从无窗空壳态唤起的页面：优先使用刚刚打开的 AI Studio 页面
                page = None
                for _ in range(16):
                    for pg in ctx.pages:
                        if "aistudio.google.com" in pg.url or "accounts.google.com" in pg.url:
                            page = pg
                            break
                    if page:
                        break
                    time.sleep(0.4)
                if page is None:
                    page = ctx.new_page()
                    _goto_with_retry(page, target_url, attempts=3, timeout_ms=30000)
                elif f"model={self.model}" not in page.url and "accounts.google.com" not in page.url:
                    _goto_with_retry(page, target_url, attempts=3, timeout_ms=30000)
                self._we_created_page = True

            try:
                page.wait_for_load_state("domcontentloaded", timeout=25000)
            except Exception:
                _goto_with_retry(page, target_url, attempts=2, timeout_ms=30000)
            _dismiss_overlays(page)
            page.wait_for_timeout(800)

            cur_url = page.url
            cur_title = page.title()
            body_text = page.locator("body").inner_text()
            if "accounts.google.com" in cur_url or "Sign in" in cur_title:
                raise AIStudioWebUnavailable("AI Studio 登录态已失效，需要手动在专用 Chrome 重新登录一次")
            if re.search(r"(verify you are human|captcha|unusual traffic|403|permission denied)", body_text, re.I):
                raise AIStudioWebUnavailable("页面出现人机验证或访问拦截，停止网页合成")

            # 通过 Chrome 官方 CDP 设置下载目录并监听下载完成事件（回退通道免死等）
            self._dl_events.clear()
            browser_cdp = self._browser.new_browser_cdp_session()
            browser_cdp.on("Browser.downloadWillBegin", self._on_download_will_begin)
            browser_cdp.on("Browser.downloadProgress", self._on_download_progress)
            browser_cdp.send(
                "Browser.setDownloadBehavior",
                {
                    "behavior": "allow",
                    "downloadPath": str(self.dl_dir),
                    "eventsEnabled": True,
                },
            )
            self._browser_cdp = browser_cdp

            # 轮询等待 Create new dialog 或 Speech block text 先出现者；首载代理卡顿时自动重载一次
            try:
                _wait_editor_ready(page, timeout_ms=22000)
            except Exception:
                self.log("  [aistudio-web] 编辑器首载超时，自动刷新页面重试 1 次...")
                _goto_with_retry(page, target_url, attempts=2, timeout_ms=30000)
                _dismiss_overlays(page)
                _wait_editor_ready(page, timeout_ms=22000)
            self._page = page
            self._current_voices.clear()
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
        # 复用外部 Chrome 时，仅关闭本次新建的专属标签页，绝不触碰用户其他标签页与浏览器进程
        if not self._we_launched and self._we_created_page and self._page is not None:
            try:
                if not self._page.is_closed():
                    self._page.close()
            except Exception:
                pass
        try:
            if self._browser_cdp is not None:
                self._browser_cdp.detach()
        except Exception:
            pass
        self._browser_cdp = None
        try:
            if self._pw is not None:
                self._pw.stop()
        except Exception:
            pass
        self._pw = None
        self._browser = None
        self._page = None
        self._we_created_page = False
        self._dl_events.clear()
        self._close_launched_chrome()

    def _select_speaker_voice(self, speaker_idx: int, voice_name: str) -> None:
        """为指定 Speaker 选音色，兼容 2026-12 AI Studio 两级 Speaker settings -> VOICE 展开库。"""
        page = self._page
        assert page is not None
        speaker_btns = page.get_by_role("button", name=re.compile(r"^Speaker \d"))
        btn = speaker_btns.nth(speaker_idx)
        btn.wait_for(state="visible", timeout=10000)
        cur_label = btn.inner_text().strip()
        if _voice_matches_label(voice_name, cur_label):
            self._current_voices[speaker_idx] = voice_name
            return

        search_selector = (
            "input[aria-label='Search voices'], input[placeholder*='Search'], "
            "input[aria-label*='Search'], input[type='search']"
        )

        last_err: Exception | None = None
        for attempt in range(2):
            _dismiss_overlays(page)
            btn.scroll_into_view_if_needed(timeout=8000)
            btn.click(timeout=8000)
            ov = page.locator(".cdk-overlay-container")
            try:
                search_box = ov.locator(search_selector).first
                if _wait_visible(search_box, 6000):
                    # 2026-12 新版 UI：点击预览态 Search voices 后会切换到展开态 VOICE 库（Search 2,000+ voices），
                    # 必须先点击触发切换、等输入框稳定后再写入目标音色名并校验 input_value()
                    search_box.click()
                    page.wait_for_timeout(750)
                    search_box = ov.locator(search_selector).first
                    if not _wait_visible(search_box, 3000):
                        search_box = page.locator(search_selector).first
                    search_box.click()
                    search_box.fill("")
                    search_box.type(voice_name, delay=30)
                    page.wait_for_timeout(450)
                    try:
                        if search_box.input_value().strip().lower() != voice_name.strip().lower():
                            search_box.fill(voice_name)
                            search_box.dispatch_event("input")
                            page.wait_for_timeout(450)
                    except Exception:
                        pass
                    try:
                        ov.get_by_text("Searching...").first.wait_for(state="hidden", timeout=12000)
                    except Exception:
                        pass
                    page.wait_for_timeout(500)

                scope = ov if ov.locator(".cdk-overlay-pane:visible").count() > 0 else page
                exact_btn = scope.get_by_role(
                    "button", name=re.compile(rf"^\s*{re.escape(voice_name)}\s*$", re.I)
                ).first
                exact_txt = scope.get_by_text(re.compile(rf"^\s*{re.escape(voice_name)}\s*$", re.I)).first
                fallback_txt = scope.get_by_text(re.compile(rf"^\s*{re.escape(voice_name)}\b", re.I)).first

                if _wait_visible(exact_btn, 2500):
                    opt = exact_btn
                elif _wait_visible(exact_txt, 3500):
                    opt = exact_txt
                else:
                    fallback_txt.wait_for(state="visible", timeout=12000)
                    opt = fallback_txt
                opt.scroll_into_view_if_needed(timeout=8000)
                opt.click(timeout=8000)
                page.wait_for_timeout(450)

                # 关闭 Speaker settings 抽屉（2026-12 新版选中音色后抽屉可能停留在展开态）
                _dismiss_overlays(page)
                page.mouse.move(10, 10)
                page.wait_for_timeout(250)

                after_label = btn.inner_text().strip()
                if _voice_matches_label(voice_name, after_label):
                    self._current_voices[speaker_idx] = voice_name
                    return
                last_err = RuntimeError(
                    f"点击音色 {voice_name!r} 后 Speaker {speaker_idx+1} 仍为 {after_label!r}"
                )
            except Exception as e:
                last_err = e
                _dismiss_overlays(page)
                if attempt == 0:
                    page.wait_for_timeout(400)
                    continue
                raise

        if last_err is not None:
            raise last_err

    def _set_block_style(self, block_idx: int, style_text: str) -> bool:
        """设置单块 Style；2026-12 新版页面若移除了块级 Style 按钮则静默兼容跳过。"""
        page = self._page
        assert page is not None
        target = (style_text or "").strip()
        style_btns = page.get_by_role("button", name="Style")
        btn_count = style_btns.count()
        if btn_count == 0:
            if not self._warned_no_block_style:
                self._warned_no_block_style = True
                self.log("  [aistudio-web] 提示：当前 AI Studio 页面无独立块级 Style 按钮，将使用默认自然风格合成")
            return False
        if btn_count <= block_idx:
            self.log(f"  [aistudio-web] 警告：未找到第 {block_idx} 块 Style 按钮（当前共 {btn_count} 个）")
            return False

        btn = style_btns.nth(block_idx)
        btn.scroll_into_view_if_needed()
        btn.click()

        ta = page.locator(
            ".cdk-overlay-container textarea, .cdk-overlay-container input:not([type='hidden'])"
        ).first
        ok = False
        try:
            ta.wait_for(state="visible", timeout=2500)
            cur = ta.input_value().strip()
            if cur != target:
                ta.click()
                ta.fill(target)
                page.wait_for_timeout(120)
            readback = ta.input_value().strip()
            if readback != target:
                ta.click()
                page.keyboard.press("Meta+a")
                page.keyboard.press("Backspace")
                if target:
                    ta.fill(target)
                page.wait_for_timeout(150)
                readback = ta.input_value().strip()
            ok = readback == target
            if not ok:
                self.log(
                    f"  [aistudio-web] 警告：第 {block_idx} 块 Style 回读不一致"
                    f"（期望={target[:40]!r}，实际={readback[:40]!r}）"
                )
        except Exception as e:
            self.log(f"  [aistudio-web] 警告：第 {block_idx} 块 Style 弹窗操作失败: {type(e).__name__}")
        finally:
            try:
                page.keyboard.press("Escape")
                ta.wait_for(state="hidden", timeout=1200)
            except Exception:
                page.wait_for_timeout(150)
            page.mouse.move(10, 10)
        return ok

    def _set_filler_words(self, enabled: bool) -> bool:
        """切换右侧 Filler words 开关（仅双人模式下可见），并回读校验状态。"""
        page = self._page
        assert page is not None
        candidates = [
            page.get_by_role("switch", name=re.compile(r"filler\s*words", re.I)).first,
            page.get_by_role("checkbox", name=re.compile(r"filler\s*words", re.I)).first,
            page.locator(
                "mat-slide-toggle:has-text('Filler words') button[role='switch'], "
                "mat-slide-toggle:has-text('Filler words') input[type='checkbox']"
            ).first,
        ]
        ctrl = None
        for loc in candidates:
            if _wait_visible(loc, 800):
                ctrl = loc
                break

        if ctrl is None:
            self.log("  [aistudio-web] 当前页面未显示 Filler words 开关，跳过设置")
            return False

        def _read_checked() -> bool | None:
            try:
                aria = ctrl.get_attribute("aria-checked")
                if aria in ("true", "false"):
                    return aria == "true"
                return bool(ctrl.is_checked())
            except Exception:
                return None

        cur = _read_checked()
        if cur is enabled:
            return True

        try:
            ctrl.scroll_into_view_if_needed()
            ctrl.click()
            page.wait_for_timeout(180)
            after = _read_checked()
            if after is not enabled:
                self.log(
                    f"  [aistudio-web] 警告：Filler words 开关回读不一致（期望={enabled}，实际={after}）"
                )
                return False
            return True
        except Exception as e:
            self.log(f"  [aistudio-web] 警告：切换 Filler words 失败: {type(e).__name__}")
            return False

    def _pause_if_playing(self) -> None:
        page = self._page
        assert page is not None
        play_btn = page.get_by_role("button", name="Play").first
        pause_btn = page.get_by_role("button", name="Pause").first
        try:
            if not _is_visible_now(play_btn) and _wait_visible(pause_btn, 250):
                pause_btn.click(timeout=1200)
                page.wait_for_timeout(150)
        except Exception:
            pass

    def _find_new_wav(self, before_set: set[str], preferred_name: str = "") -> Path | None:
        if preferred_name:
            cand = self.dl_dir / preferred_name
            if cand.exists() and not cand.name.endswith(".crdownload") and cand.stat().st_size >= 1000:
                return cand
        candidates = [
            p for p in self.dl_dir.glob("*.wav")
            if p.name not in before_set and not p.name.endswith(".crdownload")
        ]
        if not candidates:
            return None
        candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        return candidates[0]

    def _wait_download_via_cdp(
        self,
        before_set: set[str],
        before_guids: set[str],
        timeout_sec: float = 35.0,
    ) -> Path:
        """优先通过 CDP Browser.downloadProgress 事件确认下载完成，超时再退回磁盘稳定轮询。"""
        page = self._page
        assert page is not None
        deadline = time.time() + timeout_sec
        while time.time() < deadline:
            for guid, info in list(self._dl_events.items()):
                if guid in before_guids:
                    continue
                state = info.get("state")
                if state == "canceled":
                    raise RuntimeError("CDP 下载被取消")
                if state == "completed":
                    fp = info.get("filePath")
                    if fp:
                        p = Path(fp)
                        if p.exists() and p.stat().st_size >= 1000:
                            return p
                    pref = str(info.get("suggestedFilename") or "")
                    for _ in range(15):
                        found = self._find_new_wav(before_set, preferred_name=pref)
                        if found is not None and found.stat().st_size >= 1000:
                            return found
                        page.wait_for_timeout(100)
                    raise RuntimeError(f"CDP 报告下载完成，但未在 {self.dl_dir} 找到有效 WAV")
            page.wait_for_timeout(100)

        # 保底：某些 Chrome 版本未派发 downloadProgress 时退回磁盘稳定轮询
        return self._wait_new_stable_wav(before_set, timeout_sec=10.0)

    def _wait_new_stable_wav(self, before_set: set[str], timeout_sec: float = 35.0) -> Path:
        deadline = time.time() + timeout_sec
        found: Path | None = None
        while time.time() < deadline:
            cand = self._find_new_wav(before_set)
            if cand is not None:
                found = cand
                break
            time.sleep(0.25)
        if found is None:
            raise RuntimeError(f"下载超时：未在 {self.dl_dir} 发现新 WAV")

        s1 = found.stat().st_size
        time.sleep(1.0)
        s2 = found.stat().st_size
        if s1 != s2 or s2 < 1000:
            time.sleep(2.0)
            s3 = found.stat().st_size
            if s2 != s3 or s3 < 1000:
                raise RuntimeError(f"下载文件大小未稳定或异常: {s1} -> {s2} -> {s3}")
        return found

    def _sync_block_count(self, target_count: int) -> None:
        page = self._page
        assert page is not None
        tb_loc = page.get_by_role("textbox", name="Speech block text")
        cur_count = tb_loc.count()

        # 若块数过多且差距很大，直接重新进入更干净
        if cur_count > target_count + 4:
            target_url = f"https://aistudio.google.com/generate-speech?model={self.model}"
            page.goto(target_url, wait_until="domcontentloaded", timeout=25000)
            _wait_editor_ready(page, timeout_ms=16000)
            self._current_voices.clear()
            cur_count = tb_loc.count()

        while cur_count > target_count:
            close_btns = page.locator(
                "ms-speech-block button[aria-label='Delete speech block'], "
                "ms-speech-block button[aria-label*='Delete'], "
                "ms-speech-block button[aria-label*='Remove'], "
                "ms-speech-block button:has(span:text-is('close'))"
            )
            if close_btns.count() == 0:
                close_btns = page.locator(
                    "button[aria-label='Delete speech block'], "
                    "button[aria-label*='Remove speech'], button[aria-label*='Delete speech']"
                )
            if close_btns.count() == 0:
                break
            close_btns.last.click(force=True)
            page.wait_for_timeout(200)
            new_count = tb_loc.count()
            if new_count == cur_count:
                break
            cur_count = new_count

        while cur_count < target_count:
            add_btn = page.get_by_role("button", name="Add speech block")
            add_btn.scroll_into_view_if_needed(timeout=8000)
            add_btn.click(timeout=8000)
            page.wait_for_timeout(200)
            new_count = tb_loc.count()
            if new_count == cur_count:
                break
            cur_count = new_count

    def synthesize_block(
        self,
        turns: Sequence[tuple[str, str] | tuple[str, str, str | None]],
        voice_main: str,
        voice_cohost: str,
        out_wav: Path,
        style_main: str = "",
        style_cohost: str = "",
        filler_words: bool | None = None,
    ) -> bool:
        """将一个章节的单人或多轮双人对话整块生成并无损写入 out_wav。

        - turns 支持 2 元组 `(role, text)` 或 3 元组 `(role, text, style)`；
        - style 为空时也会主动打开弹窗清空旧值并回读，防止页面复用残留；
        - filler_words 为 None 时不改页面开关，True=开(CONVERSATIONAL)，False=关(VERBATIM)。
        """
        page = self._page
        if page is None:
            return False

        norm_turns, style_conflict = _normalize_styled_turns(
            turns, style_main=style_main, style_cohost=style_cohost
        )
        if not norm_turns:
            return False
        if style_conflict:
            self.log("  [aistudio-web] 提示：双人块中存在相邻同角色不同 Style，已按交替槽位合并并保留首轮 Style")

        # 确定 Speaker 1（偶数块）与 Speaker 2（奇数块）对应的音色
        first_role = norm_turns[0][0]
        uniq_roles = {r for r, _, _ in norm_turns}
        spk1_voice = voice_cohost if first_role == "cohost" else voice_main
        if len(uniq_roles) == 1:
            spk2_voice = spk1_voice
        else:
            spk2_voice = voice_main if first_role == "cohost" else voice_cohost

        for attempt in range(2):
            ok = self._synthesize_block_once(
                norm_turns=norm_turns,
                spk1_voice=spk1_voice,
                spk2_voice=spk2_voice,
                out_wav=out_wav,
                filler_words=filler_words,
            )
            if ok:
                return True
            if attempt == 0:
                self.log("  [aistudio-web] 单块首次合成未成功，自动重载编辑器重试 1 次...")
                try:
                    _dismiss_overlays(page)
                    target_url = f"https://aistudio.google.com/generate-speech?model={self.model}"
                    _goto_with_retry(page, target_url, attempts=2, timeout_ms=30000)
                    _dismiss_overlays(page)
                    _wait_editor_ready(page, timeout_ms=22000)
                    self._current_voices.clear()
                except Exception:
                    pass
        return False

    def _synthesize_block_once(
        self,
        norm_turns: list[tuple[str, str, str]],
        spk1_voice: str,
        spk2_voice: str,
        out_wav: Path,
        filler_words: bool | None = None,
    ) -> bool:
        page = self._page
        if page is None:
            return False
        try:
            self._sync_block_count(len(norm_turns))

            # AI Studio 的第 0/2/4... 块共享 Speaker 1 音色，第 1/3/5... 块共享 Speaker 2 音色
            self._select_speaker_voice(0, spk1_voice)
            if len(norm_turns) >= 2:
                self._select_speaker_voice(1, spk2_voice)

            if filler_words is not None:
                self._set_filler_words(bool(filler_words))

            tb_loc = page.get_by_role("textbox", name="Speech block text")
            page.mouse.move(10, 10)
            for idx, (_, text, block_style) in enumerate(norm_turns):
                self._set_block_style(idx, block_style)
                tb = tb_loc.nth(idx)
                tb.scroll_into_view_if_needed()
                tb.click(force=True)
                tb.fill(text)

            # 聚焦最后一个输入框，挂响应监听并按 Meta+Enter 生成
            last_tb = tb_loc.nth(len(norm_turns) - 1)
            last_tb.click(force=True)
            with page.expect_response(
                lambda r: "MakerSuiteService/GenerateContent" in r.url and r.request.method == "POST",
                timeout=180000,
            ) as resp_info:
                page.keyboard.press("Meta+Enter")

            resp = resp_info.value
            if resp.status != 200:
                self.log(f"  [aistudio-web] RPC 返回 HTTP {resp.status}，停止网页通道并回退")
                return False

            # 等待流式响应体彻底传输结束（防长章节截断尾部）
            try:
                resp.finished()
            except Exception:
                pass

            # 优先路径：直接从 GenerateContent 响应树无损提取全部 audio/l16 PCM 并补 44B WAV 头
            direct_wav: bytes | None = None
            try:
                raw_body = resp.body().decode("utf-8", errors="replace")
                direct_wav = extract_wav_from_generate_content_response(raw_body)
            except Exception as e:
                self.log(f"  [aistudio-web] 响应体直取失败({type(e).__name__})，回退 Download 下载")

            if direct_wav is not None and len(direct_wav) >= 1000:
                self._pause_if_playing()
                out_wav.parent.mkdir(parents=True, exist_ok=True)
                tmp_out = out_wav.with_name(f".{out_wav.name}.tmp")
                tmp_out.write_bytes(direct_wav)
                os.replace(tmp_out, out_wav)
                return out_wav.exists() and out_wav.stat().st_size >= 1000

            # 回退路径：检查限流/验证提示后点击 Download，并用 CDP downloadProgress 事件等待
            body_txt = page.locator("body").inner_text()
            if re.search(
                r"(too many requests|quota exceeded|resource exhausted|captcha|verify you are human)",
                body_txt,
                re.I,
            ):
                self.log("  [aistudio-web] 页面出现限流或验证提示，停止网页通道并回退")
                return False

            self.log("  [aistudio-web] 响应体未检出有效 audio/l16 分片，回退 CDP Download 下载")
            self._pause_if_playing()

            before_set = {p.name for p in self.dl_dir.glob("*.wav")}
            before_guids = set(self._dl_events.keys())

            dl_btn = page.get_by_role("button", name="Download").first
            dl_btn.wait_for(state="visible", timeout=15000)
            dl_btn.click()

            raw_wav = self._wait_download_via_cdp(before_set, before_guids, timeout_sec=35.0)
            out_wav.parent.mkdir(parents=True, exist_ok=True)
            if out_wav.exists():
                out_wav.unlink()
            shutil.move(str(raw_wav), str(out_wav))
            return out_wav.exists() and out_wav.stat().st_size >= 1000
        except Exception as e:
            self.log(f"  [aistudio-web] 合成异常: {type(e).__name__}: {str(e)[:260]}")
            return False


def cleanup_dl_dir(dl_dir: Path) -> None:
    if not dl_dir.exists():
        return
    for p in dl_dir.glob("*.wav"):
        try:
            p.unlink()
        except Exception:
            pass
