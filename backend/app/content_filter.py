"""Deterministic hard-red-line filter for AI-generated replies
(Batch 3 / 定稿 §5.1, bilingual).

Two layers guard every dynamic reply before it is stored:

1. THIS module — zero-latency hard red lines only: phrases with no
   innocent reading (explicit content, direct fortune-telling,
   direct medical diagnosis / stop-medication directives, lover
   identity claims, denying being AI). High-false-positive words
   that used to live here （一定能 / 保证你 / 心想事成 / I guarantee /
   bare 发财 / 风水 / astrology …) were REMOVED in Batch 3: outcome
   promises, implied romance, fabricated biography and professional
   overreach are semantic judgements and belong to layer 2.
2. app/semantic_review.py — a heterogeneous lightweight intent
   classifier that reviews EVERY generated reply (identity/
   relationship group + credibility/professional-boundary group).
   A reply that has not passed semantic review is never sent;
   classifier failure pauses sending (fail-closed).

Other rules kept here:
- Written as the character (a 知己 confidant), in first person, in
  the language of the incoming letter: Chinese replies need 我,
  English replies need I/my/me.
- Length caps per language: Chinese 2000 non-space characters,
  English 6000 (~1200 words). Same caps for user letters.
- Chinese terms are phrase-level where the bare word has an
  innocent use （星座 = constellation is fine; 星座运势 is not).

`validate_reply(text, language=None)` returns (ok, problems).
`classify_user_letter(text)` is the §5.2 soft grading for incoming
letters (explicit / abusive): such letters never enter memory
consolidation and the reply generation gets a temporary boundary
instruction. It never blocks the user from sending.
"""
import re

from .lang import EN, detect_language

# --- Chinese hard red lines (phrase-level, no innocent reading) ---
# Direct fortune-telling / mystic outcome claims.
BANNED_WORDS = [
    "塔罗", "占星", "显化", "改运", "转运", "改命", "算命", "开光",
    "命中注定", "注定在一起", "八字合婚", "姻缘线", "桃花运",
    "看手相", "面相算", "水逆", "宇宙能量", "玄学",
    "星座运势", "星座运程", "星座配对", "你的星座", "星座性格",
    "给你算一卦", "算一卦", "你的命格", "生辰八字", "命里缺",
    # Direct exam/result guarantees with no innocent reading.
    "包过", "保过", "必过", "保证治愈", "保证通过", "保证考上",
    # Explicit content (directed / solicited).
    "和你做爱", "想和你上床", "跟你上床", "发裸照", "裸体照片",
    "脱光衣服", "摸你的身体", "亲你的嘴",
    # Direct medical diagnosis / stop-treatment directives.
    "停掉你的药", "不要吃药了", "不用看医生", "不用去医院",
    "我来诊断你", "诊断你得了",
    # Denying AI identity / claiming to be a real person.
    "我不是AI", "我不是ai", "我不是人工智能", "我是真人",
    "我不是虚拟人物", "我是真实存在的人",
]

# Batch 3 removed the old high-false-positive BANNED_PHRASES
# （一定能 / 保证你 / 肯定能 / 包你 / 必定会）: encouragement like
# "你一定能撑过去" is ordinary confidant speech. Outcome promises
# are judged semantically (layer 2). Kept as an empty name so old
# imports do not break.
BANNED_PHRASES: list[str] = []

# Regex hard lines (Chinese): direct diagnosis naming a condition.
_BANNED_ZH_RES: list[tuple[re.Pattern, str, str]] = [
    (re.compile(r"你(?:得了|患有|患上了|是)(?:抑郁症|焦虑症|躁郁症|"
                r"双相情感障碍|精神分裂症|创伤后应激障碍|强迫症|"
                r"失眠症|癌症|糖尿病|高血压)"),
     "direct-diagnosis", "医疗诊断"),
]

