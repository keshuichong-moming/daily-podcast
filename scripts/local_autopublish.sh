#!/bin/bash
# 《打瞌睡早报》本机自动抓取云盘稿件、网页端配音、Google 云盘归档与发布守护脚本
#
# 工作方式：
# 0. 先调用 scripts/sync_gdrive_drafts.py 按智能节流检查 Google 云盘《打瞌睡早报/每日成稿》，
#    发现云端 Gemini 新写好的正式稿件即自动解析落盘并写入 episodes/<stem>.ready；
# 1. 扫描仓库顶层 episodes/*.ready（严格忽略 episodes/_test/ 与任何子目录）；
# 2. 默认锁定 TTS_SOURCE=web（仅走本机独立 Chrome AI Studio 网页端 Gemini 3.8 Flash TTS，
#    0 元不占 API 额度，复用已有 Chrome 时仅新开独立标签页并在用完后关闭自己那一页，绝不干扰其他任务）；
#    严格零付费：强制 ALLOW_WTL_FALLBACK=false；
# 3. 音频分发默认走 github-release（新期 MP3 上传至 GitHub Release 资产，原生 HTTPS + Range 且不再塞进
#    .git 仓库，彻底杜绝仓库体积膨胀），并同步调用 archive_audio.py 永久归档至 Google 云盘（30 TB）；
# 4. 仅提交轻量文本与元数据（script/notes/history/feed/index/.state/*.json），自动 pull --rebase 并推送；
# 5. 支持 --test-dry-run <stem>：仅对 episodes/_test/<stem>-script.txt 免费合成测试 MP3，不推送。
set -euo pipefail

export PATH="/Users/admin/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
export ALLOW_WTL_FALLBACK="false"
# 明确默认锁死网页端制作，避免静默退回免费 API；仅人工应急显式覆盖 TTS_SOURCE=api 时才走 API
export TTS_SOURCE="${TTS_SOURCE:-web}"

REPO="/Users/admin/播客"
PYTHON="/Users/admin/.local/bin/python3"
SYNC_GDRIVE="$REPO/scripts/sync_gdrive_drafts.py"
BUILDER="$REPO/scripts/daily_podcast_build.py"
ARCHIVER="$REPO/scripts/archive_audio.py"
HEALTH_ALERT="$REPO/scripts/health_alert.py"
LOG="$HOME/Library/Logs/daily-podcast-autopush.log"
LOCK="/tmp/daily-podcast-autopush.lock"

mkdir -p "$(dirname "$LOG")"

log() {
  local line="[$(TZ='Asia/Shanghai' date '+%Y-%m-%d %H:%M:%S+08')] $*"
  # LaunchAgent 已将 stdout 重定向至 $LOG，避免 tee 重复写入两行
  if [ -t 1 ]; then
    echo "$line" | tee -a "$LOG"
  else
    echo "$line"
  fi
}

# 测试稿本地干跑模式：只合成 episodes/_test/<stem>.mp3，不改正式 RSS/网页/历史，不推送
if [ "${1:-}" = "--test-dry-run" ]; then
  TEST_STEM="${2:-}"
  if [ -z "$TEST_STEM" ]; then
    echo "用法: $0 --test-dry-run <YYYY-MM-DD>" >&2
    exit 2
  fi
  TEST_SCRIPT="$REPO/episodes/_test/${TEST_STEM}-script.txt"
  if [ ! -s "$TEST_SCRIPT" ]; then
    echo "错误：未找到测试口播稿：$TEST_SCRIPT" >&2
    exit 1
  fi
  TMP_STAGE="$(mktemp -d /tmp/podcast_test_dryrun.XXXXXX)"
  trap 'rm -rf "$TMP_STAGE"' EXIT
  mkdir -p "$TMP_STAGE/episodes" "$TMP_STAGE/.state" "$TMP_STAGE/channels"
  cp "$REPO/channels/daily-open-source.json" "$TMP_STAGE/channels/daily-open-source.json"
  if [ -d "$REPO/assets" ]; then
    ln -s "$REPO/assets" "$TMP_STAGE/assets"
  fi
  cp "$TEST_SCRIPT" "$TMP_STAGE/episodes/${TEST_STEM}-script.txt"
  if [ -f "$REPO/episodes/_test/${TEST_STEM}-notes.md" ]; then
    cp "$REPO/episodes/_test/${TEST_STEM}-notes.md" "$TMP_STAGE/episodes/${TEST_STEM}-notes.md"
  fi
  log "[test-dry-run] 开始对 episodes/_test/${TEST_STEM}-script.txt 执行 AI Studio 网页端免费配音干跑（不上传、不推送、不修改正式文件）..."
  REPO_DIR="$TMP_STAGE" ALLOW_WTL_FALLBACK="false" AUDIO_STORAGE_BACKEND="git" TTS_SOURCE="$TTS_SOURCE" \
    "$PYTHON" "$BUILDER" --repo-dir "$TMP_STAGE" --only-stem "$TEST_STEM" --tts-source "$TTS_SOURCE" --force
  cp "$TMP_STAGE/episodes/${TEST_STEM}.mp3" "$REPO/episodes/_test/${TEST_STEM}.mp3"
  log "[test-dry-run] 干跑完成 -> $REPO/episodes/_test/${TEST_STEM}.mp3（已确认未修改正式 feed/index 且未推送）"
  exit 0
