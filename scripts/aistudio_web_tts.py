#!/usr/bin/env python3
"""《打瞌睡早报》Google AI Studio 网页端免费自动配音模块（本机独立 Chrome CDP）。

设计原则与安全红线：
1. 使用本机真实 `/Applications/Google Chrome.app` + 独立配置目录 `~/.config/daily-podcast/chrome-profile`
   （端口默认 9333），绝不触碰用户日常上网的 Chrome 配置，也绝不使用无头模式、不伪装 UA、不加载任何反检测插件；
2. 首次登录由用户在可见窗口内亲自完成，后续冷启动自动沿用登录态；若遇到未登录、人机验证或 403/429，
   立即停止并回报不可用（绝不绕过），交由上层脚本安全退回官方免费 API；
3. 通过 Chrome 官方 CDP `Browser.setDownloadBehavior` 将生成的 WAV 免弹窗落盘至 `.state/aistudio_dl/`，
   等待流式响应完整结束（`resp.finished()`）后再点击下载，并以新文件大小连续 3 秒稳定作为完成判据；
4. 若本次启动前 9333 未运行，则由本模块自动拉起、整期合成完毕后自动仅关闭该独立 Chrome 进程，不在桌面留残窗。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
import urllib.request
from pathlib import Path
from typing import Callable

DEFAULT_CHROME_BIN = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
DEFAULT_PROFILE_DIR = Path.home() / ".config" / "daily-podcast" / "chrome-profile"
DEFAULT_DEBUG_PORT = 9333


class AIStudioWebUnavailable(RuntimeError):
    """网页通道当前不可用（环境缺失、未登录、遇验证或非 200），应安全回退 API。"""


def _cdp_alive(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=1.5) as r:
            return r.status == 200
    except Exception:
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
        self._pw = None
        self._browser = None
        self._page = None
        self._current_voices: dict[int, str] = {}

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

        if _cdp_alive(self.debug_port):
            self._we_launched = False
            self.log(f"  [aistudio-web] 复用已运行的本机专用 Chrome (port={self.debug_port})")
        else:
            self._we_launched = True
            self.log(f"  [aistudio-web] 冷启动本机独立配置 Chrome (port={self.debug_port})...")
            self._proc = subprocess.Popen(
                [
                    self.chrome_bin,
                    f"--user-data-dir={self.profile_dir}",
                    f"--remote-debugging-port={self.debug_port}",
                    "--no-first-run",
                    "--no-default-browser-check",
                    target_url,
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            for _ in range(36):
                if _cdp_alive(self.debug_port):
                    break
                time.sleep(0.5)
            else:
                self._close_launched_chrome()
                raise AIStudioWebUnavailable(f"专用 Chrome 启动超时（port {self.debug_port} 未就绪）")

        try:
            self._pw = sync_playwright().start()
            self._browser = self._pw.chromium.connect_over_cdp(f"http://127.0.0.1:{self.debug_port}")

            # 寻找已打开的 AI Studio 页面，或新建一页导航过去
            page = None
            for _ in range(16):
                for ctx in self._browser.contexts:
                    for pg in ctx.pages:
                        if "aistudio.google.com" in pg.url or "accounts.google.com" in pg.url:
                            page = pg
                            break
                    if page:
                        break
                if page:
                    break
                time.sleep(0.4)

            if page is None:
                ctx = self._browser.contexts[0] if self._browser.contexts else self._browser.new_context()
                page = ctx.new_page()
                page.goto(target_url, wait_until="domcontentloaded", timeout=30000)
            elif f"model={self.model}" not in page.url and "accounts.google.com" not in page.url:
                page.goto(target_url, wait_until="domcontentloaded", timeout=30000)

            page.wait_for_load_state("domcontentloaded", timeout=25000)
            page.wait_for_timeout(3500)

            cur_url = page.url
            cur_title = page.title()
            body_text = page.locator("body").inner_text()
            if "accounts.google.com" in cur_url or "Sign in" in cur_title:
                raise AIStudioWebUnavailable("AI Studio 登录态已失效，需要手动在专用 Chrome 重新登录一次")
            if re.search(r"(verify you are human|captcha|unusual traffic|403|permission denied)", body_text, re.I):
                raise AIStudioWebUnavailable("页面出现人机验证或访问拦截，停止网页合成并回退")

            # 通过 Chrome 官方 CDP 设置下载目录（免弹窗直落盘）
            browser_cdp = self._browser.new_browser_cdp_session()
            browser_cdp.send(
                "Browser.setDownloadBehavior",
                {
                    "behavior": "allow",
                    "downloadPath": str(self.dl_dir),
                    "eventsEnabled": True,
                },
            )

            # 若停留在欢迎卡片页，点击 Create new dialog 进入语音块编辑区
            create_btn = page.get_by_text("Create new dialog").first
            try:
                if create_btn.is_visible(timeout=2500):
                    create_btn.click()
                    page.get_by_role("textbox", name="Speech block text").first.wait_for(
                        state="visible", timeout=12000
                    )
                    page.wait_for_timeout(500)
            except Exception:
                pass

            # 确认编辑区就绪
            page.get_by_role("textbox", name="Speech block text").first.wait_for(
                state="visible", timeout=15000
            )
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
        try:
            if self._pw is not None:
                self._pw.stop()
        except Exception:
            pass
        self._pw = None
        self._browser = None
        self._page = None
        self._close_launched_chrome()

    def _select_speaker_voice(self, speaker_idx: int, voice_name: str) -> None:
        page = self._page
        assert page is not None
        speaker_btns = page.get_by_role("button", name=re.compile(r"^Speaker \d"))
        btn = speaker_btns.nth(speaker_idx)
        btn.wait_for(state="visible", timeout=10000)
        cur_label = btn.inner_text().strip()
        if voice_name.lower() in cur_label.lower():
            self._current_voices[speaker_idx] = voice_name
            return

        btn.click()
        page.wait_for_timeout(500)
        search_box = page.locator(
            "input[placeholder*='Search'], input[aria-label*='Search'], input[type='search']"
        ).last
        if search_box.is_visible(timeout=2500):
            search_box.fill(voice_name)
            page.wait_for_timeout(350)
            try:
                page.get_by_text("Searching...").wait_for(state="hidden", timeout=8000)
            except Exception:
                pass
            page.wait_for_timeout(350)

        opt = page.get_by_text(re.compile(rf"^\s*{re.escape(voice_name)}\b", re.I)).first
        opt.wait_for(state="visible", timeout=8000)
        opt.click()
        page.wait_for_timeout(500)
        try:
            if search_box.is_visible(timeout=400):
                page.keyboard.press("Escape")
                page.wait_for_timeout(250)
        except Exception:
            pass
        page.mouse.move(10, 10)
        page.wait_for_timeout(200)
        self._current_voices[speaker_idx] = voice_name

    def _pause_if_playing(self) -> None:
        page = self._page
        assert page is not None
        play_btn = page.get_by_role("button", name="Play").first
        pause_btn = page.get_by_role("button", name="Pause").first
        try:
            if not play_btn.is_visible(timeout=300) and pause_btn.is_visible(timeout=300):
                pause_btn.click(timeout=1500)
                page.wait_for_timeout(300)
        except Exception:
            pass

    def _wait_new_stable_wav(self, before_set: set[str], timeout_sec: float = 35.0) -> Path:
        deadline = time.time() + timeout_sec
        found: Path | None = None
        while time.time() < deadline:
            candidates = [
                p for p in self.dl_dir.glob("*.wav")
                if p.name not in before_set and not p.name.endswith(".crdownload")
            ]
            if candidates:
                candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
                found = candidates[0]
                break
            time.sleep(0.4)
        if found is None:
            raise RuntimeError(f"下载超时：未在 {self.dl_dir} 发现新 WAV")

        s1 = found.stat().st_size
        time.sleep(3.0)
        s2 = found.stat().st_size
        if s1 != s2 or s2 < 1000:
            time.sleep(3.0)
            s3 = found.stat().st_size
            if s2 != s3 or s3 < 1000:
                raise RuntimeError(f"下载文件大小未稳定或异常: {s1} -> {s2} -> {s3}")
        return found

    def _sync_block_count(self, target_count: int) -> None:
        page = self._page
        assert page is not None
        tb_loc = page.get_by_role("textbox", name="Speech block text")
        cur_count = tb_loc.count()

        # 若块数过多且差距很大，直接点击顶部 New chat / 重新进入更干净
        if cur_count > target_count + 4:
            target_url = f"https://aistudio.google.com/generate-speech?model={self.model}"
            page.goto(target_url, wait_until="domcontentloaded", timeout=25000)
            page.wait_for_timeout(2000)
            create_btn = page.get_by_text("Create new dialog").first
            if create_btn.is_visible(timeout=3000):
                create_btn.click()
            tb_loc.first.wait_for(state="visible", timeout=10000)
            page.wait_for_timeout(400)
            self._current_voices.clear()
            cur_count = tb_loc.count()

        while cur_count > target_count:
            close_btns = page.locator(
                "button:has(span:text-is('close')), button[aria-label*='Remove'], button[aria-label*='Delete']"
            )
            if close_btns.count() == 0:
                break
            close_btns.last.click(force=True)
            page.wait_for_timeout(300)
            new_count = tb_loc.count()
            if new_count == cur_count:
                break
            cur_count = new_count

        while cur_count < target_count:
            add_btn = page.get_by_role("button", name="Add speech block")
            add_btn.scroll_into_view_if_needed()
            add_btn.click()
            page.wait_for_timeout(300)
            cur_count = tb_loc.count()

    def synthesize_block(
        self,
        turns: list[tuple[str, str]],
        voice_main: str,
        voice_cohost: str,
        out_wav: Path,
    ) -> bool:
        """将一个章节的单人或多轮双人对话整块生成并免弹窗下载到 out_wav。"""
        page = self._page
        if page is None:
            return False

        norm_turns = _merge_adjacent_turns(turns)
        if not norm_turns:
            return False

        # 确定 Speaker 1（偶数块）与 Speaker 2（奇数块）对应的音色
        first_role = norm_turns[0][0]
        spk1_voice = voice_cohost if first_role == "cohost" else voice_main
        spk2_voice = voice_main if first_role == "cohost" else voice_cohost

        try:
            self._sync_block_count(len(norm_turns))

            # AI Studio 的第 0/2/4... 块共享 Speaker 1 音色，第 1/3/5... 块共享 Speaker 2 音色
            self._select_speaker_voice(0, spk1_voice)
            if len(norm_turns) >= 2:
                self._select_speaker_voice(1, spk2_voice)

            tb_loc = page.get_by_role("textbox", name="Speech block text")
            page.mouse.move(10, 10)
            for idx, (_, text) in enumerate(norm_turns):
                tb = tb_loc.nth(idx)
                tb.scroll_into_view_if_needed()
                tb.click(force=True)
                tb.fill(text)

            before_set = {p.name for p in self.dl_dir.glob("*.wav")}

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

            # 等待流式响应体彻底传输结束（对 1-3 分钟长章节至关重要，防提前点下载截断尾部）
            try:
                resp.finished()
            except Exception:
                pass

            page.wait_for_timeout(2000)

            # 检查是否出现拦截/验证提示
            body_txt = page.locator("body").inner_text()
            if re.search(r"(too many requests|quota exceeded|resource exhausted|captcha|verify you are human)", body_txt, re.I):
                self.log("  [aistudio-web] 页面出现限流或验证提示，停止网页通道并回退")
                return False

            self._pause_if_playing()

            dl_btn = page.get_by_role("button", name="Download").first
            dl_btn.wait_for(state="visible", timeout=15000)
            dl_btn.click()

            raw_wav = self._wait_new_stable_wav(before_set, timeout_sec=35.0)
            if out_wav.exists():
                out_wav.unlink()
            shutil.move(str(raw_wav), str(out_wav))
            return out_wav.exists() and out_wav.stat().st_size >= 1000
        except Exception as e:
            self.log(f"  [aistudio-web] 合成异常: {type(e).__name__}: {str(e)[:120]}")
            return False


def cleanup_dl_dir(dl_dir: Path) -> None:
    if not dl_dir.exists():
        return
    for p in dl_dir.glob("*.wav"):
        try:
            p.unlink()
        except Exception:
            pass