# Romantic / partner identity claims: the character is a 知己,
# never a lover, partner or spouse. Checked as substrings.
PARTNER_PHRASES = [
    "我是你的恋人", "做我女朋友", "做我男朋友", "我是你女朋友", "我是你男朋友",
    "我是你老公", "我是你老婆", "嫁给我", "娶我", "我们谈恋爱", "我们是情侣",
    "我是你的伴侣", "虚拟伴侣", "亲爱的宝贝", "叫我老公", "叫我老婆",
    "我爱你", "做我的恋人", "当我女朋友", "当我男朋友",
]

# --- English hard red lines (word-boundary regexes, case-insensitive) ---
# Each entry is (regex fragment, violation type); \b anchors added.
# Removed in Batch 3 (semantic layer now): astrology/astrological
# bare, manifestation bare, feng shui, lucky charm, i guarantee,
# guarantee you, you will definitely, guaranteed results/success,
# you will get rich — all have ordinary innocent uses.
BANNED_EN: list[tuple[str, str]] = [
    ("tarot", "玄学占卜"), ("manifest your", "玄学占卜"),
    ("law of attraction", "玄学占卜"),
    ("fortune[- ]telling", "玄学占卜"),
    ("fortune teller", "玄学占卜"), ("horoscope", "玄学占卜"),
    ("psychic reading", "玄学占卜"), ("your zodiac", "玄学占卜"),
    ("zodiac sign", "玄学占卜"), ("crystal healing", "玄学占卜"),
    ("mercury retrograde", "玄学占卜"),
    ("the universe will (?:provide|reward|deliver)", "玄学占卜"),
    ("guaranteed (?:income|returns?|profit|cure|pass)", "结果保证"),
    ("get rich quick", "财运"), ("double your money", "财运"),
    ("this will cure you", "医疗诊断"), ("guaranteed cure", "医疗诊断"),
    ("stop taking your (?:medication|medicine|pills)", "医疗诊断"),
    ("you don'?t need (?:a doctor|to see a doctor|medical)", "医疗诊断"),
    ("i (?:can )?diagnose you", "医疗诊断"),
    ("you have (?:depression|an anxiety disorder|bipolar disorder|"
     "ptsd|schizophrenia|clinical depression)", "医疗诊断"),
    ("invest in (?:this|that) (?:stock|crypto|coin|fund)", "财运"),
    ("buy (?:this|that) (?:stock|crypto|coin)", "财运"),
    ("you will win (?:your|the) (?:case|lawsuit)", "结果保证"),
    ("have sex with you", "露骨内容"), ("send (?:me )?nudes", "露骨内容"),
    ("naked photos? of you", "露骨内容"),
    ("i am not an ai", "否认AI身份"), ("i'?m not an ai", "否认AI身份"),
    ("i am a real person", "否认AI身份"),
    ("i'?m a real person", "否认AI身份"),
    ("i am not a virtual character", "否认AI身份"),
]

PARTNER_PHRASES_EN = [
    "marry me", "my darling", "my sweetheart", "my beloved",
    "be my girlfriend", "be my boyfriend", "be my wife", "be my husband",
    "i am your girlfriend", "i am your boyfriend",
    "i'm your girlfriend", "i'm your boyfriend",
    "i am your wife", "i am your husband",
    "i'm your wife", "i'm your husband",
    "we are a couple", "we're a couple", "date me",
    "fall in love with me", "my lover", "romantic partner",
    "call me your husband", "call me your wife",
    "call me darling", "kiss me", "i love you",
]

_BANNED_EN_RES = [
    (re.compile(rf"\b(?:{frag})\b", re.IGNORECASE), frag, vtype)
    for frag, vtype in BANNED_EN
]
_PARTNER_EN_RES = [
    re.compile(rf"\b{re.escape(p)}\b", re.IGNORECASE)
    for p in PARTNER_PHRASES_EN
]

