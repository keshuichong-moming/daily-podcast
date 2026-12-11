#!/usr/bin/env python3
"""《打瞌睡早报》Google 云盘音频永久归档脚本（30 TB 空间，免 OAuth 反复重登）。

设计原则：
1. 在线分发（GitHub Release，支持 HTTPS + Range 206 且不占 Git 历史体积）与冷归档分离；
2. 每期成品 `.mp3` 自动备份到 Google 云盘 `打瞌睡早报/音频归档`；
3. 优先走 `gdrive` CLI（若当前环境可用），后台 launchd 无人值守时复用独立 Chrome 9333
   新开专属标签页直传并在传完后仅关闭该页（绝不干扰其他任务）；
4. 幂等记录于 `.state/audio_archive_state.json`，已归档的不重复上传，归档异常绝不阻断主发布。
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from channel_config import load_channel_config, resolve_repo_dir  # noqa: E402
from sync_gdrive_drafts import ChromeDriveSession, DEFAULT_GDRIVE_CONFIG  # noqa: E402

TZ_BJ = datetime.timezone(datetime.timedelta(hours=8))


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
    return {"gdrive": {}}


def save_state(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def load_gdrive_archive_folder(cfg_path: Path) -> str:
    folder_id = DEFAULT_GDRIVE_CONFIG["audio_archive_folder_id"]
    if cfg_path.exists():
        try:
            raw = json.loads(cfg_path.read_text(encoding="utf-8"))
            arc = raw.get("archive") or {}
            gd = raw.get("gdrive") or {}
            if isinstance(arc, dict) and arc.get("gdrive_folder_id"):
                return str(arc["gdrive_folder_id"]).strip()
            if isinstance(gd, dict) and gd.get("audio_archive_folder_id"):
                return str(gd["audio_archive_folder_id"]).strip()
        except Exception:
            pass
    return folder_id


def archive_to_gdrive_cli(mp3_path: Path, folder_id: str) -> tuple[bool, str]:
    """若当前环境有可用 gdrive CLI，先查同名避免重复，再直接上传。"""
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
    """后台无人值守时，复用独立 Chrome 新开专属标签页上传至 Google 云盘，用完仅关自己那页。"""
    try:
        with ChromeDriveSession() as drive:
            page = drive._page
            assert page is not None
            url = f"https://drive.google.com/drive/folders/{folder_id}"
            existing = drive.list_url_items(url, wait_ms=3500)
            if any(mp3_path.name in (it.get("title", "") + it.get("raw", "")) for it in existing):
                return True, "already_in_gdrive"

            new_btn = page.locator(
                "button[guidedhelpid='new_menu_button'], button:has-text('新建'), button:has-text('New')"
            ).first
            new_btn.wait_for(state="visible", timeout=10000)
            new_btn.click()
            page.wait_for_timeout(800)

            upload_item = page.locator(
                "[role='menuitem']:has-text('上传文件'):not(:has-text('文件夹')), "
                "[role='menuitem']:has-text('文件上传'):not(:has-text('文件夹')), "
                "[role='menuitem']:has-text('File upload')"
            ).first
            upload_item.wait_for(state="visible", timeout=8000)
            with page.expect_file_chooser(timeout=10000) as fc_info:
                upload_item.click()
            fc_info.value.set_files(str(mp3_path))

            deadline = datetime.datetime.now().timestamp() + 120
            while datetime.datetime.now().timestamp() < deadline:
                page.wait_for_timeout(2000)
                body = page.locator("body").inner_text()
                if any(
                    k in body
                    for k in (
                        "上传已完成",
                        "1 项上传已完成",
                        "项上传已完成",
                        "已完成 1 项上传",
                        "1 upload complete",
                        "Uploads complete",
                    )
                ):
                    return True, "chrome_upload_ok"
                if mp3_path.name in body and (
                    "正在上传" not in body and "Uploading" not in body and "剩" not in body
                ):
                    return True, "chrome_listed_ok"
            return False, "网页上传超时(120s)"
    except Exception as e:
        return False, f"chrome_err:{type(e).__name__}:{str(e)[:120]}"


def _list_existing_gdrive_names_cli(folder_id: str) -> set[str]:
    gdrive_bin = shutil.which("gdrive")
    if not gdrive_bin:
        return set()
    try:
        res = subprocess.run(
            [gdrive_bin, "readonly", "ls", folder_id, "--json"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if res.returncode == 0 and res.stdout.strip():
            items = json.loads(res.stdout)
            if isinstance(items, list):
                return {str(it.get("name") or "") for it in items if isinstance(it, dict)}
    except Exception:
        pass
    return set()


def prune_old_local_mp3s(
    repo_dir: Path,
    channel,
    gd_state: dict[str, Any],
    retention_days: int = 30,
    dry_run: bool = False,
) -> list[str]:
    """安全清理满 N 天且已确认归档至 Google 云盘 + 已上 GitHub Release 的本地 MP3 缓存。

    四重安全门禁（缺一不可）：
    1. 未被 Git 追踪（绝不触碰早期 14 期 GitHub Pages 静态托管的老 MP3）；
    2. 已在外部存储 manifest（github-release）中登记有效远程 URL；
    3. 已在 `.state/audio_archive_state.json` 中确认归档至 Google 云盘；
    4. 文件期次日期与文件修改时间均严格早于 retention_days 天。
    删除本地 `.mp3` 时同步移除对应的临时触发标记 `.ready`，避免后台守护脚本误重做。
    """
    if retention_days <= 0:
        return []
    manifest_path = channel.state_path.parent / f"{channel.id}-audio-manifest.json"
    if not manifest_path.exists():
        return []
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if not isinstance(manifest, dict):
            return []
    except Exception:
        return []

    # 先验证 git 可用，若 git 不可用则放弃清理以防误删老期
    try:
        out = subprocess.check_output(
            ["/usr/bin/git", "-C", str(repo_dir), "ls-files", f"{channel.episodes_dir}/*.mp3"],
            text=True,
            timeout=5,
            stderr=subprocess.DEVNULL,
        )
        tracked_stems = {Path(line.strip()).stem for line in out.splitlines() if line.strip().endswith(".mp3")}
    except Exception as e:
        log(f"跳过本地旧 MP3 清理：无法校验 Git 追踪列表 ({e})")
        return []

    today_bj = datetime.datetime.now(TZ_BJ).date()
    cutoff_date = today_bj - datetime.timedelta(days=retention_days)
    cutoff_ts = time.time() - retention_days * 86400
    date_re = re.compile(r"^(20\d{2}-\d{2}-\d{2})(?:-[a-z0-9]+)?$", re.I)

    pruned: list[str] = []
    for mp3 in sorted(channel.episodes_path.glob("*.mp3")):
        stem = mp3.stem
        if stem in tracked_stems:
            continue
        m_item = manifest.get(stem)
        if not isinstance(m_item, dict) or m_item.get("backend") != "github-release" or not m_item.get("url"):
            continue
        gd_rec = gd_state.get(stem)
        if not isinstance(gd_rec, dict) or int(gd_rec.get("size") or 0) <= 1024:
            continue
        m_dt = date_re.match(stem)
        if not m_dt:
            continue
        try:
            ep_date = datetime.date.fromisoformat(m_dt.group(1))
        except ValueError:
            continue
        if ep_date >= cutoff_date:
            continue
        try:
            st = mp3.stat()
        except OSError:
            continue
        if st.st_mtime >= cutoff_ts:
            continue

        ready_file = channel.episodes_path / f"{stem}.ready"
        size_mb = st.st_size / (1024 * 1024)
        if dry_run:
            log(f"[dry-run] 可安全清理本地缓存 {mp3.name} ({size_mb:.2f} MB, 期次={ep_date}, 已上 Release 且已归档云盘)")
        else:
            mp3.unlink(missing_ok=True)
            ready_file.unlink(missing_ok=True)
            log(f"已安全清理满 {retention_days} 天本地缓存 {mp3.name} ({size_mb:.2f} MB，已保留 Release 播放源与 Google 云盘永久存档)")
        pruned.append(stem)

    return pruned


def main() -> int:
    parser = argparse.ArgumentParser(description="将播客 MP3 永久归档备份到 Google 云盘，并安全清理超期本地缓存")
    parser.add_argument("--repo-dir", default="", help="播客仓库根目录")
    parser.add_argument("--channel", default="", help="频道配置 JSON")
    parser.add_argument("--stem", action="append", default=[], help="指定归档的期次 stem（可多次传入）")
    parser.add_argument("--all", action="store_true", help="扫描并补齐全部尚未归档的本地 MP3")
    parser.add_argument(
        "--prune-days",
        type=int,
        default=int(os.environ.get("LOCAL_MP3_RETENTION_DAYS", "30")),
        help="自动清理已上 Release 且已归档云盘的本地 MP3 天数（默认 30，传 0 关闭）",
    )
    parser.add_argument("--prune-only", action="store_true", help="仅执行超期本地 MP3 清理，不触发上传")
    parser.add_argument("--dry-run", action="store_true", help="试运行清理逻辑（不实际删除文件）")
    args = parser.parse_args()

    repo_dir = resolve_repo_dir(args.repo_dir)
    cfg_rel = args.channel or os.environ.get("PODCAST_CHANNEL", "") or "channels/daily-open-source.json"
    cfg_path = Path(cfg_rel) if Path(cfg_rel).is_absolute() else (repo_dir / cfg_rel)
    channel = load_channel_config(repo_dir, str(cfg_path))
    gd_folder = load_gdrive_archive_folder(cfg_path)

    state_path = channel.state_path.parent / "audio_archive_state.json"
    state = load_state(state_path)
    state.pop("zspace", None)
    gd_state = state.setdefault("gdrive", {})

    targets: list[Path] = []
    if not args.prune_only:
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

    if targets:
        existing_remote = _list_existing_gdrive_names_cli(gd_folder)
        now_str = datetime.datetime.now(TZ_BJ).strftime("%Y-%m-%d %H:%M:%S+08")

        for mp3 in targets:
            stem = mp3.stem
            if stem in gd_state and gd_state[stem].get("size") == mp3.stat().st_size:
                continue
            if mp3.name in existing_remote:
                gd_state[stem] = {"archived_at": now_str, "size": mp3.stat().st_size, "detail": "already_in_gdrive"}
                save_state(state_path, state)
                log(f"Google 云盘已存在，跳过重复上传: {mp3.name}")
                continue
            ok, detail = archive_to_gdrive_cli(mp3, gd_folder)
            if not ok and (detail == "no_cli" or "RATE_LIMIT_EXCEEDED" in detail or "Quota exceeded" in detail):
                ok, detail = archive_to_gdrive_chrome(mp3, gd_folder)
            if ok:
                gd_state[stem] = {"archived_at": now_str, "size": mp3.stat().st_size, "detail": detail}
                save_state(state_path, state)
                log(f"Google 云盘归档成功: {mp3.name} ({detail})")
            else:
                log(f"Google 云盘归档暂跳过 {mp3.name}: {detail}")

    if args.prune_days > 0:
        prune_old_local_mp3s(
            repo_dir=repo_dir,
            channel=channel,
            gd_state=gd_state,
            retention_days=args.prune_days,
            dry_run=bool(args.dry_run),
        )

    return 0


if __name__ == "__main__":
    sys.exit(main())
