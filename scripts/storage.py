#!/usr/bin/env python3
"""音频存储抽象层。

支持四种可配置后端：
1. `github-release`（推荐默认）：将新期 MP3 上传至同仓库 GitHub Release 资产（全球 HTTPS +
   HTTP Range 206，Apple Podcasts 原生流畅拖动，完全不占 `.git` 仓库历史体积），同时保留本地
   副本并无缝兼容早期已提交在 GitHub Pages 的老期音频（零断链）；
2. `zspace`：将 MP3 通过官方 `zspace-cli` 上传到极空间 NAS 静态 Web 目录，配合固定公网 HTTPS
   域名直连分发（原生支持 Range）；
3. `r2`：Cloudflare R2 对象存储；
4. `git`：传统模式，直接将 MP3 提交进 Git 仓库由 GitHub Pages 分发。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
import urllib.parse
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from channel_config import ChannelConfig

ZSPACE_CLI_DEFAULT = Path.home() / ".gemini/config/skills/zspace-nas-agent-toolkit/scripts/zspace-cli"


@dataclass
class AudioAsset:
    stem: str
    filename: str
    url: str
    size: int
    duration_sec: int | None = None
    local_path: Path | None = None


class AudioStorage(ABC):
    """音频存储后端抽象接口。"""

    @abstractmethod
    def exists(self, stem: str) -> bool:
        """判断某期音频是否已存在。"""

    @abstractmethod
    def publish(self, local_mp3: Path, stem: str, duration_sec: int) -> AudioAsset:
        """发布已合成的 MP3 音频并返回公开分发信息。"""

    @abstractmethod
    def list_assets(self) -> list[AudioAsset]:
        """列出当前频道全部可上架的音频资产（按 stem 降序）。"""


class GitLocalStorage(AudioStorage):
    """传统后端：将 MP3 保存在仓库 episodes/ 目录，由 GitHub Pages 直接提供 Range 访问。"""

    def __init__(self, channel: ChannelConfig):
        self.channel = channel
        self.episodes_dir = channel.episodes_path
        self.url_prefix = channel.episodes_url_prefix.rstrip("/")

    def _mp3_path(self, stem: str) -> Path:
        return self.episodes_dir / f"{stem}.mp3"

    def exists(self, stem: str) -> bool:
        p = self._mp3_path(stem)
        return p.exists() and p.stat().st_size > 1000

    def publish(self, local_mp3: Path, stem: str, duration_sec: int) -> AudioAsset:
        self.episodes_dir.mkdir(parents=True, exist_ok=True)
        dest = self._mp3_path(stem)
        if local_mp3.resolve() != dest.resolve():
            shutil.copy2(local_mp3, dest)
        return AudioAsset(
            stem=stem,
            filename=dest.name,
            url=f"{self.url_prefix}/{urllib.parse.quote(dest.name)}",
            size=dest.stat().st_size,
            duration_sec=duration_sec,
            local_path=dest,
        )

    def list_assets(self) -> list[AudioAsset]:
        if not self.episodes_dir.exists():
            return []
        mp3s = sorted(self.episodes_dir.glob("*.mp3"), key=lambda p: p.name, reverse=True)
        assets: list[AudioAsset] = []
        for p in mp3s:
            assets.append(
                AudioAsset(
                    stem=p.stem,
                    filename=p.name,
                    url=f"{self.url_prefix}/{urllib.parse.quote(p.name)}",
                    size=p.stat().st_size,
                    duration_sec=None,
                    local_path=p,
                )
            )
        return assets


class _ManifestBackedStorage(AudioStorage):
    """带本地 manifest 记录的外部存储基类，自动无缝兼容历史 GitLocalStorage 老期不断链。"""

    def __init__(self, channel: ChannelConfig):
        self.channel = channel
        self.episodes_dir = channel.episodes_path
        self.legacy_url_prefix = channel.episodes_url_prefix.rstrip("/")
        self.manifest_path = channel.state_path.parent / f"{channel.id}-audio-manifest.json"

    def _load_manifest(self) -> dict[str, dict[str, Any]]:
        if self.manifest_path.exists():
            try:
                data = json.loads(self.manifest_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
            except Exception:
                return {}
        return {}

    def _save_manifest(self, data: dict[str, dict[str, Any]]) -> None:
        self.manifest_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.manifest_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.manifest_path)

    def _git_tracked_mp3_stems(self) -> set[str]:
        """仅把已提交到 Git 的历史老期当作 GitHub Pages 兜底项，避免未入库本地新 MP3 误发死链。"""
        try:
            out = subprocess.check_output(
                ["/usr/bin/git", "-C", str(self.channel.repo_dir), "ls-files", f"{self.channel.episodes_dir}/*.mp3"],
                text=True,
                timeout=5,
                stderr=subprocess.DEVNULL,
            )
            return {Path(line.strip()).stem for line in out.splitlines() if line.strip().endswith(".mp3")}
        except Exception:
            return set()

    def exists(self, stem: str) -> bool:
        if stem in self._load_manifest():
            return True
        if stem in self._git_tracked_mp3_stems():
            p = self.episodes_dir / f"{stem}.mp3"
            return p.exists() and p.stat().st_size > 1000
        return False

    def list_assets(self) -> list[AudioAsset]:
        manifest = self._load_manifest()
        assets_by_stem: dict[str, AudioAsset] = {}

        # 1. 先加载历史已提交在 GitHub Pages 的老期（不断链）
        tracked = self._git_tracked_mp3_stems()
        if self.episodes_dir.exists():
            for p in self.episodes_dir.glob("*.mp3"):
                if p.stem in tracked and p.stat().st_size > 1000:
                    assets_by_stem[p.stem] = AudioAsset(
                        stem=p.stem,
                        filename=p.name,
                        url=f"{self.legacy_url_prefix}/{urllib.parse.quote(p.name)}",
                        size=p.stat().st_size,
                        duration_sec=None,
                        local_path=p,
                    )

        # 2. 用外部存储 manifest 覆盖/追加（新期与已迁移老期优先走外部高速直链）
        for stem, item in manifest.items():
            if not isinstance(item, dict) or not item.get("url"):
                continue
            fname = str(item.get("filename") or f"{stem}.mp3")
            local_p = self.episodes_dir / fname
            assets_by_stem[stem] = AudioAsset(
                stem=stem,
                filename=fname,
                url=str(item["url"]),
                size=int(item["size"]),
                duration_sec=int(item["duration_sec"]) if item.get("duration_sec") else None,
                local_path=local_p if local_p.exists() else None,
            )

        return [assets_by_stem[k] for k in sorted(assets_by_stem.keys(), reverse=True)]


class GitHubReleaseStorage(_ManifestBackedStorage):
    """推荐后端：MP3 上传至同仓库 GitHub Release 资产，完全不占 `.git` 历史体积。

    优势：
    - 0 元无限流量、全球 CDN 强制 HTTPS、原生支持 HTTP 206 Range 拖动，Apple Podcasts 实测流畅；
    - 每个 Release 支持 1000 个音频资产（够日更近 3 年），单文件上限 2 GB；
    - 本地仍保留 `episodes/<stem>.mp3` 便于试听与双云盘归档，但不进入 Git 仓库。
    """

    def __init__(self, channel: ChannelConfig):
        super().__init__(channel)
        self.repo = channel.storage.github_repo or self._infer_github_repo()
        self.release_tag = channel.storage.release_tag or "episodes-audio"
        self.gh_bin = shutil.which("gh") or "/Users/admin/.local/bin/gh"

    def _infer_github_repo(self) -> str:
        try:
            url = subprocess.check_output(
                ["/usr/bin/git", "-C", str(self.channel.repo_dir), "remote", "get-url", "origin"],
                text=True,
                timeout=5,
            ).strip()
            url = url.removesuffix(".git")
            if "github.com/" in url:
                return url.split("github.com/", 1)[1].strip("/")
            if "github.com:" in url:
                return url.split("github.com:", 1)[1].strip("/")
        except Exception:
            pass
        return "keshuichong-moming/daily-podcast"

    def _run_gh_with_retry(
        self,
        cmd: list[str],
        timeout: int = 30,
        attempts: int = 4,
        base_delay: float = 2.5,
    ) -> subprocess.CompletedProcess[str]:
        """带指数退避重试的 gh 调用，抵御跨代理瞬时 connection reset / TLS 抖动。"""
        last_res: subprocess.CompletedProcess[str] | None = None
        last_exc: Exception | None = None
        for i in range(max(1, attempts)):
            try:
                res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
                last_res = res
                if res.returncode == 0:
                    return res
                err_low = (res.stderr or "").lower()
                # 明确 404 / release not found 不必反复重试 view
                if "release not found" in err_low or "http 404" in err_low:
                    return res
            except Exception as e:
                last_exc = e
            if i + 1 < attempts:
                time.sleep(base_delay * (i + 1))
        if last_res is not None:
            return last_res
        raise RuntimeError(f"执行 gh 命令异常: {last_exc}")

    def _ensure_release_exists(self) -> None:
        check = self._run_gh_with_retry(
            [self.gh_bin, "release", "view", self.release_tag, "--repo", self.repo],
            timeout=25,
            attempts=4,
            base_delay=2.0,
        )
        if check.returncode == 0:
            return
        err_low = (check.stderr or "").lower()
        if "release not found" not in err_low and "http 404" not in err_low:
            raise RuntimeError(
                f"查询 GitHub Release ({self.release_tag}) 网络失败: {check.stderr.strip()[:220]}"
            )
        create = self._run_gh_with_retry(
            [
                self.gh_bin,
                "release",
                "create",
                self.release_tag,
                "--repo",
                self.repo,
                "--title",
                "《打瞌睡早报》播客音频分发库",
                "--notes",
                "自动托管每日播客 MP3 音频资产（不占用 Git 仓库历史体积，专供 RSS 与 Apple Podcasts 高速直连播放）。",
            ],
            timeout=35,
            attempts=4,
            base_delay=2.5,
        )
        if create.returncode != 0 and "already_exists" not in (create.stderr or "").lower():
            raise RuntimeError(f"创建 GitHub Release ({self.release_tag}) 失败: {create.stderr.strip()[:220]}")

    def publish(self, local_mp3: Path, stem: str, duration_sec: int) -> AudioAsset:
        if not Path(self.gh_bin).exists():
            raise RuntimeError(f"未找到 gh CLI ({self.gh_bin})，无法上传音频至 GitHub Release")

        self.episodes_dir.mkdir(parents=True, exist_ok=True)
        dest = self.episodes_dir / f"{stem}.mp3"
        if local_mp3.resolve() != dest.resolve():
            shutil.copy2(local_mp3, dest)

        self._ensure_release_exists()
        up = self._run_gh_with_retry(
            [
                self.gh_bin,
                "release",
                "upload",
                self.release_tag,
                str(dest),
                "--repo",
                self.repo,
                "--clobber",
            ],
            timeout=180,
            attempts=5,
            base_delay=3.0,
        )
        if up.returncode != 0:
            raise RuntimeError(f"上传 {dest.name} 至 GitHub Release 失败: {up.stderr.strip()[:240]}")

        size = dest.stat().st_size
        url = (
            f"https://github.com/{self.repo}/releases/download/"
            f"{urllib.parse.quote(self.release_tag)}/{urllib.parse.quote(dest.name)}"
        )
        manifest = self._load_manifest()
        manifest[stem] = {
            "filename": dest.name,
            "url": url,
            "size": size,
            "duration_sec": duration_sec,
            "backend": "github-release",
            "release_tag": self.release_tag,
        }
        self._save_manifest(manifest)
        return AudioAsset(
            stem=stem,
            filename=dest.name,
            url=url,
            size=size,
            duration_sec=duration_sec,
            local_path=dest,
        )


class ZSpaceNginxStorage(_ManifestBackedStorage):
    """极空间 NAS 静态直连后端（需要极空间已绑定固定公网 HTTPS 域名指向 Nginx 静态目录）。"""

    def __init__(self, channel: ChannelConfig):
        super().__init__(channel)
        self.zspace_bin = Path(os.environ.get("ZSPACE_CLI_BIN") or ZSPACE_CLI_DEFAULT)
        self.profile = channel.storage.zspace_profile or "default"
        self.remote_dir = channel.storage.zspace_dir.rstrip("/")
        self.public_base = channel.storage.public_base_url.rstrip("/")

    def publish(self, local_mp3: Path, stem: str, duration_sec: int) -> AudioAsset:
        if not (self.remote_dir and self.public_base):
            raise RuntimeError("启用 zspace 分发后端需要配置 storage.zspace_dir 与固定公网 HTTPS 域名 storage.public_base_url")
        if not self.zspace_bin.exists():
            raise RuntimeError(f"未找到极空间官方 CLI: {self.zspace_bin}")

        self.episodes_dir.mkdir(parents=True, exist_ok=True)
        dest = self.episodes_dir / f"{stem}.mp3"
        if local_mp3.resolve() != dest.resolve():
            shutil.copy2(local_mp3, dest)

        remote_path = f"{self.remote_dir}/{dest.name}"
        params = json.dumps({"local_path": dest.name, "dest_path": remote_path, "overwrite": True}, ensure_ascii=False)
        res = subprocess.run(
            [
                str(self.zspace_bin),
                "--profile",
                self.profile,
                "--local-root",
                str(self.episodes_dir),
                "file",
                "upload",
                "--params",
                params,
                "--yes",
            ],
            capture_output=True,
            text=True,
            timeout=180,
        )
        if res.returncode != 0:
            raise RuntimeError(f"上传至极空间失败: {(res.stderr or res.stdout).strip()[:240]}")

        size = dest.stat().st_size
        url = f"{self.public_base}/{urllib.parse.quote(dest.name)}"
        manifest = self._load_manifest()
        manifest[stem] = {
            "filename": dest.name,
            "url": url,
            "size": size,
            "duration_sec": duration_sec,
            "backend": "zspace",
            "remote_path": remote_path,
        }
        self._save_manifest(manifest)
        return AudioAsset(
            stem=stem,
            filename=dest.name,
            url=url,
            size=size,
            duration_sec=duration_sec,
            local_path=dest,
        )


class CloudflareR2Storage(_ManifestBackedStorage):
    """预留后端：将 MP3 上传到 Cloudflare R2，仅在仓库 manifest 保存元数据。"""

    def __init__(self, channel: ChannelConfig):
        super().__init__(channel)
        self.endpoint_url = os.environ.get("R2_ENDPOINT_URL", "").strip()
        self.bucket = os.environ.get("R2_BUCKET", "").strip() or channel.storage.bucket
        self.public_base = (
            os.environ.get("R2_PUBLIC_BASE_URL", "").strip() or channel.storage.public_base_url
        ).rstrip("/")
        self.key_prefix = channel.storage.key_prefix.strip("/")

    def _s3_client(self):
        try:
            import boto3  # type: ignore
        except ImportError as e:
            raise RuntimeError("启用 Cloudflare R2 存储需要安装 boto3（pip install boto3）。") from e
        ak = os.environ.get("R2_ACCESS_KEY_ID", "").strip()
        sk = os.environ.get("R2_SECRET_ACCESS_KEY", "").strip()
        if not (self.endpoint_url and self.bucket and self.public_base and ak and sk):
            raise RuntimeError("Cloudflare R2 配置不完整，请检查 R2_* 环境变量。")
        return boto3.client(
            "s3",
            endpoint_url=self.endpoint_url,
            aws_access_key_id=ak,
            aws_secret_access_key=sk,
            region_name="auto",
        )

    def publish(self, local_mp3: Path, stem: str, duration_sec: int) -> AudioAsset:
        filename = f"{stem}.mp3"
        key = f"{self.key_prefix}/{filename}" if self.key_prefix else filename
        client = self._s3_client()
        client.upload_file(
            str(local_mp3),
            self.bucket,
            key,
            ExtraArgs={"ContentType": "audio/mpeg", "CacheControl": "public, max-age=31536000"},
        )
        size = local_mp3.stat().st_size
        url = f"{self.public_base}/{urllib.parse.quote(key)}"
        manifest = self._load_manifest()
        manifest[stem] = {
            "filename": filename,
            "url": url,
            "size": size,
            "duration_sec": duration_sec,
            "backend": "r2",
        }
        self._save_manifest(manifest)
        return AudioAsset(
            stem=stem,
            filename=filename,
            url=url,
            size=size,
            duration_sec=duration_sec,
            local_path=None,
        )


def create_audio_storage(channel: ChannelConfig) -> AudioStorage:
    """根据频道配置构造对应存储后端。"""
    backend = channel.storage.backend
    if backend in ("github-release", "gh-release", "release"):
        return GitHubReleaseStorage(channel)
    if backend in ("zspace", "nas"):
        return ZSpaceNginxStorage(channel)
    if backend == "r2":
        return CloudflareR2Storage(channel)
    return GitLocalStorage(channel)
