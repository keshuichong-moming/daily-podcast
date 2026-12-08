#!/usr/bin/env python3
"""频道配置加载模块（支持默认单频道根目录输出，并预留多频道扩展）。"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


DEFAULT_CHANNEL_REL = "channels/daily-open-source.json"


def resolve_repo_dir(repo_dir_arg: str | None = None) -> Path:
    """解析仓库根目录：参数优先，其次 REPO_DIR 环境变量，最后当前目录或脚本上级目录。"""
    raw = (repo_dir_arg or os.environ.get("REPO_DIR", "")).strip()
    if raw:
        return Path(raw).expanduser().resolve()
    cwd = Path.cwd().resolve()
    if (cwd / "channels").exists() or (cwd / "episodes").exists() or (cwd / ".git").exists():
        return cwd
    return Path(__file__).resolve().parent.parent


@dataclass
class TTSConfig:
    gemini_model: str = "gemini-3.8-flash-tts"
    gemini_voice_main: str = "Charon"
    gemini_voice_cohost: str = "Sulafat"
    gemini_style: str = "像懂行的朋友轻松聊天，语速自然利落，吐字清晰，大白话讲述有温度有节奏，不要僵硬播音腔"
    gemini_style_cohost: str = "像好奇心强、反应机敏的好友搭档，自然插话追问和替听众发问，语气温和松弛有生活感"
    gemini_pace_seconds: float = 22.0
    edge_voice_main: str = "zh-CN-YunxiNeural"
    edge_voice_cohost: str = "zh-CN-XiaoxiaoNeural"


@dataclass
class StorageConfig:
    backend: str = "git"
    public_base_url: str = ""
    bucket: str = ""
    key_prefix: str = "episodes"
    github_repo: str = ""
    release_tag: str = "episodes-audio"
    zspace_profile: str = "default"
    zspace_dir: str = ""


@dataclass
class AudioMixConfig:
    bgm_file: str = ""
    stinger_file: str = ""
    topic_bgm_file: str = ""
    topic_stinger_file: str = ""
    intro_solo_sec: float = 3.4
    intro_fade_sec: float = 2.0
    intro_volume: float = 0.72
    bed_volume: float = 0.16
    recap_bed_volume: float = 0.21
    cold_open_bed_volume: float = 0.10
    outro_volume: float = 0.68
    outro_tail_sec: float = 5.8
    outro_fade_sec: float = 3.2
    stinger_volume: float = 0.72
    ducking_enabled: bool = False
    stereo_bitrate: str = "128k"


@dataclass
class ChannelConfig:
    repo_dir: Path
    id: str = "daily-open-source"
    title: str = "打瞌睡早报"
    author: str = "打瞌睡"
    description: str = "每天 5–8 分钟，每日快报与好物专题分期放送：快报聊国际局势、金融股市与全网飙升热点，专题用大白话讲透一个实用新工具。"
    language: str = "zh-cn"
    site_base: str = "https://keshuichong-moming.github.io/daily-podcast"
    output_dir: str = "."
    episodes_dir: str = "episodes"
    feed_file: str = "feed.xml"
    index_file: str = "index.html"
    cover_file: str = "cover.jpg"
    guid_prefix: str = "daily-podcast-"
    preferences_file: str = "preferences.md"
    history_file: str = "history.md"
    state_file: str = ".state/built_hashes.json"
    category: str = "Technology"
    explicit: bool = False
    tts: TTSConfig = field(default_factory=TTSConfig)
    audio: AudioMixConfig = field(default_factory=AudioMixConfig)
    storage: StorageConfig = field(default_factory=StorageConfig)

    @property
    def output_path(self) -> Path:
        return (self.repo_dir / self.output_dir).resolve()

    @property
    def episodes_path(self) -> Path:
        return (self.repo_dir / self.episodes_dir).resolve()

    @property
    def feed_path(self) -> Path:
        return self.output_path / self.feed_file

    @property
    def index_path(self) -> Path:
        return self.output_path / self.index_file

    @property
    def preferences_path(self) -> Path:
        return (self.repo_dir / self.preferences_file).resolve()

    @property
    def history_path(self) -> Path:
        return (self.repo_dir / self.history_file).resolve()

    @property
    def state_path(self) -> Path:
        return (self.repo_dir / self.state_file).resolve()

    def _resolve_asset(self, raw: str) -> Path | None:
        raw = (raw or "").strip()
        if not raw:
            return None
        p = Path(raw)
        if not p.is_absolute():
            p = (self.repo_dir / p).resolve()
        return p

    @property
    def bgm_path(self) -> Path | None:
        return self._resolve_asset(self.audio.bgm_file)

    @property
    def stinger_path(self) -> Path | None:
        return self._resolve_asset(self.audio.stinger_file)

    @property
    def topic_bgm_path(self) -> Path | None:
        return self._resolve_asset(self.audio.topic_bgm_file) or self.bgm_path

    @property
    def topic_stinger_path(self) -> Path | None:
        return self._resolve_asset(self.audio.topic_stinger_file) or self.stinger_path

    @property
    def cover_path(self) -> Path | None:
        return self._resolve_asset(self.cover_file)

    @property
    def feed_url(self) -> str:
        base = self.site_base.rstrip("/")
        return f"{base}/{self.feed_file.lstrip('/')}"

    @property
    def cover_url(self) -> str:
        base = self.site_base.rstrip("/")
        return f"{base}/{self.cover_file.lstrip('/')}"

    @property
    def episodes_url_prefix(self) -> str:
        base = self.site_base.rstrip("/")
        rel = self.episodes_dir.strip("/")
        return f"{base}/{rel}" if rel else base


def load_channel_config(repo_dir: Path, channel_path: str | None = None) -> ChannelConfig:
    """加载频道 JSON 配置；若文件不存在则回退到内置默认配置，确保兼容根目录单频道。"""
    cfg_rel = (channel_path or os.environ.get("PODCAST_CHANNEL", "") or DEFAULT_CHANNEL_REL).strip()
    cfg_file = Path(cfg_rel)
    if not cfg_file.is_absolute():
        cfg_file = repo_dir / cfg_file

    data: dict[str, Any] = {}
    if cfg_file.exists():
        data = json.loads(cfg_file.read_text(encoding="utf-8"))

    tts_raw = data.get("tts") if isinstance(data.get("tts"), dict) else {}
    tts = TTSConfig(
        gemini_model=str(tts_raw.get("gemini_model") or TTSConfig.gemini_model),
        gemini_voice_main=str(tts_raw.get("gemini_voice_main") or TTSConfig.gemini_voice_main),
        gemini_voice_cohost=str(tts_raw.get("gemini_voice_cohost") or TTSConfig.gemini_voice_cohost),
        gemini_style=str(tts_raw.get("gemini_style") or TTSConfig.gemini_style),
        gemini_style_cohost=str(tts_raw.get("gemini_style_cohost") or TTSConfig.gemini_style_cohost),
        gemini_pace_seconds=float(tts_raw.get("gemini_pace_seconds", TTSConfig.gemini_pace_seconds)),
        edge_voice_main=str(tts_raw.get("edge_voice_main") or TTSConfig.edge_voice_main),
        edge_voice_cohost=str(tts_raw.get("edge_voice_cohost") or TTSConfig.edge_voice_cohost),
    )

    audio_raw = data.get("audio") if isinstance(data.get("audio"), dict) else {}
    audio = AudioMixConfig(
        bgm_file=str(audio_raw.get("bgm_file") or ""),
        stinger_file=str(audio_raw.get("stinger_file") or ""),
        topic_bgm_file=str(audio_raw.get("topic_bgm_file") or ""),
        topic_stinger_file=str(audio_raw.get("topic_stinger_file") or ""),
        intro_solo_sec=float(audio_raw.get("intro_solo_sec", AudioMixConfig.intro_solo_sec)),
        intro_fade_sec=float(audio_raw.get("intro_fade_sec", AudioMixConfig.intro_fade_sec)),
        intro_volume=float(audio_raw.get("intro_volume", AudioMixConfig.intro_volume)),
        bed_volume=float(audio_raw.get("bed_volume", AudioMixConfig.bed_volume)),
        recap_bed_volume=float(audio_raw.get("recap_bed_volume", AudioMixConfig.recap_bed_volume)),
        cold_open_bed_volume=float(audio_raw.get("cold_open_bed_volume", AudioMixConfig.cold_open_bed_volume)),
        outro_volume=float(audio_raw.get("outro_volume", AudioMixConfig.outro_volume)),
        outro_tail_sec=float(audio_raw.get("outro_tail_sec", AudioMixConfig.outro_tail_sec)),
        outro_fade_sec=float(audio_raw.get("outro_fade_sec", AudioMixConfig.outro_fade_sec)),
        stinger_volume=float(audio_raw.get("stinger_volume", AudioMixConfig.stinger_volume)),
        ducking_enabled=bool(audio_raw.get("ducking_enabled", AudioMixConfig.ducking_enabled)),
        stereo_bitrate=str(audio_raw.get("stereo_bitrate") or AudioMixConfig.stereo_bitrate),
    )

    storage_raw = data.get("storage") if isinstance(data.get("storage"), dict) else {}
    storage = StorageConfig(
        backend=str(os.environ.get("AUDIO_STORAGE_BACKEND") or storage_raw.get("backend") or "git").strip().lower(),
        public_base_url=str(os.environ.get("R2_PUBLIC_BASE_URL") or storage_raw.get("public_base_url") or "").strip(),
        bucket=str(os.environ.get("R2_BUCKET") or storage_raw.get("bucket") or "").strip(),
        key_prefix=str(storage_raw.get("key_prefix") or "episodes").strip("/"),
        github_repo=str(os.environ.get("PODCAST_GITHUB_REPO") or storage_raw.get("github_repo") or "").strip(),
        release_tag=str(os.environ.get("PODCAST_RELEASE_TAG") or storage_raw.get("release_tag") or "episodes-audio").strip(),
        zspace_profile=str(storage_raw.get("zspace_profile") or "default").strip(),
        zspace_dir=str(storage_raw.get("zspace_dir") or "").strip(),
    )

    return ChannelConfig(
        repo_dir=repo_dir,
        id=str(data.get("id") or ChannelConfig.id),
        title=str(data.get("title") or ChannelConfig.title),
        author=str(data.get("author") or ChannelConfig.author),
        description=str(data.get("description") or ChannelConfig.description),
        language=str(data.get("language") or ChannelConfig.language),
        site_base=str(data.get("site_base") or ChannelConfig.site_base).rstrip("/"),
        output_dir=str(data.get("output_dir") or "."),
        episodes_dir=str(data.get("episodes_dir") or "episodes"),
        feed_file=str(data.get("feed_file") or "feed.xml"),
        index_file=str(data.get("index_file") or "index.html"),
        cover_file=str(data.get("cover_file") or "cover.jpg"),
        guid_prefix=str(data.get("guid_prefix") or "daily-podcast-"),
        preferences_file=str(data.get("preferences_file") or "preferences.md"),
        history_file=str(data.get("history_file") or "history.md"),
        state_file=str(data.get("state_file") or ".state/built_hashes.json"),
        category=str(data.get("category") or "Technology"),
        explicit=bool(data.get("explicit", False)),
        tts=tts,
        audio=audio,
        storage=storage,
    )