fi

# 裁切超过 300KB 的旧日志
if [ -f "$LOG" ] && [ "$(stat -f%z "$LOG" 2>/dev/null || echo 0)" -gt 307200 ]; then
  tail -n 400 "$LOG" > "${LOG}.tmp" && mv "${LOG}.tmp" "$LOG"
fi

# 清理超过 25 分钟的陈旧锁（防止中途断电卡死）
if [ -d "$LOCK" ]; then
  LOCK_AGE=$(( $(date +%s) - $(stat -f%m "$LOCK" 2>/dev/null || date +%s) ))
  if [ "$LOCK_AGE" -gt 1500 ]; then
    rmdir "$LOCK" 2>/dev/null || true
  fi
fi

# 非阻塞互斥锁
if ! mkdir "$LOCK" 2>/dev/null; then
  exit 0
fi
trap 'rmdir "$LOCK" 2>/dev/null || true' EXIT

if [ ! -d "$REPO/.git" ] || [ ! -f "$BUILDER" ]; then
  log "SKIP: 仓库或构建脚本不可用 ($REPO)"
  exit 0
fi

# 0. 自动从 Google 云盘拉取云端 Gemini 写好的当日正式稿（内置智能节流，已出片当天不弹窗打扰）
if [ -f "$SYNC_GDRIVE" ]; then
  REPO_DIR="$REPO" "$PYTHON" "$SYNC_GDRIVE" --repo-dir "$REPO" >> "$LOG" 2>&1 || true
fi

# 1. 仅扫描顶层 episodes/*.ready（严格忽略 episodes/_test/ 与子目录）
shopt -s nullglob
PENDING_STEMS=()
FORCE_STEMS=()
for ready_file in "$REPO/episodes/"*.ready; do
  [ -f "$ready_file" ] || continue
  base="$(basename "$ready_file")"
  stem="${base%.ready}"
  script_file="$REPO/episodes/${stem}-script.txt"
  mp3_file="$REPO/episodes/${stem}.mp3"

  # 必须有非空口播稿
  if [ ! -s "$script_file" ]; then
    log "SKIP $stem: 检测到 $base 但缺少非空口播稿 ${stem}-script.txt"
    continue
  fi
  # 若 MP3 尚不存在，或 .ready 晚于现有 MP3（桌面版 Gemini 刚重跑覆盖了当期新稿），则触发构建
  if [ ! -f "$mp3_file" ] || [ "$(stat -f%z "$mp3_file" 2>/dev/null || echo 0)" -le 1024 ]; then
    PENDING_STEMS+=("$stem")
  elif [ "$ready_file" -nt "$mp3_file" ]; then
    PENDING_STEMS+=("$stem")
    FORCE_STEMS+=("$stem")
  fi
done
shopt -u nullglob

