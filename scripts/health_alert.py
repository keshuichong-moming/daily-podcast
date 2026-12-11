#!/usr/bin/env python3
"""《打瞌睡早报》早 8 点缺更静默兜底提醒脚本。

设计原则：
1. 正常全绿零打扰：
   - 北京时间 08:00 之前直接静默退出；
   - 北京时间 08:00 及之后若当日双更（每日快报 + 好物专题）均已构建且已写入 feed.xml，同样直接静默退出（不启动 Chrome、不发任何通知）。
2. 缺更才提醒（每天最多 1 次，去重记录于 `.state/health_alert_state.json`）：
   - 发送一条 macOS 系统通知中心横幅（非模态弹窗，绝不阻塞操作）；
   - 通过独立 Chrome 9333 新开专属标签页给本人 Gmail（keshuichongkeshui@gmail.com）发一封简短提醒邮件，附上缺漏栏目与最近日志片段，发完立即关闭自己那页（若当前环境有 `gmail` CLI 则优先用 CLI）。
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import shutil
import subprocess
import sys
import urllib.parse
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from aistudio_web_tts import _goto_with_retry  # noqa: E402
from channel_config import load_channel_config, resolve_repo_dir  # noqa: E402
from sync_gdrive_drafts import ChromeDriveSession, _legacy_episode_slot, has_built_episode  # noqa: E402

TZ_BJ = datetime.timezone(datetime.timedelta(hours=8))
DEFAULT_ALERT_EMAIL = "keshuichongkeshui@gmail.com"
DEFAULT_LOG_PATH = Path.home() / "Library/Logs/daily-podcast-autopush.log"


def log(msg: str) -> None:
    now = datetime.datetime.now(TZ_BJ).strftime("%Y-%m-%d %H:%M:%S+08")
    print(f"[{now}] [health-alert] {msg}", flush=True)


def load_alert_state(path: Path) -> dict[str, Any]:
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {"sent": {}}


def save_alert_state(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def check_published_slots(channel, date_str: str) -> tuple[list[str], list[str]]:
    """返回 (已发布栏目列表, 缺失栏目列表)。必须同时满足已构建音频且已出现在本地 feed.xml。"""
    feed_text = ""
    if channel.feed_path.exists():
        try:
            feed_text = channel.feed_path.read_text(encoding="utf-8", errors="replace")
        except Exception:
            pass

    legacy_slot = _legacy_episode_slot(channel, date_str)
    ok_slots: list[str] = []
    missing_slots: list[str] = []

    for slot in ("kuaibao", "haowu"):
        stem = f"{date_str}-{slot}"
        built = has_built_episode(channel, stem) and (stem in feed_text)
        if not built and legacy_slot == slot:
            built = has_built_episode(channel, date_str) and (f"{channel.guid_prefix}{date_str}</guid>" in feed_text)
        if built:
            ok_slots.append(slot)
        else:
            missing_slots.append(slot)
    return ok_slots, missing_slots


def read_recent_log_lines(log_path: Path, max_lines: int = 8) -> str:
    if not log_path.exists():
        return "（未找到守护日志文件）"
    try:
        lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
        tail = [ln.strip() for ln in lines[-max_lines:] if ln.strip()]
        return "\n".join(tail) if tail else "（日志为空）"
    except Exception:
        return "（读取日志失败）"


def send_macos_notification(title: str, subtitle: str, message: str) -> bool:
    """发送 macOS 通知中心横幅（非模态，无按钮阻塞）。"""
    def _esc(s: str) -> str:
        return s.replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")

    script = (
        f'display notification "{_esc(message[:180])}" '
        f'with title "{_esc(title)}" subtitle "{_esc(subtitle)}"'
    )
    try:
        res = subprocess.run(["/usr/bin/osascript", "-e", script], capture_output=True, text=True, timeout=8)
        return res.returncode == 0
    except Exception:
        return False


def send_email_via_cli(to_addr: str, subject: str, body: str) -> tuple[bool, str]:
    gmail_bin = shutil.which("gmail")
    if not gmail_bin:
        return False, "no_cli"
    try:
        res = subprocess.run(
            [gmail_bin, "send", "--to", to_addr, "--subject", subject, "--body", body],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if res.returncode == 0:
            return True, "gmail_cli_ok"
        return False, (res.stderr or res.stdout).strip()[:120]
    except Exception as e:
        return False, f"cli_err:{type(e).__name__}"


def send_email_via_chrome(to_addr: str, subject: str, body: str) -> tuple[bool, str]:
    """通过独立 Chrome 9333 新开专属标签页走 Gmail 网页发信，发完立即关闭自己那页。"""
    params = urllib.parse.urlencode({"view": "cm", "fs": "1", "to": to_addr, "su": subject, "body": body})
    compose_url = f"https://mail.google.com/mail/u/0/?{params}"
    try:
        with ChromeDriveSession() as sess:
            page = sess._page
            assert page is not None
            _goto_with_retry(page, compose_url, attempts=3, timeout_ms=30000)
            page.wait_for_timeout(4500)
            if "accounts.google.com" in page.url:
                return False, "gmail_not_logged_in"

            send_btn = page.locator(
                "div[role='button'][data-tooltip^='发送'], "
                "div[role='button'][aria-label^='发送'], "
                "div[role='button'][data-tooltip^='Send'], "
                "div[role='button'][aria-label^='Send']"
            ).first
            send_btn.wait_for(state="visible", timeout=15000)
            send_btn.click()

            # 等待发信确认提示，避免关闭过快导致邮件留在草稿箱
            for _ in range(12):
                page.wait_for_timeout(1000)
                txt = (page.locator("body").inner_text() or "")
                if any(k in txt for k in ("邮件已发送", "Message sent", "查看邮件", "View message")):
                    return True, "gmail_chrome_ok"
                if "view=cm" not in page.url:
                    return True, "gmail_chrome_redirect_ok"
            return True, "gmail_chrome_clicked"
    except Exception as e:
        return False, f"chrome_err:{type(e).__name__}:{str(e)[:120]}"


def main() -> int:
    parser = argparse.ArgumentParser(description="《打瞌睡早报》早 8 点缺更静默兜底检查与提醒")
    parser.add_argument("--repo-dir", default="", help="播客仓库根目录")
    parser.add_argument("--channel", default="", help="频道配置 JSON")
    parser.add_argument("--date", default="", help="指定检查的北京时间日期 YYYY-MM-DD")
    parser.add_argument("--after-hour", type=int, default=int(os.environ.get("ALERT_AFTER_BJ_HOUR", "8")), help="北京时间几点之后开始检查缺更（默认 8）")
    parser.add_argument("--to", default=os.environ.get("PODCAST_ALERT_EMAIL", DEFAULT_ALERT_EMAIL), help="提醒邮箱")
    parser.add_argument("--dry-run", action="store_true", help="仅检查并打印结果，不发通知也不写状态")
    parser.add_argument("--force-test", action="store_true", help="发送一条测试提醒以验证通道（不污染当日去重状态）")
    args = parser.parse_args()

    repo_dir = resolve_repo_dir(args.repo_dir)
    cfg_rel = args.channel or os.environ.get("PODCAST_CHANNEL", "") or "channels/daily-open-source.json"
    cfg_path = Path(cfg_rel) if Path(cfg_rel).is_absolute() else (repo_dir / cfg_rel)
    channel = load_channel_config(repo_dir, str(cfg_path))

    now_bj = datetime.datetime.now(TZ_BJ)
    target_date = args.date.strip() or now_bj.strftime("%Y-%m-%d")

    if args.force_test:
        subj = f"【测试】《打瞌睡早报》缺更兜底提醒通道已连通（{target_date}）"
        body = (
            f"这是一条自动化测试通知（北京时间 {now_bj.strftime('%Y-%m-%d %H:%M')}）。\n"
            "平时每天双更正常上线时绝不打扰；仅当超过北京时间 08:00 仍缺《每日快报》或《好物专题》时才会发此提醒。\n"
        )
        mac_ok = send_macos_notification("《打瞌睡早报》兜底提醒测试", target_date, "缺更提醒通道测试成功，平时全绿静默不打扰。")
        mail_ok, mail_detail = send_email_via_cli(args.to, subj, body)
        if not mail_ok:
            mail_ok, mail_detail = send_email_via_chrome(args.to, subj, body)
        log(f"测试提醒完成: macos={mac_ok}, email={mail_ok} ({mail_detail})")
        return 0 if (mac_ok or mail_ok) else 1

    # 未到北京时间检查时刻（默认 08:00），完全静默退出
    if not args.date and now_bj.hour < args.after_hour:
        return 0

    ok_slots, missing_slots = check_published_slots(channel, target_date)
    if not missing_slots:
        if args.dry_run:
            log(f"[dry-run] {target_date} 双更均已上线 ({ok_slots})，静默无告警")
        return 0

    state_path = channel.state_path.parent / "health_alert_state.json"
    state = load_alert_state(state_path)
    sent_map = state.setdefault("sent", {})

    slot_names = {"kuaibao": "每日快报", "haowu": "好物专题"}
    missing_cn = "、".join(slot_names.get(s, s) for s in missing_slots)
    ok_cn = "、".join(slot_names.get(s, s) for s in ok_slots) if ok_slots else "无"

    if not args.dry_run and target_date in sent_map:
        return 0

    subj = f"《打瞌睡早报》缺更提醒：{target_date} 缺少{missing_cn}"
    tail_log = read_recent_log_lines(DEFAULT_LOG_PATH, max_lines=8)
    body = (
        f"截至北京时间 {now_bj.strftime('%Y-%m-%d %H:%M')}，今日（{target_date}）《打瞌睡早报》尚未完成双更上线：\n"
        f"- 缺失栏目：{missing_cn}\n"
        f"- 已上线栏目：{ok_cn}\n"
        f"- 建议检查：Google 云盘「打瞌睡早报/每日成稿」是否已出稿，以及本机日志 ~/Library/Logs/daily-podcast-autopush.log。\n\n"
        f"最近日志摘要：\n{tail_log}\n"
    )

    if args.dry_run:
        log(f"[dry-run] 将触发告警：{subj}")
        return 0

    mac_ok = send_macos_notification("《打瞌睡早报》缺更提醒", f"{target_date} 缺少{missing_cn}", f"已上线：{ok_cn}，请检查云盘与本机日志。")
    mail_ok, mail_detail = send_email_via_cli(args.to, subj, body)
    if not mail_ok:
        mail_ok, mail_detail = send_email_via_chrome(args.to, subj, body)

    sent_map[target_date] = {
        "sent_at": now_bj.strftime("%Y-%m-%d %H:%M:%S+08"),
        "missing": missing_slots,
        "macos_ok": mac_ok,
        "email_ok": mail_ok,
        "email_detail": mail_detail,
    }
    # 仅保留近 30 条告警历史
    if len(sent_map) > 30:
        for old_k in sorted(sent_map.keys())[:-30]:
            sent_map.pop(old_k, None)
    save_alert_state(state_path, state)
    log(f"已发出缺更提醒 ({target_date} 缺 {missing_slots}): macos={mac_ok}, email={mail_ok} ({mail_detail})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
