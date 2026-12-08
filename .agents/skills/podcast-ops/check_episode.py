#!/usr/bin/env python3
"""检查某一期《打瞌睡早报》播客稿是否合规。用法：
  python3 .agents/skills/podcast-ops/check_episode.py 2026-12-02          # 检查正式稿 episodes/
  python3 .agents/skills/podcast-ops/check_episode.py 2026-12-02 --test   # 检查试写稿 episodes/_test/
只读，不改任何文件，不联网，不花钱。"""
from __future__ import annotations

import os
import re
import sys

# Gemini 3.8 Flash TTS 全部 40 个合法尖括号内联标签白名单
ALLOWED_AUDIO_TAGS = frozenset({
    "argh", "breath", "cackle", "cheer", "chuckle", "chuckles", "cough", "cry",
    "exhales", "gasp", "giggle", "groan", "growl", "grr", "grunt", "heavy breath",
    "hiss", "laugh", "laughter", "long pause", "moan", "pant", "pff", "phew",
    "scream", "short pause", "shout", "shriek", "sigh", "sighs", "sneeze",
    "snicker", "snort", "sob", "throat-clearing", "tsk", "whimper", "whispering",
    "whispers", "yawn",
})

ANGLE_TAG_RE = re.compile(r"<([^<>\n]*)>")
LEGACY_BRACKET_TAG_RE = re.compile(r"\[[A-Za-z][A-Za-z0-9 _-]*\](?!\()")
SECTION_HEADER_RE = re.compile(r"^\s*\[\s*SECTION\s*[:：]\s*(.+?)\s*\]\s*$", re.I)
COLD_OPEN_HEADER_RE = re.compile(r"^\s*\[\s*COLD_OPEN\s*\]\s*$", re.I)
ANY_STRUCT_HEADER_RE = re.compile(r"^\s*\[\s*(?:COLD_OPEN|SECTION\s*[:：].+?)\s*\]\s*$", re.I)
SPEAKER_PREFIX_RE = re.compile(r"^\s*(老周|小夏|主讲|搭档|副主持|男|女|主播A|主播B)\s*[：:]\s*(.*)$")

BANNED_WORDS = (
    "赋能 抓手 闭环 赛道 破局 进化论 托举 基本盘 梯队 重塑 颠覆 引爆 狂飙 "
    "降维打击 硬核 天花板 王炸 值得期待 让我们拭目以待 总而言之 综上所述 "
    "毫不夸张地说 干货密度 重头戏 哈喽大家好 家人们 老铁 大家伙儿"
).split()

FORBIDDEN_SYMBOLS = "#*`<>[]()（）!！"


def strip_valid_audio_tags(text: str) -> str:
    """剥离白名单内的合法尖括号标签，保留其他文本与非法标签。"""
    return ANGLE_TAG_RE.sub(lambda m: "" if m.group(1) in ALLOWED_AUDIO_TAGS else m.group(0), text)


