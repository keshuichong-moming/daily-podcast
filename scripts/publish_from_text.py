#!/usr/bin/env python3
"""从 Gemini 任务模式抓取文本或本地写稿文本解析落盘、免费配音并推送上架。

特性：
1. 强容错解析：支持从整段对话或纯回复文本中提取最后一个合法的定界区块：
   - 可选日期标记：===PODCAST_DATE:YYYY-MM-DD===
   - 口播稿：===SCRIPT_START=== ... ===SCRIPT_END===
   - 节目笔记：===NOTES_START=== ... ===NOTES_END===
   - 去重记录 JSON：===HISTORY_JSON_START=== ... ===HISTORY_JSON_END===
2. 质量与防重校验：校验目标日期一致（防止误抓前一天旧稿）、口播稿字数达标、notes.md 非空且含正文。
3. 零费用护栏：默认强制 ALLOW_WTL_FALLBACK=false，配音仅使用 Google 官方免费 Gemini TTS 与免费 Edge-TTS，
   绝不静默调用任何付费 API。
4. 幂等安全：若当天 MP3 与口播稿已存在且未传 --force，直接跳过。
5. 自动发布：落盘后调用 scripts/daily_podcast_build.py，并自动 git pull --rebase + commit + push (HTTP/1.1)。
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

from channel_config import load_channel_config, resolve_repo_dir  # noqa: E402
from generate_script import (  # noqa: E402
    TZ_BJ,
    normalize_notes,
    sanitize_spoken_script,
    update_history_md,
)


def log(msg: str) -> None:
    ts = datetime.datetime.now(TZ_BJ).strftime("%Y-%m-%d %H:%M:%S+08")
    print(f"[{ts}] {msg}", flush=True)


def extract_last_block(raw: str, tag_prefix: str, start_suffix: str, end_suffix: str) -> str:
    """提取最后一个非空定界区块，兼容 [[TAG]] 与 ={1,3}TAG={1,3}（适配 Gemini Highlight 渲染）。"""
    start_pat = rf"(?:\[\[{re.escape(tag_prefix)}_{re.escape(start_suffix)}\]\]|=+ ?{re.escape(tag_prefix)}_{re.escape(start_suffix)} ?=+)"
    end_pat = rf"(?:\[\[{re.escape(tag_prefix)}_{re.escape(end_suffix)}\]\]|=+ ?{re.escape(tag_prefix)}_{re.escape(end_suffix)} ?=+)"
    pattern = re.compile(start_pat + r"(.*?)" + end_pat, flags=re.S)
    matches = [m.group(1).strip() for m in pattern.finditer(raw) if m.group(1).strip()]
    return matches[-1] if matches else ""


def extract_podcast_date(raw: str) -> str:
    """提取最后一个 PODCAST_DATE:YYYY-MM-DD 标记中的日期（兼容 [[...]] 与 =...=）。"""
    matches = re.findall(r"(?:\[\[|=+\s*)PODCAST_DATE\s*[:：]\s*(\d{4}-\d{2}-\d{2})(?:\]\]|\s*=+)", raw)
    return matches[-1] if matches else ""


def parse_structured_text(raw: str, target_date: str) -> tuple[str, str, str, dict[str, Any]]:
    """解析定界文本，返回 (detected_date, script, notes, history_obj)。"""
    detected_date = extract_podcast_date(raw)
    script_raw = (
        extract_last_block(raw, "SCRIPT", "BEGIN", "END")
        or extract_last_block(raw, "SCRIPT", "START", "END")
    )
    notes_raw = (
        extract_last_block(raw, "NOTES", "BEGIN", "END")
        or extract_last_block(raw, "NOTES", "START", "END")
    )
    hist_raw = (
        extract_last_block(raw, "HISTORY_JSON", "BEGIN", "END")
        or extract_last_block(raw, "HISTORY_JSON", "START", "END")
    )

    script = sanitize_spoken_script(script_raw)
    hist_obj: dict[str, Any] = {}
    if hist_raw:
        cleaned_json = re.sub(r"^```(?:json)?\s*|\s*```$", "", hist_raw.strip(), flags=re.S)
        try:
            parsed = json.loads(cleaned_json)
            if isinstance(parsed, dict):
                hist_obj = parsed
        except Exception:
            hist_obj = {}

    fallback_title = str(hist_obj.get("title") or f"每日开源播客 {target_date}").strip()
    notes = normalize_notes(notes_raw, target_date, fallback_title)
    first_line = notes.splitlines()[0].lstrip("#").strip() if notes.splitlines() else ""
    if first_line:
        hist_obj["title"] = first_line
    return detected_date, script, notes, hist_obj


def notes_body_length(notes: str) -> int:
    """计算 notes.md 去除首行标题后的正文非空字符数。"""
    lines = notes.splitlines()
    body = "\n".join(lines[1:]) if len(lines) > 1 else ""
    return len(re.sub(r"\s+", "", body))


def run_cmd(cmd: list[str], cwd: Path, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, cwd=str(cwd), env=env, text=True, capture_output=True)


def git_commit_and_push(repo_dir: Path, target_date: str) -> int:
    """提交更新后的播客文件并重试推送到 GitHub main 分支。"""
    add_targets = ["episodes", "history.md", "feed.xml", "index.html", ".state"]
    existing_targets = [p for p in add_targets if (repo_dir / p).exists()]
    if existing_targets:
        r_add = run_cmd(["/usr/bin/git", "add", "--", *existing_targets], cwd=repo_dir)
        if r_add.returncode != 0:
            log(f"git add 失败: {r_add.stderr.strip()}")
            return 1

    diff_check = run_cmd(["/usr/bin/git", "diff", "--cached", "--quiet"], cwd=repo_dir)
    if diff_check.returncode == 1:
        r_commit = run_cmd(
            ["/usr/bin/git", "commit", "-m", f"chore(podcast): publish daily episode ({target_date})"],
            cwd=repo_dir,
        )
        if r_commit.returncode != 0:
            log(f"git commit 失败: {r_commit.stderr.strip()}")
            return 1
        log(f"已提交本地更新: {target_date}")
    else:
        log("没有需要新提交的播客变更，检查是否有未推送提交")

    ahead_res = run_cmd(["/usr/bin/git", "rev-list", "--count", "@{u}..HEAD"], cwd=repo_dir)
    ahead = int((ahead_res.stdout or "0").strip() or "0") if ahead_res.returncode == 0 else 1
    if ahead <= 0:
        log("本地与远程已同步，无需推送")
        return 0

    push_env = dict(os.environ)
    push_env["GIT_TERMINAL_PROMPT"] = "0"

    for attempt in range(1, 4):
        r_pull = run_cmd(
            ["/usr/bin/git", "-c", "http.version=HTTP/1.1", "pull", "--rebase", "origin", "main"],
            cwd=repo_dir,
            env=push_env,
        )
        if r_pull.returncode != 0:
            log(f"git pull --rebase 失败 (attempt {attempt}/3): {r_pull.stderr.strip()}")
            time.sleep(3 * attempt)
            continue

        r_push = run_cmd(
            ["/usr/bin/git", "-c", "http.version=HTTP/1.1", "push", "origin", "main"],
            cwd=repo_dir,
            env=push_env,
        )
        if r_push.returncode == 0:
            log(f"成功推送到 GitHub main (attempt {attempt}/3)")
            return 0
        log(f"git push 失败 (attempt {attempt}/3): {r_push.stderr.strip()}")
        time.sleep(3 * attempt)

    log("错误：连续 3 次推送 GitHub 失败")
    return 1


def main() -> int:
    parser = argparse.ArgumentParser(description="解析播客定界文本、免费合成音频并自动推送 GitHub Pages")
    parser.add_argument("--input", required=True, help="包含定界区块的文本文件路径（传 '-' 表示从 stdin 读取）")
    parser.add_argument("--date", default="", help="目标北京时间日期 YYYY-MM-DD（默认今天）")
    parser.add_argument("--repo-dir", default="", help="仓库根目录（默认自动定位）")
    parser.add_argument("--channel", default="", help="频道配置文件路径")
    parser.add_argument("--force", action="store_true", help="即使当天期次已存在也强制覆盖并重合成")
    parser.add_argument("--allow-date-mismatch", action="store_true", help="允许文本内 PODCAST_DATE 与 --date 不一致")
    parser.add_argument("--min-chars", type=int, default=1500, help="口播稿最低非空字数校验阈值（默认 1500）")
    parser.add_argument("--min-notes-chars", type=int, default=60, help="节目笔记正文最低字符数（默认 60）")
    parser.add_argument("--allow-wtl-fallback", action="store_true", help="允许启用梧桐林付费兜底（默认关闭，严格零付费）")
    parser.add_argument("--dry-run", action="store_true", help="仅解析校验并打印结果，不落盘、不配音、不推送")
    parser.add_argument("--no-tts", action="store_true", help="仅落盘文稿与历史记录，跳过音频合成与推送")
    parser.add_argument("--no-push", action="store_true", help="完成音频合成与 RSS 更新，但跳过 git commit/push")
    args = parser.parse_args()

    repo_dir = resolve_repo_dir(args.repo_dir)
    channel = load_channel_config(repo_dir, args.channel or None)
    target_date = args.date.strip() or datetime.datetime.now(TZ_BJ).strftime("%Y-%m-%d")
    datetime.date.fromisoformat(target_date)

    script_path = channel.episodes_path / f"{target_date}-script.txt"
    notes_path = channel.episodes_path / f"{target_date}-notes.md"
    mp3_path = channel.episodes_path / f"{target_date}.mp3"

    if not args.dry_run and not args.force and script_path.exists() and mp3_path.exists() and mp3_path.stat().st_size > 1000:
        log(f"当天期次已存在且音频完整，幂等跳过：{target_date}（如需覆盖请传 --force）")
        return 0

    if args.input == "-":
        raw_text = sys.stdin.read()
    else:
        in_path = Path(args.input).expanduser().resolve()
        if not in_path.exists():
            log(f"错误：输入文件不存在：{in_path}")
            return 1
        raw_text = in_path.read_text(encoding="utf-8")

    detected_date, script, notes, hist_obj = parse_structured_text(raw_text, target_date)
    if detected_date and detected_date != target_date and not args.allow_date_mismatch:
        log(f"错误：文稿内标记日期为 {detected_date}，与目标日期 {target_date} 不一致，已中止以免误发旧期")
        return 2

    script_chars = len(re.sub(r"\s+", "", script))
    notes_chars = notes_body_length(notes)
    title = str(hist_obj.get("title") or f"每日开源播客 {target_date}").strip()

    if script_chars < args.min_chars:
        log(f"错误：口播稿字数过短（{script_chars} < {args.min_chars}），或未解析到 ===SCRIPT_START=== 区块")
        return 3

    if notes_chars < args.min_notes_chars or not notes.startswith("# "):
        log(f"错误：节目笔记正文过短或缺失（{notes_chars} < {args.min_notes_chars}），拒绝写入空笔记")
        return 4

    if script_chars > 4500:
        log(f"提示：口播稿字数偏长（{script_chars} 字，预计超过 15 分钟），仍继续处理")

    summary = {
        "target_date": target_date,
        "detected_date": detected_date or "(未显式标记)",
        "title": title,
        "script_chars": script_chars,
        "notes_body_chars": notes_chars,
        "projects_count": len(hist_obj.get("projects") or []) if isinstance(hist_obj.get("projects"), list) else 0,
        "news_count": len(hist_obj.get("news") or []) if isinstance(hist_obj.get("news"), list) else 0,
    }
    if args.dry_run:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0

    channel.episodes_path.mkdir(parents=True, exist_ok=True)
    script_path.write_text(script + "\n", encoding="utf-8")
    notes_path.write_text(notes, encoding="utf-8")
    projects = hist_obj.get("projects") if isinstance(hist_obj.get("projects"), list) else []
    news_list = hist_obj.get("news") if isinstance(hist_obj.get("news"), list) else []
    update_history_md(
        channel.history_path,
        target_date=target_date,
        title=title,
        projects=projects,
        news_items=news_list,
    )
    log(
        f"文稿已落盘：{script_path.name}（{script_chars} 字）、{notes_path.name}（标题：{title}），"
        f"并更新 {channel.history_path.name}"
    )

    if args.no_tts:
        return 0

    build_env = dict(os.environ)
    build_env["REPO_DIR"] = str(repo_dir)
    if args.channel:
        build_env["PODCAST_CHANNEL"] = args.channel
    build_env["ALLOW_WTL_FALLBACK"] = "true" if args.allow_wtl_fallback else "false"

    build_cmd = [sys.executable, str(SCRIPT_DIR / "daily_podcast_build.py"), "--only-stem", target_date]
    if args.force:
        build_cmd.append("--force")

    log(f"开始合成音频并更新 RSS（付费兜底={build_env['ALLOW_WTL_FALLBACK']}）...")
    r_build = subprocess.run(build_cmd, cwd=str(repo_dir), env=build_env)
    if r_build.returncode != 0:
        log(f"错误：音频构建失败（退出码 {r_build.returncode}）")
        return r_build.returncode

    if args.no_push:
        log("已指定 --no-push，跳过 Git 提交与推送")
        return 0

    return git_commit_and_push(repo_dir, target_date)


if __name__ == "__main__":
    sys.exit(main())