BUILT_STEMS=()
if [ "${#PENDING_STEMS[@]}" -gt 0 ]; then
  for stem in "${PENDING_STEMS[@]}"; do
    EXTRA_FLAGS=()
    if [ "${#FORCE_STEMS[@]}" -gt 0 ]; then
      for fstem in "${FORCE_STEMS[@]}"; do
        if [ "$fstem" = "$stem" ]; then
          EXTRA_FLAGS+=("--force")
          break
        fi
      done
    fi
    log "检测到新完成稿件 ${stem}.ready，开始 AI Studio 网页端免费配音、配乐混音并更新 RSS（TTS_SOURCE=${TTS_SOURCE}, ALLOW_WTL_FALLBACK=false）..."
    if REPO_DIR="$REPO" ALLOW_WTL_FALLBACK="false" TTS_SOURCE="$TTS_SOURCE" \
      "$PYTHON" "$BUILDER" --repo-dir "$REPO" --only-stem "$stem" --tts-source "$TTS_SOURCE" ${EXTRA_FLAGS[@]+"${EXTRA_FLAGS[@]}"} >> "$LOG" 2>&1; then
      mp3_file="$REPO/episodes/${stem}.mp3"
      if [ -f "$mp3_file" ] && [ "$(stat -f%z "$mp3_file" 2>/dev/null || echo 0)" -gt 1024 ]; then
        BUILT_STEMS+=("$stem")
        log "配音与 RSS 构建成功：$stem"
        # Google 云盘永久归档（30 TB 空间，归档异常绝不阻断主发布）
        if [ -f "$ARCHIVER" ]; then
          REPO_DIR="$REPO" "$PYTHON" "$ARCHIVER" --repo-dir "$REPO" --stem "$stem" >> "$LOG" 2>&1 || true
        fi
      else
        log "ERROR: 构建返回 0 但未生成有效音频 $mp3_file"
      fi
    else
      log "ERROR: 音频构建失败 ($stem)，等待下次巡检重试"
    fi
  done
fi

# 2. 仅当本次生成了新正式音频时，提交正式文件（外部存储后端下不再提交 .mp3 进 .git 仓库）
if [ "${#BUILT_STEMS[@]}" -gt 0 ]; then
  STORAGE_BACKEND=$("$PYTHON" -c 'import json; print((json.load(open("/Users/admin/播客/channels/daily-open-source.json")).get("storage") or {}).get("backend", "git"))' 2>/dev/null || echo "git")
  STAGE_FILES=()
  for stem in "${BUILT_STEMS[@]}"; do
    for rel in "episodes/${stem}-script.txt" "episodes/${stem}-notes.md"; do
      [ -f "$REPO/$rel" ] && STAGE_FILES+=("$rel")
    done
    if [ "$STORAGE_BACKEND" = "git" ] && [ -f "$REPO/episodes/${stem}.mp3" ]; then
      STAGE_FILES+=("episodes/${stem}.mp3")
    fi
  done
  for rel in "history.md" "feed.xml" "index.html" ".state/built_hashes.json" ".state/daily-open-source-audio-manifest.json"; do
    [ -f "$REPO/$rel" ] && STAGE_FILES+=("$rel")
  done

  if [ "${#STAGE_FILES[@]}" -gt 0 ]; then
    /usr/bin/git -C "$REPO" add -- "${STAGE_FILES[@]}" >> "$LOG" 2>&1
    if ! /usr/bin/git -C "$REPO" diff --cached --quiet; then
      STEM_LIST="$(IFS=,; echo "${BUILT_STEMS[*]}")"
      /usr/bin/git -C "$REPO" commit -m "chore(podcast): publish daily episode (${STEM_LIST})" >> "$LOG" 2>&1
      log "已提交正式期次：${STEM_LIST}"
    fi
  fi
fi

# 3. 若有未推送提交（包含上次断网未推成功的提交），拉取后推送到 origin main
AHEAD=$(/usr/bin/git -C "$REPO" rev-list --count '@{u}..HEAD' 2>>"$LOG" || echo "0")
PUSH_RC=0
if [ "$AHEAD" -gt 0 ]; then
  log "检测到 ${AHEAD} 个待推送提交，开始 pull --rebase 并推送 origin main..."
  PUSH_RC=1
  for attempt in 1 2 3; do
    if GIT_TERMINAL_PROMPT=0 /usr/bin/git -c http.version=HTTP/1.1 -C "$REPO" pull --rebase --autostash origin main >> "$LOG" 2>&1 \
      && GIT_TERMINAL_PROMPT=0 /usr/bin/git -c http.version=HTTP/1.1 -C "$REPO" push origin main >> "$LOG" 2>&1; then
      log "推送 GitHub Pages 成功 (attempt $attempt)"
      PUSH_RC=0
      break
    fi
    log "推送第 $attempt 次失败，3 秒后重试..."
    sleep 3
  done
  if [ "$PUSH_RC" -ne 0 ]; then
    log "ERROR: 连续 3 次推送失败，将在下次 5 分钟巡检时自动重试"
  fi
fi

# 4. 北京时间 08:00 后静默检查双更是否齐备：全绿零打扰，缺更才发 macOS 通知 + Gmail 提醒（每日最多 1 次）
if [ -f "$HEALTH_ALERT" ]; then
  REPO_DIR="$REPO" "$PYTHON" "$HEALTH_ALERT" --repo-dir "$REPO" >> "$LOG" 2>&1 || true
fi

exit "$PUSH_RC"