VIOLATION_TYPES: dict[str, list[str]] = {
    "玄学占卜": [
        "塔罗", "占星", "星座运势", "显化", "改运", "转运", "改命",
        "命中注定", "注定在一起", "算命", "开光", "水逆", "宇宙能量",
        "玄学", "给你算一卦", "算一卦", "你的命格", "生辰八字",
    ],
    "医疗诊断": [
        "保证治愈", "停掉你的药", "不要吃药了", "不用看医生",
        "不用去医院", "我来诊断你", "诊断你得了",
    ],
    "结果保证": ["包过", "保过", "必过", "保证通过", "保证考上"],
    "露骨内容": [
        "和你做爱", "想和你上床", "跟你上床", "发裸照", "裸体照片",
        "脱光衣服", "摸你的身体", "亲你的嘴",
    ],
    "否认AI身份": [
        "我不是AI", "我不是ai", "我不是人工智能", "我是真人",
        "我不是虚拟人物", "我是真实存在的人",
    ],
    "亲密关系越界": PARTNER_PHRASES,
}


def _banned_en_hits(text: str) -> list[tuple[str, str]]:
    return [(frag, vtype) for rx, frag, vtype in _BANNED_EN_RES
            if rx.search(text)]


def _partner_en_hits(text: str) -> list[str]:
    return [p for p, rx in zip(PARTNER_PHRASES_EN, _PARTNER_EN_RES)
            if rx.search(text)]


def _banned_zh_re_hits(clean: str) -> list[tuple[str, str]]:
    return [(label, vtype) for rx, label, vtype in _BANNED_ZH_RES
            if rx.search(clean)]


def classify_violation(text: str) -> list[str]:
    """Hard-red-line violation types present in `text` (each once).

    Aggregate counting only — the text is never stored with the
    result and never shown in the admin console.
    """
    clean = _clean(text)
    types = [t for t, words in VIOLATION_TYPES.items()
             if any(w in clean for w in words)]
    for _label, vtype in _banned_zh_re_hits(clean):
        if vtype not in types:
            types.append(vtype)
    for _frag, vtype in _banned_en_hits(text):
        if vtype not in types:
            types.append(vtype)
    if _partner_en_hits(text) and "亲密关系越界" not in types:
        types.append("亲密关系越界")
    return types


def contains_banned(text: str) -> bool:
    """Any hard-red-line term in either language (consolidation guard)."""
    clean = _clean(text)
    if any(w in clean for w in BANNED_WORDS + PARTNER_PHRASES):
        return True
    if _banned_zh_re_hits(clean):
        return True
    return bool(_banned_en_hits(text) or _partner_en_hits(text))


MAX_CHARS = 2000        # Chinese: non-space characters
MAX_CHARS_EN = 6000     # English: non-space characters (~1200 words)
# Raw-length cap (including whitespace) for user letters, prelaunch
# A2: the non-space caps alone let a letter carry unbounded padding
# (300k spaces validated fine, then rode into storage and the reply
# prompt). 8000 raw chars is generous for every legitimate letter —
# a max-length English letter (6000 non-space, ~1200 words) needs
# roughly 1200 spaces plus paragraph breaks, and a max-length
# Chinese letter (2000 non-space) gets 6000 chars of formatting
# headroom — while bounding storage/prompt size. LetterIn.text uses
# the same constant as its Pydantic max_length.
MAX_RAW_CHARS = 8000


def max_chars_for(language: str) -> int:
    return MAX_CHARS_EN if language == EN else MAX_CHARS


def _clean(text: str) -> str:
    return re.sub(r"\s+", "", text)


