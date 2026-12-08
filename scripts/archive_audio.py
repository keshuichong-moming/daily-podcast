#!/usr/bin/env python3
"""《打瞌睡早报》双云盘音频永久归档脚本（Google 云盘 30 TB + 本地极空间 NAS）。

设计原则：
1. 在线分发（RSS / Apple Podcasts）与冷归档彻底解耦：在线分发走 GitHub Release（或极空间固定公网域名），
   不占 Git 仓库历史体积；本脚本负责把每期成品 `.mp3` 双保险永久备份到：
   - 去处 A：Google 云盘 `打瞌睡早报/音频归档`（30 TB 空间）；
   - 去处 B：本地极空间 NAS 个人空间 `/<pool>/my/data/打瞌睡早报/音频归档`（官方 `zspace-cli`）。
2. 幂等且永不阻断播客主发布：在 `.state/audio_archive_state.json` 记录每期已归档状态，
   已上传过的自动跳过；若某一端当前暂未授权（例如极空间 OAuth 过期）或临时断网，仅记录日志
   等待下次补传，绝不影响主流程发布。
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from channel_config import load_channel_config, resolve_repo_dir  # noqa: E402
from sync_gdrive_drafts import ChromeDriveSession, DEFAULT_GDRIVE_CONFIG  # noqa: E402

TZ_BJ = datetime.timezone(datetime.timedelta(hours=8))
ZSPACE_CLI_DEFAULT = Path.home() / ".gemini/config/skills/zspace-nas-agent-toolkit/scripts/zspace-cli"


def log(msg: str) -> None:
    now = datetime.datetime.now(TZ_BJ).strftime("%Y-%m-%d %H:%M:%S+08")
    print(f"[{now}] [audio-archive] {msg}", flush=True)


def load_state(path: Path) -> dict[str, Any]:
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {"gdrive": {}, "zspace": {}}


def save_state(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def load_archive_cfg(cfg_path: Path) -> dict[str, Any]:
    out = {
        "gdrive_folder_id": DEFAULT_GDRIVE_CONFIG["audio_archive_folder_id"],
        "zspace_profile": "default",
        "zspace_subdir": "打瞌睡早报/音频归档",
        "zspace_dir": "",
    }
    if cfg_path.exists():
        try:
            raw = json.loads(cfg_path.read_text(encoding="utf-8"))
            gd = raw.get("gdrive") or {}
            if isinstance(gd, dict) and gd.get("audio_archive_folder_id"):
                out["gdrive_folder_id"] = str(gd["audio_archive_folder_id"]).strip()
            arc = raw.get("archive") or {}
            if isinstance(arc, dict):
                for k in ("gdrive_folder_id", "zspace_profile", "zspace_subdir", "zspace_dir"):
                    if arc.get(k):
                        out[k] = str(arc[k]).strip()
        except Exception:
            pass
    return out


def archive_to_gdrive_cli(mp3_path: Path, folder_id: str) -> tuple[bool, str]:
    """若当前环境有可用 gdrive CLI（如在 Antigravity 内），直接秒传。"""
    gdrive_bin = shutil.which("gdrive")
    if not gdrive_bin:
        return False, "no_cli"
    res = subprocess.run(
        [gdrive_bin, "mutate", "upload", str(mp3_path), "--parent", folder_id, "--json"],
        capture_output=True,
        text=True,
        timeout=180,
    )
    if res.returncode == 0:
        return True, f"cli:{res.stdout.strip()[:120]}"
    return False, (res.stderr or res.stdout).strip()[:160]


def archive_to_gdrive_chrome(mp3_path: Path, folder_id: str) -> tuple[bool, str]:
    """脱离 Antigravity 时，复用独立 Chrome 9333 新标签页直接通过网页表单上传至 Google 云盘。"""
    try:
        with ChromeDriveSession() as drive:
            page = drive._page
            assert page is not None
            url = f"https://drive.google.com/drive/folders/{folder_id}"
            page.goto(url, wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(3500)
            if "accounts.google.com" in page.url:
                return False, "Google 云盘登录态失效"

            # 如果目标目录已存在同名文件则跳过重复上传
            existing = drive.list_url_items(url, wait_ms=2500)
            if any(mp3_path.name in (it.get("title", "") + it.get("raw", "")) for it in existing):
                return True, "already_in_gdrive"

            # 点击左上角「新建 / New」->「文件上传 / File upload」并交由 file chooser 选择本地 MP3
            new_btn = page.locator("button[guidedhelpid='new_menu_button'], button:has-text('新建'), button:has-text('New')").first
            new_btn.wait_for(state="visible", timeout=10000)
            new_btn.click()
            page.wait_for_timeout(800)

            upload_item = page.locator(
                "[role='menuitem']:has-text('文件上传'), [role='menuitem']:has-text('File upload')"
            ).first
            upload_item.wait_for(state="visible", timeout=6000)
            with page.expect_file_chooser(timeout=10000) as fc_info:
                upload_item.click()
            fc_info.value.set_files(str(mp3_path))

            # 等待右下角上传完成提示（或列表出现该文件名）
            deadline = datetime.datetime.now().timestamp() + 90
            while datetime.datetime.now().timestamp() < deadline:
                page.wait_for_timeout(2000)
                body = page.locator("body").inner_text()
                if any(k in body for k in ("上传已完成", "1 项上传已完成", "1 upload complete", "Uploads complete")):
                    return True, "chrome_upload_ok"
                if mp3_path.name in body and ("正在上传" not in body and "Uploading" not in body):
                    return True, "chrome_listed_ok"
            return False, "网页上传超时(90s)"
    except Exception as e:
        return False, f"chrome_err:{type(e).__name__}:{str(e)[:120]}"


def _zspace_run(zspace_bin: Path, profile: str, args: list[str], timeout: int = 45) -> dict[str, Any]:
    res = subprocess.run(
        [str(zspace_bin), "--profile", profile, *args],
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    raw = (res.stdout or res.stderr or "").strip()
    try:
        return json.loads(raw)
    except Exception:
        return {"ok": False, "error": {"code": "E_EXEC", "message": raw[:200]}}


def _resolve_zspace_target_dir(zspace_bin: Path, profile: str, cfg: dict[str, Any]) -> tuple[str | None, str]:
    """检查极空间登录状态并确定/创建归档目录。"""
    doc = _zspace_run(zspace_bin, profile, ["doctor"], timeout=25)
    if not doc.get("ok"):
        err = doc.get("error") or {}
        return None, f"{err.get('code', 'ERR')}: {err.get('message', '极空间未授权或暂不可达')}"

    target_dir = (cfg.get("zspace_dir") or "").strip().rstrip("/")
    if not target_dir:
        sp = _zspace_run(zspace_bin, profile, ["file", "space", "--params", "{}"], timeout=25)
        if not sp.get("ok"):
            return None, f"查询极空间存储池失败: {sp.get('error')}"
        spaces = (sp.get("data") or {}).get("personal_spaces") or []
        if not spaces:
            return None, "未在极空间发现可用个人空间存储池"
        first = spaces[0]
        base = first.get("path") if isinstance(first, dict) else str(first)
        base = str(base).rstrip("/")
        subdir = str(cfg.get("zspace_subdir") or "打瞌睡早报/音频归档").strip("/")
        target_dir = f"{base}/{subdir}"

    # 逐级确保目录存在（父目录不存在时创建）
    parts = [p for p in target_dir.split("/") if p]
    # 路径形如 /sata15/my/data/打瞌睡早报/音频归档，前 3 段为存储池个人根，从第 4 段起按需 mkdir
    if len(parts) > 3:
        cur = "/" + "/".join(parts[:3])
        for seg in parts[3:]:
            nxt = f"{cur}/{seg}"
            info = _zspace_run(zspace_bin, profile, ["file", "info", "--params", json.dumps({"path": nxt})], timeout=20)
            if not info.get("ok"):
                _zspace_run(
                    zspace_bin,
                    profile,
                    ["file", "mkdir", "--params", json.dumps({"parent": cur, "name": seg}, ensure_ascii=False), "--yes"],
                    timeout=20,
                )
            cur = nxt
    return target_dir, "ok"


def archive_to_zspace(mp3_path: Path, zspace_bin: Path, profile: str, target_dir: str) -> tuple[bool, str]:
    remote_path = f"{target_dir}/{mp3_path.name}"
    params = json.dumps({"local_path": mp3_path.name, "dest_path": remote_path, "overwrite": True}, ensure_ascii=False)
    res = subprocess.run(
        [
            str(zspace_bin),
            "--profile",
            profile,
            "--local-root",
            str(mp3_path.parent),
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
    if res.returncode == 0:
        return True, remote_path
    return False, (res.stderr or res.stdout).strip()[:180]


def main() -> int:
    parser = argparse.ArgumentParser(description="将播客 MP3 归档备份到 Google 云盘与极空间 NAS")
    parser.add_argument("--repo-dir", default="", help="播客仓库根目录")
    parser.add_argument("--channel", default="", help="频道配置 JSON")
    parser.add_argument("--stem", action="append", default=[], help="指定归档的期次 stem（可多次传入）")
    parser.add_argument("--all", action="store_true", help="扫描并补齐全部尚未归档的本地 MP3")
    parser.add_argument("--only", choices=("all", "gdrive", "zspace"), default="all", help="只归档到指定目标")
    args = parser.parse_args()

    repo_dir = resolve_repo_dir(args.repo_dir)
    cfg_rel = args.channel or os.environ.get("PODCAST_CHANNEL", "") or "channels/daily-open-source.json"
    cfg_path = Path(cfg_rel) if Path(cfg_rel).is_absolute() else (repo_dir / cfg_rel)
    channel = load_channel_config(repo_dir, str(cfg_path))
    arc_cfg = load_archive_cfg(cfg_path)

    state_path = channel.state_path.parent / "audio_archive_state.json"
    state = load_state(state_path)

    targets: list[Path] = []
    if args.stem:
        for s in args.stem:
            p = channel.episodes_path / f"{s}.mp3"
            if p.exists() and p.stat().st_size > 1024:
                targets.append(p)
    elif args.all:
        targets = sorted(
            [p for p in channel.episodes_path.glob("*.mp3") if p.stat().st_size > 1024],
            key=lambda p: p.name,
        )
    else:
        return 0

    if not targets:
        return 0

    now_str = datetime.datetime.now(TZ_BJ).strftime("%Y-%m-%d %H:%M:%S+08")

    # 1. Google 云盘归档（30 TB 空间）
    if args.only in ("all", "gdrive") and arc_cfg.get("gdrive_folder_id"):
        gd_folder = arc_cfg["gdrive_folder_id"]
        gd_state = state.setdefault("gdrive", {})
        for mp3 in targets:
            stem = mp3.stem
            if stem in gd_state and gd_state[stem].get("size") == mp3.stat().st_size:
                continue
            ok, detail = archive_to_gdrive_cli(mp3, gd_folder)
            if not ok and detail == "no_cli":
                ok, detail = archive_to_gdrive_chrome(mp3, gd_folder)
            if ok:
                gd_state[stem] = {"archived_at": now_str, "size": mp3.stat().st_size, "detail": detail}
                save_state(state_path, state)
                log(f"Google 云盘归档成功: {mp3.name} ({detail})")
            else:
                log(f"Google 云盘归档暂跳过 {mp3.name}: {detail}")

    # 2. 本地极空间 NAS 归档（官方 zspace-cli）
    if args.only in ("all", "zspace"):
        zspace_bin = Path(os.environ.get("ZSPACE_CLI_BIN") or ZSPACE_CLI_DEFAULT)
        zs_state = state.setdefault("zspace", {})
        need_zs = [m for m in targets if not (m.stem in zs_state and zs_state[m.stem].get("size") == m.stat().st_size)]
        if need_zs and zspace_bin.exists():
            target_dir, reason = _resolve_zspace_target_dir(zspace_bin, arc_cfg["zspace_profile"], arc_cfg)
            if not target_dir:
                log(f"极空间归档暂跳过（{reason}；重新授权 zspace-cli 后运行 --all 即可自动补齐）")
            else:
                for mp3 in need_zs:
                    ok, detail = archive_to_zspace(mp3, zspace_bin, arc_cfg["zspace_profile"], target_dir)
                    if ok:
                        zs_state[mp3.stem] = {"archived_at": now_str, "size": mp3.stat().st_size, "path": detail}
                        save_state(state_path, state)
                        log(f"极空间 NAS 归档成功: {mp3.name} -> {detail}")
                    else:
                        log(f"极空间 NAS 归档失败 {mp3.name}: {detail}")
        elif need_zs:
            log(f"未找到极空间官方 CLI ({zspace_bin})，跳过极空间归档")

    return 0


if __name__ == "__main__":
    sys.exit(main())
