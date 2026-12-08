#!/usr/bin/env python3
"""《打瞌睡早报》精品音频合成、广播级配乐混音与 Apple Podcasts RSS / 网页构建脚本。

核心特性：
1. 混合精品模式：
   - 《每日快报》：干脆单人快节奏 + 明快晨间主题曲 + 2 秒新闻转场音效 Stinger；
   - 《好物专题》：原生单次多说话人双人对谈（主讲 + 听众嘴替）+ 温暖咖啡馆主题曲 + 柔和转场 Stinger；
   - 完全向下兼容不含章节标记的旧期纯文本稿件。
2. 零费用与防变声保护：
   - 环境变量优先读取密钥，默认强制 ALLOW_WTL_FALLBACK=false（严禁静默调用付费 API）；
   - 第一级：Google 官方免费 gemini-3.8-flash-tts（支持原生单次多说话人打包，按章节发 3–5 次请求严控 10 RPD）；
   - 第二级（仅显式允许时）：梧桐林网关（cost_first + 单日预算熔断）；
   - 第三级：免费无限 edge-tts（支持单人及双人轮次自然气口拼接）；
   - 整期声线一致保护：一旦免费 Gemini 中途遇限流不可用且无付费兜底，自动回滚整期统一用 Edge-TTS，绝不前半期换声线。
3. 广播级声景混音：
   - 支持 [COLD_OPEN] 开场钩子 → 主题片头曲 → 柔和可闻正文铺底（EQ 挖空人声 2.2kHz 核心区，不压死）
     → [SECTION: 标题] 章节切换自动插入 Stinger 转场桥（底乐平滑让路） → 结尾复盘轻托 → 片尾饱满回升淡出；
   - 统一 EBU R128 -16 LUFS 标准响度、44.1kHz 立体声 128kbps CBR MP3。
4. 原生章节跳转与元数据：
   - 使用 mutagen 写入规范 ID3v2.3 CHAP + CTOC 章节帧与嵌入封面图；
   - 自动在 feed.xml Show Notes 顶部注入 00:00 起始精确时间戳，在 index.html 生成一键跳章按钮；
   - 同日覆盖重做自动递增 revision 破除 Apple Podcasts 旧音频缓存。
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import datetime
import email.utils
import hashlib
import html
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import requests

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from channel_config import ChannelConfig, load_channel_config, resolve_repo_dir  # noqa: E402
from storage import AudioAsset, AudioStorage, create_audio_storage  # noqa: E402

try:
    from aistudio_web_tts import AIStudioWebSession, AIStudioWebUnavailable, cleanup_dl_dir  # noqa: E402
except Exception:
    AIStudioWebSession = None  # type: ignore[assignment]
    AIStudioWebUnavailable = RuntimeError  # type: ignore[assignment]
    cleanup_dl_dir = None  # type: ignore[assignment]

TZ_BJ = datetime.timezone(datetime.timedelta(hours=8))
LOCAL_KEY_FILE = Path.home() / ".config" / "daily-podcast" / "gemini_api_key"
LOCAL_WTL_ENV_FILE = Path.home() / ".config" / "daily-podcast" / "wutonglin.env"
LEGACY_CACHE_HASH_DB = Path.home() / ".cache" / "daily-podcast" / "built_hashes.json"

USER_AGENT = "daily-podcast-builder/3.0 (+https://github.com/keshuichong-moming/daily-podcast)"

SPEAKER_LINE_RE = re.compile(
    r"^\s*(老周|小夏|主讲|搭档|副主持|男|女|主播A|主播B|嘉宾|主持|A|B)\s*[：:]\s*(.+)$"
)
COLD_OPEN_RE = re.compile(r"^\s*(?:\[\s*COLD_OPEN\s*\]|【\s*(?:开场钩子|冷开场)\s*】)\s*$", re.IGNORECASE)
SECTION_RE = re.compile(
    r"^\s*(?:\[\s*SECTION\s*[:：]\s*(.+?)\s*\]|【\s*(?:章节|板块)\s*[:：]\s*(.+?)\s*】)\s*$",
    re.IGNORECASE,
)


@dataclass
class SpeechBlock:
    """单个待合成语音块（单人一段，或双人多轮打包为一块）。"""
    turns: list[tuple[str, str]]  # [(role: "main"|"cohost", text), ...]
    is_dialog: bool = False

    @property
    def char_count(self) -> int:
        return sum(len(t) for _, t in self.turns)


@dataclass
class EpisodeSection:
    """播客结构章节（冷开场或正文板块）。"""
    kind: str  # "cold_open" | "section" | "legacy"
    title: str
    blocks: list[SpeechBlock] = field(default_factory=list)
    is_dialog: bool = False


def log(msg: str) -> None:
    ts = datetime.datetime.now(TZ_BJ).strftime("%Y-%m-%d %H:%M:%S+08")
    print(f"[{ts}] {msg}", flush=True)


def find_binary(name: str) -> str:
    found = shutil.which(name)
    if found:
        return found
    for candidate in (
        Path.home() / ".local" / "bin" / name,
        Path("/opt/homebrew/bin") / name,
        Path("/usr/local/bin") / name,
        Path("/usr/bin") / name,
    ):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    raise RuntimeError(f"未找到可执行文件 {name}，请先安装 ffmpeg。")


def make_session() -> requests.Session:
    s = requests.Session()
    s.headers.update({"User-Agent": USER_AGENT})
    return s


def load_gemini_api_key() -> str:
    env_val = os.environ.get("GEMINI_API_KEY", "").strip()
    if env_val:
        return env_val
    if LOCAL_KEY_FILE.exists():
        return LOCAL_KEY_FILE.read_text(encoding="utf-8").strip()
    return ""


def load_wtl_config() -> tuple[str, str, float]:
    file_env: dict[str, str] = {}
    if LOCAL_WTL_ENV_FILE.exists():
        for raw in LOCAL_WTL_ENV_FILE.read_text(encoding="utf-8").splitlines():
            s = raw.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, v = s.split("=", 1)
            file_env[k.strip()] = v.strip().strip('"').strip("'")

    base_url = (
        os.environ.get("WTL_BASE_URL")
        or file_env.get("WTL_BASE_URL")
        or "https://hao.token6688.com"
    ).strip().rstrip("/")
    api_key = (
        os.environ.get("WTL_API_KEY")
        or os.environ.get("API_KEY")
        or file_env.get("WTL_API_KEY")
        or file_env.get("API_KEY")
        or ""
    ).strip()

    budget_raw = (
        os.environ.get("WTL_DAILY_BUDGET_RMB")
        or file_env.get("WTL_DAILY_BUDGET_RMB")
        or "3.0"
    ).strip()
    try:
        budget_rmb = max(0.0, float(budget_raw))
    except ValueError:
        budget_rmb = 3.0

    allow_raw = os.environ.get("ALLOW_WTL_FALLBACK", "false").strip().lower()
    if allow_raw not in ("1", "true", "yes", "on"):
        api_key = ""

    return base_url, api_key, budget_rmb


def load_state_db(state_path: Path) -> dict[str, dict[str, Any]]:
    raw_obj: dict[str, Any] = {}
    src = state_path if state_path.exists() else (LEGACY_CACHE_HASH_DB if LEGACY_CACHE_HASH_DB.exists() else None)
    if src:
        try:
            loaded = json.loads(src.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                raw_obj = loaded
        except Exception:
            raw_obj = {}

    normalized: dict[str, dict[str, Any]] = {}
    for stem, val in raw_obj.items():
        if isinstance(val, str):
            normalized[stem] = {"hash": val}
        elif isinstance(val, dict):
            normalized[stem] = dict(val)
    return normalized


def save_state_db(state_path: Path, db: dict[str, dict[str, Any]]) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    ordered = {k: db[k] for k in sorted(db.keys())}
    state_path.write_text(json.dumps(ordered, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def clean_spoken_fragment(raw: str) -> str:
    """清理偶发 Markdown / URL 残留，保留自然口语文本、合法 <tag> 标签与 |...| 叠声插话。"""
    text = raw.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"\[([^\]]+)\]\(https?://[^)]+\)", r"\1", text)
    text = re.sub(r"https?://[^\s<>|]+", "", text)
    text = re.sub(r"^\s*#{1,6}\s+", "", text, flags=re.M)
    text = re.sub(r"[`*_~]+", "", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _speaker_to_role(label: str) -> str:
    return "cohost" if label in ("小夏", "搭档", "副主持", "女", "主播B", "嘉宾", "B") else "main"


def _build_section_blocks(raw_body: str, max_chars: int = 1250) -> tuple[list[SpeechBlock], bool]:
    """将单个章节正文解析为语音合成块，自动识别双人对谈或单人口播。"""
    cleaned = clean_spoken_fragment(raw_body)
    if not cleaned:
        return [], False

    lines = [l.strip() for l in cleaned.splitlines() if l.strip()]
    tagged = [SPEAKER_LINE_RE.match(l) for l in lines]
    matched_count = sum(1 for m in tagged if m)
    roles_seen = {_speaker_to_role(m.group(1)) for m in tagged if m}
    is_dialog = matched_count >= 2 and len(roles_seen) >= 2

    if is_dialog:
        turns: list[tuple[str, str]] = []
        for l, m in zip(lines, tagged):
            if m:
                role = _speaker_to_role(m.group(1))
                content = m.group(2).strip()
                if not content:
                    continue
                if turns and turns[-1][0] == role and len(turns[-1][1]) + len(content) + 1 <= 450:
                    turns[-1] = (role, turns[-1][1] + " " + content)
                else:
                    turns.append((role, content))
            elif turns:
                turns[-1] = (turns[-1][0], turns[-1][1] + " " + l)
            else:
                turns.append(("main", l))

        # 按总字数打包多轮对话，尽量让整章一次多说话人请求合成完
        blocks: list[SpeechBlock] = []
        cur_turns: list[tuple[str, str]] = []
        cur_len = 0
        for role, content in turns:
            if cur_turns and cur_len + len(content) > max_chars:
                blocks.append(SpeechBlock(turns=cur_turns, is_dialog=len({r for r, _ in cur_turns}) >= 2))
                cur_turns = []
                cur_len = 0
            cur_turns.append((role, content))
            cur_len += len(content)
        if cur_turns:
            blocks.append(SpeechBlock(turns=cur_turns, is_dialog=len({r for r, _ in cur_turns}) >= 2))
        return blocks, True

    # 单人模式：顺便剥掉偶发单角色前缀，按自然段切块
    mono_lines = []
    for l, m in zip(lines, tagged):
        mono_lines.append(m.group(2).strip() if m else l)
    mono_text = "\n\n".join(mono_lines)

    chunks: list[str] = []
    buf = ""
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", mono_text) if p.strip()]
    for para in paragraphs:
        sentences = re.split(r"(?<=[。！？!?])", para) if len(para) > max_chars else [para]
        for s in sentences:
            s = s.strip()
            if not s:
                continue
            if len(buf) + len(s) + 1 <= max_chars:
                buf = f"{buf}\n{s}".strip() if buf else s
            else:
                if buf:
                    chunks.append(buf)
                while len(s) > max_chars:
                    chunks.append(s[:max_chars])
                    s = s[max_chars:]
                buf = s
    if buf:
        chunks.append(buf)
    return [SpeechBlock(turns=[("main", c)], is_dialog=False) for c in chunks], False


def parse_episode_structure(raw: str, max_chars: int = 1250) -> list[EpisodeSection]:
    """解析整期口播稿为结构化章节列表（支持 [COLD_OPEN] 与 [SECTION: 标题]，兼容无标记旧稿）。"""
    text = raw.replace("\r\n", "\n").replace("\r", "\n")
    lines = text.splitlines()

    has_markers = any(COLD_OPEN_RE.match(l) or SECTION_RE.match(l) for l in lines)
    if not has_markers:
        blocks, is_dialog = _build_section_blocks(text, max_chars=max_chars)
        if not blocks:
            return []
        return [EpisodeSection(kind="legacy", title="正文", blocks=blocks, is_dialog=is_dialog)]

    raw_sections: list[tuple[str, str, list[str]]] = []
    cur_kind = "section"
    cur_title = "开场"
    cur_lines: list[str] = []

    def _flush() -> None:
        nonlocal cur_lines
        body = "\n".join(cur_lines).strip()
        if body:
            raw_sections.append((cur_kind, cur_title, [body]))
        cur_lines = []

    for line in lines:
        if COLD_OPEN_RE.match(line):
            _flush()
            cur_kind = "cold_open"
            cur_title = "开场钩子"
            continue
        sm = SECTION_RE.match(line)
        if sm:
            _flush()
            cur_kind = "section"
            cur_title = (sm.group(1) or sm.group(2) or "章节").strip()
            continue
        cur_lines.append(line)
    _flush()

    sections: list[EpisodeSection] = []
    for kind, title, body_parts in raw_sections:
        blocks, is_dialog = _build_section_blocks("\n".join(body_parts), max_chars=max_chars)
        if blocks:
            sections.append(EpisodeSection(kind=kind, title=title, blocks=blocks, is_dialog=is_dialog))
    return sections


def _extract_gemini_audio_bytes(data: Any) -> bytes:
    found: list[dict[str, Any]] = []

    def walk(o: Any) -> None:
        if isinstance(o, dict):
            if "data" in o and isinstance(o["data"], str) and len(o["data"]) > 1000:
                found.append(o)
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)

    walk(data)
    if not found:
        return b""
    return base64.b64decode(found[0]["data"])


def _call_gemini_interactions(
    session: requests.Session,
    api_key: str,
    body: dict[str, Any],
    out_wav: Path,
    tag: str,
) -> bool:
    url = "https://generativelanguage.googleapis.com/v1beta/interactions"
    headers = {
        "x-goog-api-key": api_key,
        "Content-Type": "application/json",
    }
    for attempt in range(1, 4):
        try:
            resp = session.post(url, headers=headers, json=body, timeout=180)
            if resp.status_code != 200:
                log(f"  [{tag}] HTTP {resp.status_code} (attempt {attempt}/3)")
                if resp.status_code == 429:
                    time.sleep(30 + 15 * (attempt - 1))
                    continue
                if resp.status_code in (500, 502, 503, 504):
                    time.sleep(6 * attempt)
                    continue
                return False

            raw_audio = _extract_gemini_audio_bytes(resp.json())
            if len(raw_audio) < 1000:
                log(f"  [{tag}] 返回音频无效或过短 (attempt {attempt}/3)")
                time.sleep(6)
                continue
            out_wav.write_bytes(raw_audio)
            return True
        except requests.RequestException as e:
            log(f"  [{tag}] 网络异常 (attempt {attempt}/3): {type(e).__name__}")
            time.sleep(5 * attempt)
        except Exception as e:
            log(f"  [{tag}] 解析异常 (attempt {attempt}/3): {type(e).__name__}")
            time.sleep(5)
    return False


def gemini_tts_block(
    session: requests.Session,
    channel: ChannelConfig,
    block: SpeechBlock,
    api_key: str,
    out_wav: Path,
) -> bool:
    """第一级通道：Google 官方免费 Gemini 3.8 Flash TTS（单人单声线 / 双人原生单次多说话人）。"""
    if block.is_dialog and len(block.turns) >= 2:
        content_items: list[dict[str, Any]] = []
        for role, text in block.turns:
            speaker = "HostB" if role == "cohost" else "HostA"
            style = channel.tts.gemini_style_cohost if role == "cohost" else channel.tts.gemini_style
            content_items.append({
                "type": "text",
                "text": text,
                "annotations": [{
                    "type": "speech_metadata",
                    "speaker": speaker,
                    "style": style,
                }],
            })
        body = {
            "model": channel.tts.gemini_model,
            "input": [{"type": "user_input", "content": content_items}],
            "response_format": {"type": "audio"},
            "generation_config": {
                "speech_config": {
                    "speakers": [
                        {"speaker": "HostA", "voice": channel.tts.gemini_voice_main},
                        {"speaker": "HostB", "voice": channel.tts.gemini_voice_cohost},
                    ]
                }
            },
        }
        return _call_gemini_interactions(session, api_key, body, out_wav, "gemini-free-dialog")

    role, text = block.turns[0]
    if len(block.turns) > 1:
        text = "\n".join(t for _, t in block.turns)
    voice = channel.tts.gemini_voice_cohost if role == "cohost" else channel.tts.gemini_voice_main
    style = channel.tts.gemini_style_cohost if role == "cohost" else channel.tts.gemini_style
    body = {
        "model": channel.tts.gemini_model,
        "input": [{
            "type": "user_input",
            "content": [{
                "type": "text",
                "text": text,
                "annotations": [{"type": "speech_metadata", "style": style}],
            }],
        }],
        "response_format": {"type": "audio"},
        "generation_config": {"speech_config": [{"voice": voice}]},
    }
    return _call_gemini_interactions(session, api_key, body, out_wav, "gemini-free")


def _extract_wtl_status_and_final(tr: Any) -> tuple[str, bool]:
    if not isinstance(tr, dict):
        return "", False
    td = tr.get("data")
    status = tr.get("status")
    if not status and isinstance(td, dict):
        status = td.get("status")
    is_final = tr.get("is_final")
    if is_final is None and isinstance(td, dict):
        is_final = td.get("is_final")
    return str(status or "").lower(), bool(is_final is True)


def _extract_wtl_audio_url(tr: Any) -> str:
    if not isinstance(tr, dict):
        return ""
    for k in ("output_url", "result_url", "url", "audio_url"):
        v = tr.get(k)
        if isinstance(v, str) and v.startswith("http"):
            return v
    td = tr.get("data")
    if isinstance(td, dict):
        for k in ("output_url", "result_url", "url", "audio_url"):
            v = td.get(k)
            if isinstance(v, str) and v.startswith("http"):
                return v
    elif isinstance(td, list):
        for item in td:
            if isinstance(item, dict):
                for k in ("url", "output_url", "result_url", "audio_url"):
                    v = item.get(k)
                    if isinstance(v, str) and v.startswith("http"):
                        return v
    return ""


def _extract_wtl_cost_rmb(tr: Any) -> float:
    if not isinstance(tr, dict):
        return 0.0
    billing = tr.get("billing") if isinstance(tr.get("billing"), dict) else {}
    credits_val = billing.get("actual_cost_credits")
    if isinstance(credits_val, (int, float)):
        return max(0.0, float(credits_val))
    micro = tr.get("actual_cost_micro_usd")
    if micro is None:
        micro = billing.get("actual_cost_micro_usd")
    if isinstance(micro, (int, float)):
        return max(0.0, float(micro) / 1_000_000.0 * 7.2)
    return 0.0


def wtl_tts_chunk(
    session: requests.Session,
    channel: ChannelConfig,
    text: str,
    role: str,
    base_url: str,
    api_key: str,
    out_wav: Path,
) -> tuple[bool, float]:
    """第二级通道（仅显式允许时）：梧桐林 Gemini 3.8 Flash TTS（cost_first、不传 instructions）。"""
    if not api_key:
        return False, 0.0

    voice = channel.tts.gemini_voice_cohost if role == "cohost" else channel.tts.gemini_voice_main
    submit_body = {
        "model": channel.tts.gemini_model,
        "prompt": text.strip(),
        "params": {
            "voice": voice,
            "quality": "standard",
            "response_format": "wav",
        },
    }
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json; charset=utf-8",
        "Accept": "application/json",
        "X-Schedule-Strategy": "cost_first",
    }

    tid = ""
    for attempt in range(1, 4):
        try:
            resp = session.post(f"{base_url}/v1/media/generate", headers=headers, json=submit_body, timeout=60)
            if resp.status_code in (429, 500, 502, 503, 504):
                if attempt < 3:
                    time.sleep(3 * attempt)
                    continue
                return False, 0.0
            if resp.status_code != 200:
                return False, 0.0
            res = resp.json()
            data = res.get("data") if isinstance(res.get("data"), dict) else res
            tid = str((data.get("task_id") if isinstance(data, dict) else "") or res.get("task_id") or "").strip()
            if not tid:
                if attempt < 3:
                    time.sleep(3)
                    continue
                return False, 0.0
            break
        except Exception:
            if attempt < 3:
                time.sleep(3 * attempt)
                continue
            return False, 0.0

    poll_headers = {"Authorization": f"Bearer {api_key}", "Accept": "application/json"}
    t0 = time.time()
    audio_url = ""
    cost_rmb = 0.0
    consecutive_poll_err = 0

    while time.time() - t0 < 240:
        time.sleep(2.5)
        try:
            p = session.get(f"{base_url}/v1/tasks/{tid}", headers=poll_headers, timeout=30)
            if p.status_code in (429, 500, 502, 503, 504):
                consecutive_poll_err += 1
                if consecutive_poll_err <= 4:
                    time.sleep(2)
                    continue
                return False, cost_rmb
            if p.status_code != 200:
                return False, cost_rmb
            consecutive_poll_err = 0
            tr = p.json()
            status, is_final = _extract_wtl_status_and_final(tr)
            if status in ("completed", "succeeded") or (is_final and status not in ("failed", "cancelled")):
                audio_url = _extract_wtl_audio_url(tr)
                cost_rmb = _extract_wtl_cost_rmb(tr)
                break
            if status in ("failed", "cancelled"):
                return False, _extract_wtl_cost_rmb(tr)
        except Exception:
            consecutive_poll_err += 1
            if consecutive_poll_err > 5:
                return False, cost_rmb
            time.sleep(2)

    if not audio_url:
        return False, cost_rmb

    for attempt in range(1, 4):
        try:
            with session.get(audio_url, stream=True, timeout=120) as dl:
                dl.raise_for_status()
                with out_wav.open("wb") as f:
                    for chunk in dl.iter_content(chunk_size=65536):
                        if chunk:
                            f.write(chunk)
            if out_wav.exists() and out_wav.stat().st_size >= 1000:
                return True, cost_rmb
        except Exception:
            if attempt < 3:
                time.sleep(3 * attempt)
                continue
    return False, cost_rmb


async def _edge_tts_save(text: str, voice: str, out_mp3: Path) -> None:
    import socket
    import aiohttp
    import edge_tts

    connector = aiohttp.TCPConnector(family=socket.AF_INET)
    try:
        comm = edge_tts.Communicate(
            text,
            voice=voice,
            connector=connector,
            connect_timeout=20,
            receive_timeout=90,
        )
        await comm.save(str(out_mp3))
    finally:
        await connector.close()


_EDGE_TURN_CACHE_DIR = Path("/tmp/podcast_edge_turn_cache")


def _edge_turn_cache_path(voice: str, text: str) -> Path:
    key = hashlib.sha256(f"{voice}\n{text}".encode("utf-8")).hexdigest()[:24]
    return _EDGE_TURN_CACHE_DIR / f"{key}.wav"


def edge_tts_single(
    channel: ChannelConfig,
    ffmpeg_bin: str,
    text: str,
    role: str,
    out_wav: Path,
) -> tuple[bool, bool]:
    """返回 (ok, from_cache)。带 IPv4 强制连接器、6 次重试与 24h 本地句级缓存。"""
    voice = channel.tts.edge_voice_cohost if role == "cohost" else channel.tts.edge_voice_main
    cache_wav = _edge_turn_cache_path(voice, text)
    try:
        if cache_wav.exists() and cache_wav.stat().st_size >= 1000:
            age_sec = time.time() - cache_wav.stat().st_mtime
            if age_sec < 86400:
                shutil.copy2(cache_wav, out_wav)
                return True, True
    except Exception:
        pass

    tmp_mp3 = out_wav.with_suffix(".edge.mp3")
    backoffs = [2, 4, 6, 10, 15, 20]
    for attempt, wait_sec in enumerate(backoffs, start=1):
        try:
            asyncio.run(_edge_tts_save(text, voice, tmp_mp3))
            subprocess.run(
                [ffmpeg_bin, "-y", "-i", str(tmp_mp3), "-ar", "44100", "-ac", "2", "-c:a", "pcm_s16le", str(out_wav)],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            if out_wav.exists() and out_wav.stat().st_size >= 1000:
                try:
                    _EDGE_TURN_CACHE_DIR.mkdir(parents=True, exist_ok=True)
                    tmp_cache = cache_wav.with_suffix(".tmp.wav")
                    shutil.copy2(out_wav, tmp_cache)
                    tmp_cache.replace(cache_wav)
                except Exception:
                    pass
                return True, False
        except Exception as e:
            err_detail = str(e).strip().replace("\n", " ")[:90]
            log(f"  [edge-tts] 合成异常 (attempt {attempt}/{len(backoffs)}): {type(e).__name__} {err_detail}")
            time.sleep(wait_sec)
        finally:
            tmp_mp3.unlink(missing_ok=True)
    return False, False


def edge_tts_block(
    channel: ChannelConfig,
    ffmpeg_bin: str,
    block: SpeechBlock,
    tmp_dir: Path,
    block_id: str,
    out_wav: Path,
) -> bool:
    """第三级通道：免费无限 Edge-TTS，原生支持单人及双人自然气口拼接。"""
    if not block.is_dialog or len(block.turns) <= 1:
        role, text = block.turns[0]
        if len(block.turns) > 1:
            text = "\n".join(t for _, t in block.turns)
        ok, _ = edge_tts_single(channel, ffmpeg_bin, text, role, out_wav)
        return ok

    turn_wavs: list[Path] = []
    gap_wav = tmp_dir / f"turn_gap_{block_id}.wav"
    subprocess.run(
        [ffmpeg_bin, "-y", "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo", "-t", "0.18", "-c:a", "pcm_s16le", str(gap_wav)],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    for ti, (role, text) in enumerate(block.turns):
        tw = tmp_dir / f"edge_{block_id}_t{ti:02d}.wav"
        ok, from_cache = edge_tts_single(channel, ffmpeg_bin, text, role, tw)
        if not ok:
            return False
        turn_wavs.append(tw)
        if not from_cache and ti < len(block.turns) - 1:
            time.sleep(0.5)

    concat_txt = tmp_dir / f"edge_{block_id}_concat.txt"
    lines: list[str] = []
    for i, tw in enumerate(turn_wavs):
        lines.append(f"file '{tw}'")
        if i < len(turn_wavs) - 1:
            lines.append(f"file '{gap_wav}'")
    concat_txt.write_text("\n".join(lines) + "\n", encoding="utf-8")

    subprocess.run(
        [ffmpeg_bin, "-y", "-f", "concat", "-safe", "0", "-i", str(concat_txt), "-c:a", "pcm_s16le", str(out_wav)],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return out_wav.exists() and out_wav.stat().st_size >= 1000


def probe_duration_float(ffprobe_bin: str, media_path: Path) -> float:
    try:
        out = subprocess.check_output(
            [
                ffprobe_bin,
                "-v", "error",
                "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1",
                str(media_path),
            ],
            text=True,
        ).strip()
        return max(0.2, float(out))
    except Exception:
        return 60.0


def probe_duration_seconds(ffprobe_bin: str, mp3_path: Path) -> int:
    return max(1, int(round(probe_duration_float(ffprobe_bin, mp3_path))))


def normalize_voice_wav(
    ffmpeg_bin: str,
    src_wav: Path,
    dst_wav: Path,
    lead_pad_ms: int = 45,
    fade_in_ms: int = 12,
) -> None:
    """将任意通道生成的语音块统一为 44.1kHz stereo -16 LUFS 清透广播人声，并补前置静音与淡入防吞首音。"""
    filters = ["highpass=f=80", "loudnorm=I=-16:TP=-1.5:LRA=9"]
    if fade_in_ms > 0:
        filters.append(f"afade=t=in:d={fade_in_ms / 1000.0:.3f}")
    if lead_pad_ms > 0:
        filters.append(f"adelay={int(lead_pad_ms)}:all=1")
    subprocess.run(
        [
            ffmpeg_bin, "-y", "-i", str(src_wav),
            "-af", ",".join(filters),
            "-ar", "44100", "-ac", "2", "-c:a", "pcm_s16le",
            str(dst_wav),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def make_silence_wav(ffmpeg_bin: str, duration_sec: float, out_wav: Path) -> None:
    subprocess.run(
        [
            ffmpeg_bin, "-y",
            "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo",
            "-t", f"{max(0.05, duration_sec):.3f}",
            "-c:a", "pcm_s16le",
            str(out_wav),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def detect_episode_skin(channel: ChannelConfig, stem: str, sections: list[EpisodeSection]) -> tuple[str, Path | None, Path | None]:
    """根据 notes.md 标题或双人对谈特征自动切换「好物专题」与「每日快报」两套声音皮肤。"""
    notes_path = channel.episodes_path / f"{stem}-notes.md"
    title_line = ""
    if notes_path.exists():
        for ln in notes_path.read_text(encoding="utf-8").splitlines():
            if ln.strip():
                title_line = ln.strip()
                break
    any_dialog = any(sec.is_dialog for sec in sections)
    is_topic = any_dialog or ("好物专题" in title_line) or ("专题】" in title_line)
    if is_topic:
        return "topic", channel.topic_bgm_path, channel.topic_stinger_path
    return "briefing", channel.bgm_path, channel.stinger_path


def _build_piecewise_volume_expr(segments: list[tuple[float, float, float, float]]) -> str:
    """把分段线性音量表 [(t_start, t_end, v_start, v_end), ...] 编译成嵌套 FFmpeg volume 表达式。"""
    if not segments:
        return "0.16"
    expr = f"{segments[-1][3]:.4f}"
    for t0, t1, v0, v1 in reversed(segments):
        span = max(0.01, t1 - t0)
        if abs(v1 - v0) < 0.0005:
            val = f"{v0:.4f}"
        else:
            val = f"{v0:.4f}+({v1 - v0:.4f})*(t-{t0:.3f})/{span:.3f}"
        expr = f"if(lt(t,{t1:.3f}),{val},{expr})"
    return expr


def master_structured_podcast(
    ffmpeg_bin: str,
    ffprobe_bin: str,
    channel: ChannelConfig,
    section_wavs: list[tuple[EpisodeSection, Path]],
    bgm_path: Path | None,
    stinger_path: Path | None,
    tmp_dir: Path,
    out_mp3: Path,
) -> tuple[bool, list[dict[str, Any]]]:
    """广播级多章节声景混音：支持 Cold Open、主题片头、可闻铺底、章节转场 Stinger、结尾复盘抬升与片尾淡出。

    返回: (是否混入背景配乐, 精确毫秒章节表)
    """
    use_bgm = bool(bgm_path and bgm_path.is_file() and bgm_path.stat().st_size > 1000)
    use_stinger = bool(stinger_path and stinger_path.is_file() and stinger_path.stat().st_size > 1000)
    cfg = channel.audio

    # 准备 Stinger 标准化 WAV（控制独立音量，防止过冲）
    stinger_wav: Path | None = None
    stinger_dur = 0.0
    if use_stinger and stinger_path:
        stinger_wav = tmp_dir / "stinger_norm.wav"
        subprocess.run(
            [
                ffmpeg_bin, "-y", "-i", str(stinger_path),
                "-af", f"volume={cfg.stinger_volume:.3f}",
                "-ar", "44100", "-ac", "2", "-c:a", "pcm_s16le",
                str(stinger_wav),
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        stinger_dur = probe_duration_float(ffprobe_bin, stinger_wav)

    # 构造主轨（人声 + 静音占位 + 独立 Stinger 桥）并精确记录每个章节与转场时间窗口
    cold_open_item = next(((sec, w) for sec, w in section_wavs if sec.kind == "cold_open"), None)
    main_items = [(sec, w) for sec, w in section_wavs if sec.kind != "cold_open"]

    intro_solo = max(0.0, cfg.intro_solo_sec) if use_bgm else 0.0
    intro_fade = max(0.3, cfg.intro_fade_sec)
    outro_tail = max(1.0, cfg.outro_tail_sec) if use_bgm else 0.6
    outro_fade = min(outro_tail, max(0.5, cfg.outro_fade_sec))

    concat_entries: list[Path] = []
    cursor = 0.0
    chapters: list[dict[str, Any]] = []
    stinger_windows: list[tuple[float, float]] = []

    cold_open_end = 0.0
    intro_start = 0.0
    intro_end = 0.0
    recap_start: float | None = None

    # 1) Cold Open（悬念钩子在片头音乐前先声夺人）
    if cold_open_item:
        co_sec, co_wav = cold_open_item
        co_dur = probe_duration_float(ffprobe_bin, co_wav)
        chapters.append({"title": co_sec.title or "开场钩子", "start_ms": 0, "end_ms": int(round(co_dur * 1000))})
        concat_entries.append(co_wav)
        cursor += co_dur
        cold_open_end = cursor

        pause_after_co = tmp_dir / "sil_after_co.wav"
        make_silence_wav(ffmpeg_bin, 0.35, pause_after_co)
        concat_entries.append(pause_after_co)
        cursor += 0.35

    # 2) 片头主题曲独奏窗口
    intro_start = cursor
    if intro_solo > 0.05:
        intro_sil = tmp_dir / "sil_intro.wav"
        make_silence_wav(ffmpeg_bin, intro_solo, intro_sil)
        concat_entries.append(intro_sil)
        cursor += intro_solo
    intro_end = cursor

    # 3) 正文章节序列（第 2 章起在章节间插入 Stinger 转场音效桥）
    body_count = len(main_items)
    for idx, (sec, wav_path) in enumerate(main_items):
        if idx > 0:
            if stinger_wav and stinger_dur > 0.2:
                pre_sil = tmp_dir / f"sil_pre_st_{idx:02d}.wav"
                post_sil = tmp_dir / f"sil_post_st_{idx:02d}.wav"
                make_silence_wav(ffmpeg_bin, 0.35, pre_sil)
                make_silence_wav(ffmpeg_bin, 0.25, post_sil)
                concat_entries.append(pre_sil)
                cursor += 0.35
                st_s = cursor
                concat_entries.append(stinger_wav)
                cursor += stinger_dur
                stinger_windows.append((st_s, cursor))
                concat_entries.append(post_sil)
                cursor += 0.25
            else:
                gap_sil = tmp_dir / f"sil_sec_gap_{idx:02d}.wav"
                make_silence_wav(ffmpeg_bin, 0.60, gap_sil)
                concat_entries.append(gap_sil)
                cursor += 0.60

        sec_dur = probe_duration_float(ffprobe_bin, wav_path)
        sec_start = cursor
        # 最后一个显式章节视为“结尾复盘/总结”，稍推升铺底营造收束仪式感
        if sec.kind == "section" and body_count >= 3 and idx == body_count - 1:
            recap_start = sec_start
        if sec.kind == "section":
            chapters.append({
                "title": sec.title,
                "start_ms": int(round(sec_start * 1000)),
                "end_ms": int(round((sec_start + sec_dur) * 1000)),
            })
        concat_entries.append(wav_path)
        cursor += sec_dur

    voice_end = cursor

    # 4) 片尾主题曲收束窗口
    outro_sil = tmp_dir / "sil_outro.wav"
    make_silence_wav(ffmpeg_bin, outro_tail, outro_sil)
    concat_entries.append(outro_sil)
    total_dur = voice_end + outro_tail

    # 修正最后一章的 end_ms 不超过总时长，且当存在章节时确保第一章覆盖到 00:00
    if chapters:
        if chapters[0]["start_ms"] > 0 and chapters[0]["start_ms"] <= int((intro_solo + 1.0) * 1000):
            chapters[0]["start_ms"] = 0
        for i in range(len(chapters) - 1):
            chapters[i]["end_ms"] = max(chapters[i]["start_ms"] + 1000, chapters[i + 1]["start_ms"])
        chapters[-1]["end_ms"] = int(round(total_dur * 1000))

    # 拼接完整主轨（人声 + Stinger + 静音占位）
    main_concat = tmp_dir / "main_track_concat.txt"
    main_concat.write_text("\n".join(f"file '{p}'" for p in concat_entries) + "\n", encoding="utf-8")
    main_track_wav = tmp_dir / "main_track.wav"
    subprocess.run(
        [ffmpeg_bin, "-y", "-f", "concat", "-safe", "0", "-i", str(main_concat), "-c:a", "pcm_s16le", str(main_track_wav)],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    if not use_bgm or not bgm_path:
        subprocess.run(
            [
                ffmpeg_bin, "-y", "-i", str(main_track_wav),
                "-af", "alimiter=limit=0.95,loudnorm=I=-16:TP=-1.5:LRA=11",
                "-ar", "44100", "-ac", "2", "-c:a", "libmp3lame", "-b:a", cfg.stereo_bitrate,
                str(out_mp3),
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return False, chapters

    # 5) 构建连续无接缝动态 BGM 音量包络（片头饱满 -> 正文温柔清晰可闻 -> Stinger处让位 -> 复盘微抬 -> 片尾饱满淡出）
    iv = max(0.05, min(1.0, cfg.intro_volume))
    bv = max(0.04, min(0.45, cfg.bed_volume))
    rv = max(bv, min(0.50, cfg.recap_bed_volume))
    cv = max(0.02, min(0.30, cfg.cold_open_bed_volume))
    ov = max(0.05, min(1.0, cfg.outro_volume))

    env_segs: list[tuple[float, float, float, float]] = []
    pos = 0.0

    def add_seg(t_end: float, v0: float, v1: float) -> None:
        nonlocal pos
        if t_end > pos + 0.005:
            env_segs.append((pos, t_end, v0, v1))
            pos = t_end

    if cold_open_item and intro_start > 0.1:
        add_seg(cold_open_end, cv, cv)
        add_seg(intro_start, cv, iv)

    add_seg(intro_end, iv, iv)
    fade_end = min(voice_end, intro_end + intro_fade)
    add_seg(fade_end, iv, bv)

    # 在每个章节 Stinger 区间让 BGM 平滑避让至 0.02，避免两段音乐叠加打架
    cur_bed = bv
    for st_s, st_e in stinger_windows:
        next_bed = rv if (recap_start is not None and st_e >= recap_start - 0.5) else bv
        dip_s = max(pos, st_s - 0.25)
        add_seg(dip_s, cur_bed, cur_bed)
        add_seg(st_s, cur_bed, 0.02)
        add_seg(st_e, 0.02, 0.02)
        add_seg(min(voice_end, st_e + 0.30), 0.02, next_bed)
        cur_bed = next_bed

    if recap_start is not None and recap_start > pos + 0.2:
        add_seg(recap_start, cur_bed, cur_bed)
        add_seg(min(voice_end, recap_start + 0.8), cur_bed, rv)
        cur_bed = rv

    add_seg(voice_end, cur_bed, cur_bed)
    outro_rise = min(total_dur, voice_end + 1.0)
    add_seg(outro_rise, cur_bed, ov)
    add_seg(total_dur, ov, ov)

    vol_expr = _build_piecewise_volume_expr(env_segs)
    fade_out_start = max(0.0, total_dur - outro_fade)

    # 温和挖空人声 2.2kHz 清晰度区，不做重手 sidechain 压死，保证正文背景乐清晰温柔不抢人声
    bgm_chain = (
        f"[1:a]aresample=44100,aformat=channel_layouts=stereo,"
        f"highpass=f=85,lowpass=f=6800,equalizer=f=2200:t=q:w=1.2:g=-3.5,"
        f"volume='{vol_expr}':eval=frame,"
        f"afade=t=in:st=0:d=0.45,"
        f"afade=t=out:st={fade_out_start:.3f}:d={outro_fade:.3f}[bgm_env]"
    )

    if cfg.ducking_enabled:
        filter_complex = (
            f"[0:a]asplit=2[v_mix][v_sc];"
            f"{bgm_chain};"
            f"[bgm_env][v_sc]sidechaincompress=threshold=0.09:ratio=1.5:attack=120:release=420:makeup=1[bgm_duck];"
            f"[v_mix][bgm_duck]amix=inputs=2:duration=first:dropout_transition=0:normalize=0,"
            f"alimiter=limit=0.95,loudnorm=I=-16:TP=-1.5:LRA=11[out]"
        )
    else:
        filter_complex = (
            f"{bgm_chain};"
            f"[0:a][bgm_env]amix=inputs=2:duration=first:dropout_transition=0:normalize=0,"
            f"alimiter=limit=0.95,loudnorm=I=-16:TP=-1.5:LRA=11[out]"
        )

    subprocess.run(
        [
            ffmpeg_bin, "-y",
            "-i", str(main_track_wav),
            "-stream_loop", "-1", "-t", f"{total_dur:.3f}", "-i", str(bgm_path),
            "-filter_complex", filter_complex,
            "-map", "[out]",
            "-ar", "44100", "-ac", "2", "-c:a", "libmp3lame", "-b:a", cfg.stereo_bitrate,
            str(out_mp3),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return True, chapters


def write_id3_chapters_and_tags(
    mp3_path: Path,
    channel: ChannelConfig,
    ep_title: str,
    chapters: list[dict[str, Any]],
) -> bool:
    """使用 mutagen 写入规范 ID3v2.3 标题、专辑、封面图及 CHAP/CTOC 章节帧（Apple Podcasts 原生识别）。"""
    try:
        from mutagen.id3 import APIC, CHAP, CTOC, CTOCFlags, ID3, TALB, TIT2, TPE1, error as ID3Error
    except ImportError:
        log("提示：未安装 mutagen，跳过 MP3 ID3 章节帧写入（不影响 RSS 时间戳目录）")
        return False

    try:
        try:
            tags = ID3(str(mp3_path))
        except ID3Error:
            tags = ID3()

        tags.delall("CHAP")
        tags.delall("CTOC")
        tags.delall("APIC")

        tags.add(TIT2(encoding=3, text=ep_title))
        tags.add(TPE1(encoding=3, text=channel.author))
        tags.add(TALB(encoding=3, text=channel.title))

        cover_p = channel.cover_path
        if cover_p and cover_p.is_file():
            mime = "image/png" if cover_p.suffix.lower() == ".png" else "image/jpeg"
            tags.add(APIC(encoding=3, mime=mime, type=3, desc="Cover", data=cover_p.read_bytes()))

        if len(chapters) >= 2:
            child_ids: list[str] = []
            for idx, ch in enumerate(chapters):
                cid = f"chp{idx}"
                child_ids.append(cid)
                tags.add(
                    CHAP(
                        element_id=cid,
                        start_time=int(ch["start_ms"]),
                        end_time=int(ch["end_ms"]),
                        sub_frames=[TIT2(encoding=3, text=str(ch["title"]))],
                    )
                )
            tags.add(
                CTOC(
                    element_id="toc",
                    flags=CTOCFlags.TOP_LEVEL | CTOCFlags.ORDERED,
                    child_element_ids=child_ids,
                    sub_frames=[TIT2(encoding=3, text="目录")],
                )
            )

        tags.save(str(mp3_path), v2_version=3)
        return True
    except Exception as e:
        log(f"警告：ID3 章节写入失败（已忽略继续）: {type(e).__name__}: {e}")
        return False


def _read_episode_title(channel: ChannelConfig, stem: str) -> str:
    notes_path = channel.episodes_path / f"{stem}-notes.md"
    if notes_path.exists():
        for line in notes_path.read_text(encoding="utf-8").splitlines():
            s = line.strip()
            if s.startswith("# "):
                t = s[2:].strip()
                if t:
                    return t
    return f"{channel.title} {stem}"


def synthesize_episode(
    session: requests.Session,
    channel: ChannelConfig,
    storage: AudioStorage,
    ffmpeg_bin: str,
    ffprobe_bin: str,
    script_path: Path,
    stem: str,
    api_key: str,
    wtl_base: str,
    wtl_key: str,
    wtl_budget_state: dict[str, Any],
    tts_source: str = "auto",
) -> tuple[AudioAsset | None, list[dict[str, Any]]]:
    raw = script_path.read_text(encoding="utf-8")
    sections = parse_episode_structure(raw)
    if not sections:
        log(f"跳过空口播稿: {script_path.name}")
        return None, []

    flat_blocks: list[tuple[int, int, SpeechBlock]] = []
    for si, sec in enumerate(sections):
        for bi, blk in enumerate(sec.blocks):
            flat_blocks.append((si, bi, blk))

    total_chars = sum(blk.char_count for _, _, blk in flat_blocks)
    skin_name, bgm_path, stinger_path = detect_episode_skin(channel, stem, sections)
    any_dialog = any(blk.is_dialog for _, _, blk in flat_blocks)
    t_start = time.time()
    log(
        f"开始合成 {stem}（来源={tts_source}, 模式={skin_name}, 双人对谈={any_dialog}, "
        f"{len(sections)} 章节 / {len(flat_blocks)} 语音块, 总字数 {total_chars}）"
    )

    with tempfile.TemporaryDirectory(prefix="podcast_tts_") as td:
        tmp_dir = Path(td)
        block_wav_map: dict[tuple[int, int], Path] = {}
        channel_counts: dict[str, int] = {"aistudio-web": 0, "gemini-free": 0, "wtl-gemini": 0, "edge-tts": 0}

        # 第零级（本机桌面默认优先）：独立 Chrome 网页端 AI Studio（0 元不占 API 额度，用完自动关窗）
        web_all_ok = False
        if tts_source in ("auto", "web") and AIStudioWebSession is not None:
            dl_dir = channel.state_path.parent / "aistudio_dl"
            try:
                with AIStudioWebSession(
                    model=channel.tts.gemini_model,
                    dl_dir=dl_dir,
                    log_fn=log,
                ) as web_tts:
                    all_ok = True
                    for idx, (si, bi, blk) in enumerate(flat_blocks):
                        raw_wav = tmp_dir / f"web_{si:02d}_{bi:02d}_raw.wav"
                        norm_wav = tmp_dir / f"web_{si:02d}_{bi:02d}.wav"
                        seg_t0 = time.time()
                        ok = web_tts.synthesize_block(
                            turns=blk.turns,
                            voice_main=channel.tts.gemini_voice_main,
                            voice_cohost=channel.tts.gemini_voice_cohost,
                            out_wav=raw_wav,
                            style_main=channel.tts.gemini_style,
                            style_cohost=channel.tts.gemini_style_cohost,
                        )
                        if not ok:
                            log(f"  [{idx+1}/{len(flat_blocks)}] aistudio-web 合成失败，为保证整期声线一致，退出网页通道")
                            all_ok = False
                            break
                        normalize_voice_wav(ffmpeg_bin, raw_wav, norm_wav)
                        block_wav_map[(si, bi)] = norm_wav
                        channel_counts["aistudio-web"] += 1
                        mode_tag = "双人" if blk.is_dialog else "单人"
                        log(f"  [{idx+1}/{len(flat_blocks)}] 通道=aistudio-web({mode_tag}) 成功 ({blk.char_count} 字, {time.time()-seg_t0:.1f}s)")
                    web_all_ok = all_ok
            except AIStudioWebUnavailable as e:
                log(f"  [aistudio-web] 当前不可用（{e}），将安全回退后续通道")
            except Exception as e:
                log(f"  [aistudio-web] 会话异常（{type(e).__name__}: {str(e)[:120]}），将安全回退后续通道")
            finally:
                if cleanup_dl_dir is not None:
                    cleanup_dl_dir(dl_dir)

        if tts_source == "web" and not web_all_ok:
            log("  已指定 --tts-source=web 且网页通道未完成，中止本次构建（不回退 API）。")
            return None, []

        # 第一级（网页不可用时回退，或 --tts-source=api）：Google 官方免费 Gemini 3.8 Flash TTS API
        gemini_all_ok = web_all_ok
        if not gemini_all_ok and api_key:
            block_wav_map.clear()
            channel_counts = {"aistudio-web": 0, "gemini-free": 0, "wtl-gemini": 0, "edge-tts": 0}
            last_gemini_call = 0.0
            all_ok = True
            for idx, (si, bi, blk) in enumerate(flat_blocks):
                raw_wav = tmp_dir / f"g_{si:02d}_{bi:02d}_raw.wav"
                norm_wav = tmp_dir / f"g_{si:02d}_{bi:02d}.wav"
                if last_gemini_call > 0:
                    elapsed = time.time() - last_gemini_call
                    if elapsed < channel.tts.gemini_pace_seconds:
                        time.sleep(channel.tts.gemini_pace_seconds - elapsed)
                last_gemini_call = time.time()
                seg_t0 = time.time()
                ok = gemini_tts_block(session, channel, blk, api_key, raw_wav)
                if not ok:
                    log(f"  [{idx+1}/{len(flat_blocks)}] gemini-free 不可用，为保证整期声线一致，切换备选通道整期合成")
                    all_ok = False
                    break
                normalize_voice_wav(ffmpeg_bin, raw_wav, norm_wav)
                block_wav_map[(si, bi)] = norm_wav
                channel_counts["gemini-free"] += 1
                mode_tag = "双人" if blk.is_dialog else "单人"
                log(f"  [{idx+1}/{len(flat_blocks)}] 通道=gemini-free({mode_tag}) 成功 ({blk.char_count} 字, {time.time()-seg_t0:.1f}s)")
            gemini_all_ok = all_ok

        # 第二级（仅显式允许付费兜底且仅单人时）
        wtl_all_ok = False
        if not gemini_all_ok and wtl_key and not any_dialog:
            block_wav_map.clear()
            channel_counts = {"aistudio-web": 0, "gemini-free": 0, "wtl-gemini": 0, "edge-tts": 0}
            all_ok = True
            for idx, (si, bi, blk) in enumerate(flat_blocks):
                if wtl_budget_state["spent_rmb"] >= wtl_budget_state["limit_rmb"]:
                    wtl_budget_state["tripped"] = True
                    log("  触发梧桐林单日预算护栏，切换免费 edge-tts 整期合成")
                    all_ok = False
                    break
                raw_wav = tmp_dir / f"w_{si:02d}_{bi:02d}_raw.wav"
                norm_wav = tmp_dir / f"w_{si:02d}_{bi:02d}.wav"
                seg_t0 = time.time()
                role, text = blk.turns[0]
                if len(blk.turns) > 1:
                    text = "\n".join(t for _, t in blk.turns)
                ok, seg_cost = wtl_tts_chunk(session, channel, text, role, wtl_base, wtl_key, raw_wav)
                wtl_budget_state["spent_rmb"] += seg_cost
                if not ok:
                    all_ok = False
                    break
                normalize_voice_wav(ffmpeg_bin, raw_wav, norm_wav)
                block_wav_map[(si, bi)] = norm_wav
                channel_counts["wtl-gemini"] += 1
                log(f"  [{idx+1}/{len(flat_blocks)}] 通道=wtl-gemini 成功 ({blk.char_count} 字, {time.time()-seg_t0:.1f}s)")
            wtl_all_ok = all_ok

        # 第三级：免费无限 Edge-TTS（仅限单人口播兜底；双人对谈默认严禁降级为机械 Edge-TTS，宁可等待 Gemini 重试）
        if not gemini_all_ok and not wtl_all_ok:
            allow_edge_dialog = os.environ.get("ALLOW_EDGE_DIALOG_FALLBACK", "false").strip().lower() in ("1", "true", "yes")
            if any_dialog and not allow_edge_dialog:
                log(
                    "  双人对谈拒绝降级为低配 Edge-TTS（避免发假机械音），中止本次构建并等待下次巡检自动重试 Gemini 3.8 Flash 原生多说话人语音。"
                )
                return None, []
            block_wav_map.clear()
            channel_counts = {"aistudio-web": 0, "gemini-free": 0, "wtl-gemini": 0, "edge-tts": 0}
            for idx, (si, bi, blk) in enumerate(flat_blocks):
                raw_wav = tmp_dir / f"e_{si:02d}_{bi:02d}_raw.wav"
                norm_wav = tmp_dir / f"e_{si:02d}_{bi:02d}.wav"
                seg_t0 = time.time()
                ok = edge_tts_block(channel, ffmpeg_bin, blk, tmp_dir, f"{si:02d}_{bi:02d}", raw_wav)
                if not ok:
                    log(f"  [{idx+1}/{len(flat_blocks)}] edge-tts 合成失败，中止本期构建")
                    return None, []
                normalize_voice_wav(ffmpeg_bin, raw_wav, norm_wav)
                block_wav_map[(si, bi)] = norm_wav
                channel_counts["edge-tts"] += 1
                mode_tag = "双人" if blk.is_dialog else "单人"
                log(f"  [{idx+1}/{len(flat_blocks)}] 通道=edge-tts({mode_tag}) 成功 ({blk.char_count} 字, {time.time()-seg_t0:.1f}s)")

        # 将同一章节内的多个语音块拼成单个章节 WAV
        section_wavs: list[tuple[EpisodeSection, Path]] = []
        block_gap_wav = tmp_dir / "block_gap.wav"
        make_silence_wav(ffmpeg_bin, 0.35, block_gap_wav)

        for si, sec in enumerate(sections):
            blk_paths = [block_wav_map[(si, bi)] for bi in range(len(sec.blocks))]
            if len(blk_paths) == 1:
                section_wavs.append((sec, blk_paths[0]))
            else:
                sec_wav = tmp_dir / f"sec_{si:02d}.wav"
                sec_list = tmp_dir / f"sec_{si:02d}.txt"
                lines: list[str] = []
                for i, bp in enumerate(blk_paths):
                    lines.append(f"file '{bp}'")
                    if i < len(blk_paths) - 1:
                        lines.append(f"file '{block_gap_wav}'")
                sec_list.write_text("\n".join(lines) + "\n", encoding="utf-8")
                subprocess.run(
                    [ffmpeg_bin, "-y", "-f", "concat", "-safe", "0", "-i", str(sec_list), "-c:a", "pcm_s16le", str(sec_wav)],
                    check=True,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                section_wavs.append((sec, sec_wav))

        tmp_out = tmp_dir / f"{stem}.mp3"
        bgm_mixed, chapters = master_structured_podcast(
            ffmpeg_bin=ffmpeg_bin,
            ffprobe_bin=ffprobe_bin,
            channel=channel,
            section_wavs=section_wavs,
            bgm_path=bgm_path,
            stinger_path=stinger_path,
            tmp_dir=tmp_dir,
            out_mp3=tmp_out,
        )

        ep_title = _read_episode_title(channel, stem)
        id3_ok = write_id3_chapters_and_tags(tmp_out, channel, ep_title, chapters)

        duration_sec = probe_duration_seconds(ffprobe_bin, tmp_out)
        asset = storage.publish(tmp_out, stem=stem, duration_sec=duration_sec)
        total_elapsed = time.time() - t_start
        used_summary = ", ".join(f"{k}:{v}" for k, v in channel_counts.items() if v > 0)
        log(
            f"合成完成: {asset.filename} ({asset.size / 1024:.1f} KB, {format_hhmmss(duration_sec)}) | "
            f"皮肤={skin_name} | 通道=[{used_summary}] | 配乐混音={bgm_mixed} | 章节={len(chapters)}(ID3={id3_ok}) | "
            f"总耗时={total_elapsed:.1f}s | 预算护栏触发={wtl_budget_state['tripped']}"
        )
        return asset, chapters


def format_hhmmss(secs: int) -> str:
    h, rem = divmod(secs, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


def format_chapter_ts(ms: int) -> str:
    secs = max(0, int(ms // 1000))
    h, rem = divmod(secs, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}" if h > 0 else f"{m:02d}:{s:02d}"


def resolve_pub_datetime(
    stem: str,
    asset: AudioAsset,
    state_db: dict[str, dict[str, Any]],
    now_bj: datetime.datetime,
) -> datetime.datetime:
    rec = state_db.get(stem) or {}
    saved_iso = rec.get("pub_date")
    if isinstance(saved_iso, str) and saved_iso.strip():
        try:
            dt = datetime.datetime.fromisoformat(saved_iso)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=TZ_BJ)
            dt = dt.astimezone(TZ_BJ)
            return min(dt, now_bj)
        except ValueError:
            pass

    m = re.search(r"(\d{4})-(\d{2})-(\d{2})", stem)
    if m:
        ep_date = datetime.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        if ep_date == now_bj.date():
            dt = now_bj.replace(microsecond=0)
        elif ep_date < now_bj.date():
            dt = min(
                datetime.datetime(ep_date.year, ep_date.month, ep_date.day, 8, 0, 0, tzinfo=TZ_BJ),
                now_bj.replace(microsecond=0),
            )
        else:
            dt = now_bj.replace(microsecond=0)
    elif asset.local_path and asset.local_path.exists():
        dt = min(
            datetime.datetime.fromtimestamp(asset.local_path.stat().st_mtime, tz=TZ_BJ).replace(microsecond=0),
            now_bj.replace(microsecond=0),
        )
    else:
        dt = now_bj.replace(microsecond=0)

    state_db.setdefault(stem, {})["pub_date"] = dt.isoformat()
    return dt


def extract_episode_meta(
    channel: ChannelConfig,
    ffprobe_bin: str,
    asset: AudioAsset,
    state_db: dict[str, dict[str, Any]],
    now_bj: datetime.datetime,
) -> dict[str, Any]:
    stem = asset.stem
    notes_path = channel.episodes_path / f"{stem}-notes.md"
    title = f"{channel.title} {stem}"
    summary = f"{stem} 期节目笔记。"
    notes_md = ""

    if notes_path.exists():
        notes_md = notes_path.read_text(encoding="utf-8").strip()
        for line in notes_md.splitlines():
            s = line.strip()
            if s.startswith("# "):
                t = s[2:].strip()
                if t:
                    title = t
                    break
        summary = notes_md[:3400]

    pub_dt = resolve_pub_datetime(stem, asset, state_db, now_bj)
    duration_sec = asset.duration_sec
    if not duration_sec:
        saved_dur = (state_db.get(stem) or {}).get("duration_sec")
        if isinstance(saved_dur, int) and saved_dur > 0:
            duration_sec = saved_dur
        elif asset.local_path and asset.local_path.exists():
            duration_sec = probe_duration_seconds(ffprobe_bin, asset.local_path)
            state_db.setdefault(stem, {})["duration_sec"] = duration_sec
        else:
            duration_sec = 60

    rec = state_db.get(stem) or {}
    revision = int(rec.get("revision") or 1)
    audio_url = asset.url
    guid_suffix = ""
    if revision > 1:
        sep = "&" if "?" in audio_url else "?"
        audio_url = f"{audio_url}{sep}v={revision}"
        guid_suffix = f"-r{revision}"

    chapters = rec.get("chapters") if isinstance(rec.get("chapters"), list) else []
    # 自动在 Show Notes 顶部注入 Apple Podcasts 规范时间戳章节目录
    if len(chapters) >= 2:
        ch_lines = ["【本期章节】"]
        for ch in chapters:
            if isinstance(ch, dict) and "start_ms" in ch and "title" in ch:
                ch_lines.append(f"{format_chapter_ts(int(ch['start_ms']))} {ch['title']}")
        summary = ("\n".join(ch_lines) + "\n\n" + summary)[:3900]

    return {
        "stem": stem,
        "title": title,
        "summary": summary,
        "notes_md": notes_md,
        "pub_dt": pub_dt,
        "pub_rfc2822": email.utils.format_datetime(pub_dt),
        "size": asset.size,
        "duration_sec": duration_sec,
        "url": audio_url,
        "guid_suffix": guid_suffix,
        "chapters": chapters,
    }


def build_feed_and_index(
    channel: ChannelConfig,
    storage: AudioStorage,
    ffprobe_bin: str,
    state_db: dict[str, dict[str, Any]],
) -> bool:
    now_bj = datetime.datetime.now(TZ_BJ).replace(microsecond=0)
    assets = storage.list_assets()
    episodes = [extract_episode_meta(channel, ffprobe_bin, asset, state_db, now_bj) for asset in assets]
    episodes.sort(key=lambda e: (e["pub_dt"], e["stem"]), reverse=True)

    last_build_dt = episodes[0]["pub_dt"] if episodes else now_bj
    last_build = email.utils.format_datetime(last_build_dt)
    explicit_str = "true" if channel.explicit else "false"

    items_xml: list[str] = []
    for ep in episodes:
        desc_esc = html.escape(ep["summary"])
        title_esc = html.escape(ep["title"])
        dur_str = format_hhmmss(ep["duration_sec"])
        guid = f"{channel.guid_prefix}{ep['stem']}{ep.get('guid_suffix', '')}"
        items_xml.append(f"""    <item>
      <title>{title_esc}</title>
      <description>{desc_esc}</description>
      <itunes:summary>{desc_esc}</itunes:summary>
      <pubDate>{ep['pub_rfc2822']}</pubDate>
      <guid isPermaLink="false">{html.escape(guid)}</guid>
      <enclosure url="{ep['url']}" length="{ep['size']}" type="audio/mpeg" />
      <itunes:duration>{dur_str}</itunes:duration>
      <itunes:explicit>{explicit_str}</itunes:explicit>
      <itunes:episodeType>full</itunes:episodeType>
    </item>""")

    feed_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"
     xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd"
     xmlns:atom="http://www.w3.org/2005/Atom"
     xmlns:content="http://purl.org/rss/1.0/modules/content/">
  <channel>
    <title>{html.escape(channel.title)}</title>
    <link>{channel.site_base}/</link>
    <atom:link href="{channel.feed_url}" rel="self" type="application/rss+xml" />
    <language>{html.escape(channel.language)}</language>
    <description>{html.escape(channel.description)}</description>
    <lastBuildDate>{last_build}</lastBuildDate>
    <itunes:author>{html.escape(channel.author)}</itunes:author>
    <itunes:summary>{html.escape(channel.description)}</itunes:summary>
    <itunes:type>episodic</itunes:type>
    <itunes:explicit>{explicit_str}</itunes:explicit>
    <itunes:image href="{channel.cover_url}" />
    <itunes:category text="{html.escape(channel.category)}" />
{chr(10).join(items_xml)}
  </channel>
</rss>
"""
    ET.fromstring(feed_xml.encode("utf-8"))

    cards: list[str] = []
    for idx, ep in enumerate(episodes):
        dur_min = max(1, round(ep["duration_sec"] / 60))
        notes_display = ep["notes_md"] or ep["summary"]
        notes_html = html.escape(notes_display[:520]).replace("\n", "<br>")
        audio_id = f"ep-audio-{idx}"

        ch_btns = ""
        if len(ep.get("chapters") or []) >= 2:
            btns: list[str] = []
            for ch in ep["chapters"]:
                if isinstance(ch, dict) and "start_ms" in ch and "title" in ch:
                    sec_val = max(0, int(ch["start_ms"]) // 1000)
                    ts_lbl = format_chapter_ts(int(ch["start_ms"]))
                    btns.append(
                        f'<button type="button" class="ch-btn" onclick="jumpChapter(\'{audio_id}\',{sec_val})">'
                        f'<span>{ts_lbl}</span> {html.escape(str(ch["title"]))}</button>'
                    )
            if btns:
                ch_btns = f'\n      <div class="chapters">{"".join(btns)}</div>'

        cards.append(f"""    <article class="card">
      <div class="meta">{html.escape(ep['stem'])} · 约 {dur_min} 分钟</div>
      <h2>{html.escape(ep['title'])}</h2>
      <audio id="{audio_id}" controls preload="none" src="{ep['url']}"></audio>{ch_btns}
      <p class="notes">{notes_html}</p>
    </article>""")
    if not cards:
        cards.append('    <p class="empty">暂无节目，生成第一期播客稿后将自动合成音频并上架。</p>')

    index_html = f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>{html.escape(channel.title)}</title>
  <style>
    body {{ font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", sans-serif; max-width: 780px; margin: 0 auto; padding: 28px 18px 60px; background: #0b1220; color: #e2e8f0; line-height: 1.65; }}
    header {{ display: flex; gap: 18px; align-items: center; margin-bottom: 24px; }}
    header img {{ width: 104px; height: 104px; border-radius: 18px; box-shadow: 0 8px 24px rgba(0,0,0,0.45); }}
    h1 {{ margin: 0 0 6px; font-size: 25px; color: #faf6ee; }}
    .sub {{ margin: 0; color: #94a3b8; font-size: 14px; }}
    .rss {{ background: #162033; border: 1px solid #29364f; border-radius: 12px; padding: 14px 16px; margin-bottom: 24px; font-size: 14px; }}
    .rss code {{ display: block; margin-top: 6px; padding: 8px 10px; background: #0a101d; border-radius: 8px; color: #fbbf24; word-break: break-all; }}
    .card {{ background: #162033; border: 1px solid #29364f; border-radius: 14px; padding: 18px; margin-bottom: 16px; }}
    .meta {{ color: #fbbf24; font-size: 13px; margin-bottom: 4px; }}
    .card h2 {{ margin: 0 0 12px; font-size: 18px; color: #f8fafc; }}
    audio {{ width: 100%; margin-bottom: 10px; }}
    .chapters {{ display: flex; flex-wrap: wrap; gap: 8px; margin: 4px 0 12px; }}
    .ch-btn {{ background: #0f172a; color: #e2e8f0; border: 1px solid #334155; border-radius: 999px; padding: 5px 11px; font-size: 12px; cursor: pointer; transition: border-color .15s, background .15s; }}
    .ch-btn:hover {{ background: #1e293b; border-color: #fbbf24; }}
    .ch-btn span {{ color: #fbbf24; font-variant-numeric: tabular-nums; margin-right: 4px; }}
    .notes {{ color: #cbd5e1; font-size: 14px; margin: 0; }}
    .empty {{ color: #94a3b8; }}
  </style>
</head>
<body>
  <header>
    <img src="{html.escape(channel.cover_file)}" alt="{html.escape(channel.title)}" />
    <div>
      <h1>{html.escape(channel.title)}</h1>
      <p class="sub">{html.escape(channel.description)}</p>
    </div>
  </header>
  <section class="rss">
    <strong>苹果播客（Apple Podcasts）订阅地址（RSS）：</strong>
    <code>{channel.feed_url}</code>
  </section>
  <main>
{chr(10).join(cards)}
  </main>
  <script>
    function jumpChapter(id, sec) {{
      const a = document.getElementById(id);
      if (!a) return;
      a.currentTime = sec;
      a.play().catch(() => {{}});
    }}
  </script>
</body>
</html>
"""

    channel.output_path.mkdir(parents=True, exist_ok=True)
    changed = False
    if not channel.feed_path.exists() or channel.feed_path.read_text(encoding="utf-8") != feed_xml:
        channel.feed_path.write_text(feed_xml, encoding="utf-8")
        changed = True
    if not channel.index_path.exists() or channel.index_path.read_text(encoding="utf-8") != index_html:
        channel.index_path.write_text(index_html, encoding="utf-8")
        changed = True
    return changed


def main() -> int:
    parser = argparse.ArgumentParser(description="《打瞌睡早报》音频合成、专业混音与 RSS 构建脚本")
    parser.add_argument("--repo-dir", default="", help="仓库根目录（优先使用 REPO_DIR）")
    parser.add_argument("--channel", default="", help="频道配置路径（默认 channels/daily-open-source.json）")
    parser.add_argument("--force", action="store_true", help="忽略哈希缓存强制重合成")
    parser.add_argument("--only-stem", default="", help="仅合成指定期次（如 2026-12-02）")
    parser.add_argument("--skip-tts", action="store_true", help="跳过音频合成，仅重建 feed.xml 与 index.html")
    parser.add_argument(
        "--tts-source",
        choices=("auto", "web", "api"),
        default="",
        help="配音来源：auto(优先本机独立Chrome网页端，不可用退回官方免费API) | web(仅网页端) | api(跳过网页直走API)",
    )
    args = parser.parse_args()
    tts_source = (args.tts_source or os.environ.get("TTS_SOURCE", "auto")).strip().lower()
    if tts_source not in ("auto", "web", "api"):
        tts_source = "auto"

    repo_dir = resolve_repo_dir(args.repo_dir)
    channel = load_channel_config(repo_dir, args.channel or None)
    storage = create_audio_storage(channel)

    ffmpeg_bin = find_binary("ffmpeg")
    ffprobe_bin = find_binary("ffprobe")

    api_key = load_gemini_api_key()
    wtl_base, wtl_key, wtl_budget_rmb = load_wtl_config()
    wtl_budget_state: dict[str, Any] = {
        "spent_rmb": 0.0,
        "limit_rmb": wtl_budget_rmb,
        "tripped": False,
    }

    state_db = load_state_db(channel.state_path)
    state_before = json.dumps(state_db, ensure_ascii=False, sort_keys=True)
    session = make_session()
    any_built = False

    if not args.skip_tts and channel.episodes_path.exists():
        for script_path in sorted(channel.episodes_path.glob("*-script.txt")):
            stem = script_path.name[: -len("-script.txt")]
            if args.only_stem and stem != args.only_stem:
                continue
            cur_hash = sha256_file(script_path)
            prev_hash = (state_db.get(stem) or {}).get("hash")
            if not args.force and storage.exists(stem) and prev_hash == cur_hash:
                continue

            asset, chapters = synthesize_episode(
                session=session,
                channel=channel,
                storage=storage,
                ffmpeg_bin=ffmpeg_bin,
                ffprobe_bin=ffprobe_bin,
                script_path=script_path,
                stem=stem,
                api_key=api_key,
                wtl_base=wtl_base,
                wtl_key=wtl_key,
                wtl_budget_state=wtl_budget_state,
                tts_source=tts_source,
            )
            if asset is None:
                return 1

            now_bj = datetime.datetime.now(TZ_BJ).replace(microsecond=0)
            entry = state_db.setdefault(stem, {})
            had_prev = bool(entry.get("hash"))
            entry["hash"] = cur_hash
            entry["duration_sec"] = asset.duration_sec
            if chapters:
                entry["chapters"] = chapters
            else:
                entry.pop("chapters", None)
            if had_prev and args.force:
                entry["revision"] = int(entry.get("revision") or 1) + 1
            if "pub_date" not in entry or args.force:
                entry.pop("pub_date", None)
                resolve_pub_datetime(stem, asset, state_db, now_bj)
            save_state_db(channel.state_path, state_db)
            any_built = True

    feed_changed = build_feed_and_index(channel, storage, ffprobe_bin, state_db)
    state_after = json.dumps(state_db, ensure_ascii=False, sort_keys=True)
    if state_after != state_before or not channel.state_path.exists():
        save_state_db(channel.state_path, state_db)

    log(
        f"播客构建完成 (channel={channel.id}, any_built={any_built}, "
        f"feed_changed={feed_changed}, budget_guard_triggered={wtl_budget_state['tripped']})"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