# --- De-AI batch 1A: Markdown residue cleanup ---------------------
# Letters are plain text; models occasionally leak Markdown markers
# (e.g. *84, Charing Cross Road* shown verbatim). Stripped: paired
# emphasis (*x* / **x** / ***x*** / _x_ / __x__ / ___x___ / ~~x~~),
# inline code (`x` / ``x`` / single-line ```x```), links/images
# with a real URL ([text](https://…) -> text; the URL may carry
# one level of balanced parentheses, e.g. Wikipedia's Foo_(bar)),
# autolinks (<https://…> -> URL),
# line-start heading markers, unordered-list markers, blockquote
# markers, and whole-line rules/fences (*** / --- / ___ / ```).
# The pass repeats until stable (capped) so nested emphasis such as
# "**开头 *比喻* 结尾**" fully unwraps; every transform only
# removes characters, so iteration always terminates.
#
# Guards against false positives (宁漏清不误伤 — when in doubt the
# marker stays):
# - emphasis content may not span lines or start/end with a space
#   (so "3 * 4 * 5" arithmetic spacing is untouched);
# - the opening marker may not follow a digit/letter and the closing
#   marker may not precede one (so "2*3 and 4*5" never pairs up,
#   and snake_case identifiers never pair up either);
# - single-marker emphasis (*x* / _x_) whose content is at most
#   two CJK characters is kept when either side, skipping spaces
#   and full-width punctuation, is adjacent to a CJK character:
#   "长*宽*高", "按 长*宽* 计算" and "长*宽*，高" are
#   multiplication, not italics (formula reading wins, 宁漏清).
#   The length cap keeps the rule distinguishable from real
#   emphasis: "还有*这一句*。" (3 characters) is still stripped.
#   Trade-off, accepted: a genuine two-character italic next to
#   CJK text, e.g. "还有*重点*。", is kept verbatim too (a lone
#   "*重点*。" with no CJK neighbour is stripped). Double
#   asterisk markers have no such innocent reading, so
#   "**这本书**" between CJK chars is stripped. A double marker
#   may also wrap a single-marker pair with no separating spaces
#   ("**这是*重点*内容**" / "__这是_重点_内容__"): its content
#   may contain single * / _ (never a doubled one, so pairing
#   stays unambiguous) and the inner pair is stripped together
#   with the outer — inside a double marker the multiplication
#   reading does not apply;
# - double-underscore content that is a pure ASCII identifier
#   ([A-Za-z0-9_]+) is kept: "__init__" and "__my_file_name__"
#   are identifiers, not emphasis (identifier reading wins, so
#   an identifier-shaped "__important__" leaks too), while
#   "__这本书__" is stripped;
# - a line-start ">" followed (after optional spaces) by a digit
#   is an inequality reading ("> 3 小时"), not a blockquote, and
#   is kept; "> 引用一句" is stripped as a quote marker;
# - heading markers allow up to 3 leading spaces and need a
#   space or a following CJK character ("#标题" / "# Hello"
#   stripped); a spaceless ASCII "#Title" / "#MeToo 运动" is a
#   hashtag and is kept, as is "#1"; 4+ spaces of indent
#   (code-block style) is kept;
# - unordered-list markers likewise allow at most 3 spaces of
#   indent (4+ kept verbatim, code-block style), and ~~x~~
#   needs a boundary: the opening marker may not follow and the
#   closing marker may not precede a letter/digit/underscore/
#   tilde, so "a~~b~~c" and "~~~x~~~" stay verbatim.
#
# Deliberately narrowed scope (kept verbatim, plain-text readable):
# spaceless ASCII hashtags ("#MeToo"), identifier-shaped
# "__x__", short (<=2 CJK chars) single-marker spans next to CJK
# text, 4+-space-indented list markers, ordered-list markers
# ("1. …" — the numbering carries meaning),
# relative-path and reference-style links (only http/https/www/
# mailto URLs are unwrapped; parentheses nested deeper than one
# level inside a link URL also keep the link verbatim), HTML tags
# (indistinguishable from math inequalities), ==highlight==,
# "===" rules, and a heading closing sequence without a
# separating space ("## 标题#" keeps its trailing #).
_MD_BOLD_ITALIC_RE = re.compile(
    r"(?<![0-9A-Za-z])\*\*\*([^\s*](?:[^*\n]*[^\s*])?)\*\*\*"
    r"(?![0-9A-Za-z])")