def validate_script_text(raw: str, title: str = "", check_length: bool = True) -> tuple[list[str], dict]:
    """校验口播稿正文，返回 (errors, stats)。"""
    errors: list[str] = []
    lines = raw.splitlines()
    cold_open = any(COLD_OPEN_HEADER_RE.match(l) for l in lines)
    sections: list[str] = []
    for l in lines:
        sm = SECTION_HEADER_RE.match(l)
        if sm:
            sections.append(sm.group(1).strip())

    # 剥离结构标签与行首说话人前缀后校验纯口语正文（保留原始行号便于定位）
    body_entries: list[tuple[int, str]] = []
    has_main = False
    has_cohost = False
    turn_lens: list[int] = []
    for lineno, l in enumerate(lines, start=1):
        if ANY_STRUCT_HEADER_RE.match(l):
            continue
        m = SPEAKER_PREFIX_RE.match(l)
        if m:
            if m.group(1) in ("小夏", "搭档", "副主持", "女", "主播B"):
                has_cohost = True
            else:
                has_main = True
            txt = m.group(2).strip()
            body_entries.append((lineno, txt))
            if txt:
                plain_turn = strip_valid_audio_tags(txt).replace("|", "")
                turn_lens.append(len(re.sub(r"\s", "", plain_turn)))
        else:
            body_entries.append((lineno, l))

    body = "\n".join(txt for _, txt in body_entries)

    if "好物专题" in title and not (has_main and has_cohost):
        errors.append("《好物专题》应使用「老周：/小夏：」双人聊天格式")
    if "每日快报" in title and (has_main or has_cohost):
        errors.append("《每日快报》应保持单人快节奏，不要带双人角色前缀")

    # 剥离合法尖括号标签与叠声竖线后统计纯口语正文非空白字数
    # 用占位符替代已剥离的合法标签，彻底阻止 <<chuckle>> / <bad<chuckle>tag> / <chuc<chuckle>kle> 嵌套绕过
    _sentinel = "\x00"
    body_masked_valid = ANGLE_TAG_RE.sub(
        lambda m: _sentinel if m.group(1) in ALLOWED_AUDIO_TAGS else m.group(0),
        body,
    )
    body_no_valid_tags = body_masked_valid.replace(_sentinel, "")
    plain_spoken = body_no_valid_tags.replace("|", "")
    char_count = len(re.sub(r"\s", "", plain_spoken))
    if check_length and not 1500 <= char_count <= 2700:
        errors.append("字数超出范围")

    hit = [w for w in BANNED_WORDS if w in plain_spoken]
    if hit:
        errors.append(f"口播稿含禁用词：{hit}")

    # 1. 拦截未在白名单内的尖括号标签及嵌套尖括号（在已剥离合法标签的占位串上检查）
    invalid_angle_tags = sorted({
        m.group(0).replace(_sentinel, "<...>")
        for m in ANGLE_TAG_RE.finditer(body_masked_valid)
    })
    if invalid_angle_tags:
        errors.append(f"口播稿含非白名单尖括号标签：{invalid_angle_tags}")

    # 2. 拦截旧版方括号表情标签（如 [sigh]/[laughing]；章节头已在上方剥离，不会误伤）
    legacy_bracket_tags = sorted(set(LEGACY_BRACKET_TAG_RE.findall(body_no_valid_tags)))
    if legacy_bracket_tags:
        errors.append(f"口播稿含旧版方括号标签（请改用尖括号白名单标签）：{legacy_bracket_tags}")

    # 3. 校验 |...| 叠声插话：每行 | 数量必须为偶数，且每个 |...| 内非空
    for lineno, txt in body_entries:
        pipe_count = txt.count("|")
        if pipe_count == 0:
            continue
        if pipe_count % 2 != 0:
            errors.append(f"口播稿第 {lineno} 行含未闭合竖线 |：{txt[:40]}")
            continue
        parts = txt.split("|")
        if any(not seg.strip() for seg in parts[1::2]):
            errors.append(f"口播稿第 {lineno} 行含空叠声标记 ||：{txt[:40]}")

    # 4. 仅移除本轮已报错的一层尖括号/旧方括号标签，保留多层嵌套残留的 < / > 等禁用符号
    body_for_sym = ANGLE_TAG_RE.sub("", body_masked_valid).replace(_sentinel, "")
    body_for_sym = LEGACY_BRACKET_TAG_RE.sub("", body_for_sym)
    sym = [c for c in FORBIDDEN_SYMBOLS if c in body_for_sym]
    if sym:
        errors.append(f"口播稿含禁用符号：{sym}")

    if re.search(r"https?://|www\.", body_no_valid_tags):
        errors.append("口播稿含网址")
    if re.search(r"(?m)^\s*(\d+[\.、]|-\s|第[一二三四五六七八九十]+点)", body_no_valid_tags):
        errors.append("口播稿含编号列表")

    stats = {
        "cold_open": cold_open,
        "sections": sections,
        "has_main": has_main,
        "has_cohost": has_cohost,
        "turn_lens": turn_lens,
        "char_count": char_count,
    }
    return errors, stats


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
    if not args:
        sys.exit(__doc__)
    d = args[0]
    sub = "episodes/_test" if "--test" in args else "episodes"
    base = os.path.join(root, sub)
    ok = True

    def bad(msg: str) -> None:
        nonlocal ok
        ok = False
        print("✗", msg)

    for name in [f"{d}-script.txt", f"{d}-notes.md", f"{d}.ready"]:
        p = os.path.join(base, name)
        if os.path.exists(p):
            print(f"✓ 存在 {sub}/{name}")
        elif name.endswith(".ready") and os.path.exists(os.path.join(base, f"{d}.mp3")):
            print(f"… 无 {sub}/{name}（已有 mp3，可能是旧流程生成的，不算错）")
        else:
            bad(f"缺少 {sub}/{name}")

    title = ""
    np_ = os.path.join(base, f"{d}-notes.md")
    if os.path.exists(np_):
        with open(np_, encoding="utf-8") as nf:
            first = nf.readline().strip()
        if not first.startswith("# "):
            bad("笔记第一行不是 # 标题")
        else:
            title = first[2:].strip()
            print("  标题：", title)

    sp = os.path.join(base, f"{d}-script.txt")
    if os.path.exists(sp):
        with open(sp, encoding="utf-8") as sf:
            raw = sf.read()
        errors, stats = validate_script_text(raw, title=title, check_length=True)
        sections = stats["sections"]
        turn_lens = stats["turn_lens"]
        print(f"  结构标记：COLD_OPEN={'有' if stats['cold_open'] else '无'}，SECTION 章节数={len(sections)}")
        if not stats["cold_open"]:
            print("… 提示：缺少 [COLD_OPEN] 开场钩子")
        if len(sections) < 3:
            print("… 提示：[SECTION: ...] 章节不足 3 个（建议 ≥3 个以便触发转场音效与苹果播客章节跳转）")
        if "好物专题" in title and turn_lens:
            print(f"  双人互动统计：共 {len(turn_lens)} 轮发言，平均每轮 {sum(turn_lens)//len(turn_lens)} 字，最长单轮 {max(turn_lens)} 字")
        print(f"  纯口语正文非空白字数 {stats['char_count']}（要求 1500–2700）")
        for err in errors:
            bad(err)

    if sub == "episodes":
        with open(os.path.join(root, "history.md"), encoding="utf-8") as hf:
            h = hf.read()
        if f"## {d}" in h:
            print(f"✓ history.md 已有 {d} 记录")
        else:
            bad(f"history.md 没有 {d} 记录")
        mp3 = os.path.join(base, f"{d}.mp3")
        print(("✓ 已配音 " if os.path.exists(mp3) else "… 尚无 ") + f"episodes/{d}.mp3（由本机守护脚本生成）")

    print("结论：", "全部通过" if ok else "有问题，见上面 ✗")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