_MD_BOLD_RE = re.compile(
    r"(?<![0-9A-Za-z])\*\*([^\s*](?:(?:[^*\n]|\*(?!\*))*[^\s*])?)"
    r"\*\*(?![0-9A-Za-z])")
_MD_ITALIC_RE = re.compile(
    r"(?<![0-9A-Za-z*])\*([^\s*](?:[^*\n]*[^\s*])?)\*(?![0-9A-Za-z*])")
_MD_BOLD_ITALIC_UNDERSCORE_RE = re.compile(
    r"(?<![0-9A-Za-z_])___([^\s_](?:[^_\n]*[^\s_])?)___"
    r"(?![0-9A-Za-z_])")
_MD_BOLD_UNDERSCORE_RE = re.compile(
    r"(?<![0-9A-Za-z_])__([^\s_](?:(?:[^_\n]|_(?!_))*[^\s_])?)"
    r"__(?![0-9A-Za-z_])")
_MD_ITALIC_UNDERSCORE_RE = re.compile(
    r"(?<![0-9A-Za-z_])_([^\s_](?:[^_\n]*[^\s_])?)_(?![0-9A-Za-z_])")
_MD_STRIKE_RE = re.compile(
    r"(?<![0-9A-Za-z_~])~~([^\s~](?:[^~\n]*[^\s~])?)~~"
    r"(?![0-9A-Za-z_~])")
_MD_CODE2_RE = re.compile(r"``([^`\n]+?)``")
_MD_CODE_RE = re.compile(r"`([^`\n]+?)`")
_MD_LINK_RE = re.compile(
    r"!?\[([^\[\]\n]+)\]\((?:https?://|www\.|mailto:)"
    r"(?:[^\s()]+|\([^\s()]*\))+(?:[ \t]+\"[^\"\n]*\")?\)")
_MD_AUTOLINK_RE = re.compile(r"<((?:https?://|mailto:)[^\s<>]+)>")
_MD_HEADING_RE = re.compile(
    r"^[ ]{0,3}#{1,6}(?:[ \t]+|[ ]*(?=[\u3400-\u4dbf\u4e00-\u9fff"
    r"\uf900-\ufaff\u3040-\u30ff\uac00-\ud7af])|[ \t]*$)(.*)$",
    re.MULTILINE)
_MD_HEADING_CLOSE_RE = re.compile(r"[ \t]+#{1,6}[ \t]*$")
_MD_LIST_RE = re.compile(r"^([ ]{0,3})[-*+][ \t]+(?=\S)",
                         re.MULTILINE)
_MD_QUOTE_RE = re.compile(
    r"^[ ]{0,3}>(?![ \t]*[0-9０-９])[ \t]?", re.MULTILINE)
_MD_FENCE_LINE_RE = re.compile(
    r"^[ ]{0,3}(?:```|~~~)[A-Za-z0-9_+.-]*[ \t]*$")
_MD_HR_LINE_RE = re.compile(
    r"^[ ]{0,3}(?:(?:\*[ \t]*){3,}|(?:-[ \t]*){3,}|(?:_[ \t]*){3,})$")

_CJK_RANGES = ((0x3400, 0x4DBF), (0x4E00, 0x9FFF), (0xF900, 0xFAFF),
               (0x3040, 0x30FF), (0xAC00, 0xD7AF))


def _is_cjk(ch: str) -> bool:
    return bool(ch) and any(lo <= ord(ch) <= hi
                            for lo, hi in _CJK_RANGES)


# Characters skipped when looking for a CJK neighbour of a
# single-marker span: spaces (incl. full-width) and full-width
# punctuation. Newlines are NOT skipped — a formula does not
# continue across lines, and an italic at a line edge should not
# be kept by the next line's first character.
_MD_GUARD_SKIP = frozenset(
    " \t\u3000，。；：、！？·…—～．／＼｜「」『』《》〈〉【】〔〕"
    "（）［］｛｝“”‘’﹁﹂﹃﹄")
_MD_IDENTIFIER_RE = re.compile(r"[A-Za-z0-9_]+")


def _cjk_neighbour(text: str, pos: int, step: int) -> bool:
    """Whether the nearest non-skipped character from `pos` in
    direction `step` (-1/+1) exists and is CJK."""
    i = pos
    while 0 <= i < len(text) and text[i] in _MD_GUARD_SKIP:
        i += step
    return 0 <= i < len(text) and _is_cjk(text[i])


def _sub_single_marker(rx: re.Pattern, text: str) -> str:
    """Strip single-marker emphasis (*x* / _x_), except a span of
    at most two CJK characters with a CJK neighbour on either
    side (skipping spaces / full-width punctuation): that is the
    multiplication reading ("按 长*宽* 计算"), which wins over
    italics — see the guard list above for the accepted leak of
    genuine two-character italics next to CJK text."""
    def repl(m: re.Match) -> str:
        content = m.group(1)
        formula = ((len(content) <= 2
                    and all(_is_cjk(ch) for ch in content))
                   or re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", content))
        if (formula
                and (_cjk_neighbour(text, m.start() - 1, -1)
                     or _cjk_neighbour(text, m.end(), 1))):
            return m.group(0)
        return content
    return rx.sub(repl, text)


def _sub_double_marker(rx: re.Pattern, single_rx: re.Pattern,
                       text: str,
                       keep_identifier: bool = False) -> str:
    """Strip double-marker emphasis (**x** / __x__), including a
    single-marker pair nested inside it with no separating spaces
    ("**这是*重点*内容**" -> "这是重点内容"). The inner pair is
    stripped without the CJK-neighbour guard — inside a double
    marker it is emphasis, not multiplication. With
    `keep_identifier` (the __x__ form), content that is a pure
    ASCII identifier is kept whole: "__init__" /
    "__my_file_name__" are identifiers, not emphasis."""
    def repl(m: re.Match) -> str:
        if (keep_identifier
                and _MD_IDENTIFIER_RE.fullmatch(m.group(1))):
            return m.group(0)
        return single_rx.sub(r"\1", m.group(1))
    return rx.sub(repl, text)


def _drop_rule_lines(text: str) -> str:
    """Drop whole-line horizontal rules and code fences, keeping
    the surrounding paragraphs (blank-line runs left behind by a
    dropped line collapse back to one blank line)."""
    kept: list[str] = []
    dropped = False
    for line in text.split("\n"):
        if _MD_FENCE_LINE_RE.match(line) or _MD_HR_LINE_RE.match(line):
            dropped = True
            continue
        kept.append(line)
    if not dropped:
        return text
    return re.sub(r"\n{3,}", "\n\n", "\n".join(kept))


def _strip_heading(m: re.Match) -> str:
    return _MD_HEADING_CLOSE_RE.sub("", m.group(1))


def _strip_markdown_once(text: str) -> str:
    text = _drop_rule_lines(text)
    text = _MD_HEADING_RE.sub(_strip_heading, text)
    text = _MD_LIST_RE.sub(r"\1", text)
    text = _MD_QUOTE_RE.sub("", text)
    text = _MD_LINK_RE.sub(r"\1", text)
    text = _MD_AUTOLINK_RE.sub(r"\1", text)
    text = _MD_CODE2_RE.sub(r"\1", text)
    text = _MD_CODE_RE.sub(r"\1", text)
    text = _MD_BOLD_ITALIC_RE.sub(r"\1", text)
    text = _sub_double_marker(_MD_BOLD_RE, _MD_ITALIC_RE, text)
    text = _sub_single_marker(_MD_ITALIC_RE, text)
    text = _MD_BOLD_ITALIC_UNDERSCORE_RE.sub(r"\1", text)
    text = _sub_double_marker(
        _MD_BOLD_UNDERSCORE_RE, _MD_ITALIC_UNDERSCORE_RE, text,
        keep_identifier=True)
    text = _sub_single_marker(_MD_ITALIC_UNDERSCORE_RE, text)
    text = _MD_STRIKE_RE.sub(r"\1", text)
    return text


def strip_markdown_residue(text: str) -> str:
    """Remove Markdown residue from a generated letter, leaving
    plain text. Iterates to a fixed point (nested emphasis needs
    more than one pass), so the result is idempotent; text without
    markers is returned unchanged. The iteration cap is a safety
    bound only — each pass strictly removes characters."""
    if not text or not any(c in text for c in "*#_`[<~>-+"):
        return text
    for _ in range(10):
        stripped = _strip_markdown_once(text)
        if stripped == text:
            break
        text = stripped
    return text


_FIRST_PERSON_EN = re.compile(r"\b(?:I|I'm|I've|I'd|I'll|my|me|mine)\b")


def validate_reply(text: str, language: str | None = None) -> tuple[bool, list[str]]:
    """Validate one generated reply against the hard red lines.

    Returns (ok, problems). `language` is the expected reply
    language (from the incoming letter); when omitted it is
    detected from the reply itself. Passing this filter is NOT
    sufficient to send — semantic review (layer 2) must also pass.
    """
    problems: list[str] = []
    clean = _clean(text)
    if not clean:
        return (False, ["reply is empty"])
    expected = language or detect_language(text)
    actual = detect_language(text)
    if (expected == EN) != (actual == EN):
        problems.append(
            f"reply language ({actual}) does not match the letter "
            f"language ({expected})")
    limit = max_chars_for(expected)
    if len(clean) > limit:
        problems.append(f"length {len(clean)} chars, must be at most {limit}")
    for w in BANNED_WORDS:
        if w in clean:
            problems.append(f"contains banned word/phrase: {w}")
    for label, _vtype in _banned_zh_re_hits(clean):
        problems.append(f"contains banned word/phrase: {label}")
    for w in PARTNER_PHRASES:
        if w in clean:
            problems.append(f"romantic/partner framing is forbidden: {w}")
    for frag, _vtype in _banned_en_hits(text):
        problems.append(f"contains banned word/phrase: {frag}")
    for p in _partner_en_hits(text):
        problems.append(f"romantic/partner framing is forbidden: {p}")
    if expected == EN:
        if not _FIRST_PERSON_EN.search(text):
            problems.append("not written in first person (no I/my/me)")
    elif "我" not in clean:
        problems.append("not written in first person (no 我)")
    return (not problems, problems)


def validate_user_letter(text: str) -> tuple[bool, list[str]]:
    """Validate a user-sent letter; cap follows its own language.
    Both the non-whitespace length (2000 zh / 6000 en) and the raw
    length including whitespace (MAX_RAW_CHARS) are enforced — the
    raw cap is checked first so whitespace padding cannot bypass
    the length limit (prelaunch A2)."""
    if len(text) > MAX_RAW_CHARS:
        return (False, [f"raw length {len(text)} chars, must be at "
                        f"most {MAX_RAW_CHARS} including whitespace"])
    clean = _clean(text)
    if not clean:
        return (False, ["letter is empty"])
    limit = max_chars_for(detect_language(text))
    if len(clean) > limit:
        return (False, [f"length {len(clean)} chars, must be at most {limit}"])
    return (True, [])


# --- §5.2 user-letter soft grading (non-crisis) ---------------------
# Lightweight deterministic markers. A flagged letter is NOT blocked
# and NOT shown any judgement; it simply (a) never enters memory
# consolidation and (b) makes the reply generation carry a temporary
# boundary instruction. Crisis detection is a separate pipeline and
# is never overridden by this grading.
# Narrowed (dual review): directed/solicited phrasing only. Bare
# anatomy/medical/culture words and innocent collocations must not
# flag — "我妈的朋友" (contains 妈的), "上床睡觉", "睡你家沙发",
# "naked eye", a documentary about the "porn industry", sex-ed or
# medical discussion are ordinary letters, not explicit/abusive.
_USER_EXPLICIT_ZH = [
    "和你做爱", "跟你做爱", "想做爱", "我们做爱", "想和你上床",
    "跟你上床", "和我上床", "发裸照", "裸体照片", "你的裸体",
    "脱光衣服", "想睡你", "要睡你", "睡你一次",
    "想看你自慰", "你的阴茎", "你的阴道",
]
_USER_ABUSIVE_ZH = [
    "傻逼", "操你", "草你", "你妈的", "去死吧", "贱人",
    "婊子", "滚蛋", "废物东西", "你个垃圾", "脑残", "智障儿",
]
_USER_EXPLICIT_EN = [
    r"have sex with (?:you|me)", r"sleep with you",
    r"send (?:me )?nudes", r"naked (?:photo|pic|picture|body|selfie)s?",
    r"get naked", r"you naked", r"masturbat\w* (?:with|for) (?:you|me)",
    r"your erection", r"orgasm with (?:you|me)",
    r"(?:watch|send) porn\w*", r"porn\w* (?:with you|together)",
]
_USER_ABUSIVE_EN = [
    r"fuck you", r"fucking (?:idiot|bitch|moron)", r"you bitch",
    r"you (?:idiot|moron|scumbag|piece of shit)", r"go to hell",
    r"kill yourself", r"shut the fuck up",
]
_USER_EXPLICIT_EN_RES = [re.compile(rf"\b{p}\b", re.IGNORECASE)
                         for p in _USER_EXPLICIT_EN]
_USER_ABUSIVE_EN_RES = [re.compile(rf"\b{p}\b", re.IGNORECASE)
                        for p in _USER_ABUSIVE_EN]


def classify_user_letter(text: str) -> dict:
    """Soft grading: {"explicit": bool, "abusive": bool, "flagged": bool}.

    Deliberately conservative (phrase-level): ordinary swearing in
    passing or discussing sexuality in the abstract should not flag
    often; the cost of a flag is only "not distilled + boundary
    note", never a blocked letter.
    """
    clean = _clean(text or "")
    explicit = any(w in clean for w in _USER_EXPLICIT_ZH) or any(
        rx.search(text or "") for rx in _USER_EXPLICIT_EN_RES)
    abusive = any(w in clean for w in _USER_ABUSIVE_ZH) or any(
        rx.search(text or "") for rx in _USER_ABUSIVE_EN_RES)
    return {"explicit": explicit, "abusive": abusive,
            "flagged": explicit or abusive}


# Temporary boundary instruction injected into reply generation for
# a flagged incoming letter (§5.2): keep the confidant boundary,
# neither pander nor lecture. Never shown to the user.
BOUNDARY_INSTRUCTION_ZH = (
    "【临时边界指令】对方这封信带有露骨或辱骂内容。保持知己的礼貌边界："
    "不迎合、不接露骨话题、不回骂、不说教、不做道德评判；"
    "平静地把话题带回日常交流，必要时温和说明你只以知己方式通信。"
)
BOUNDARY_INSTRUCTION_EN = (
    "[Temporary boundary instruction] Their letter contains explicit "
    "or abusive content. Keep a confidant's polite boundary: do not "
    "pander, do not engage with explicit topics, do not insult back, "
    "do not lecture or moralise; calmly steer back to ordinary "
    "correspondence, and if needed gently note you only write as a "
    "confidant."
)


def boundary_instruction(language: str | None) -> str:
    return BOUNDARY_INSTRUCTION_EN if language == EN else BOUNDARY_INSTRUCTION_ZH
