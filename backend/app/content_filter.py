"""Output filter for AI-generated pen-pal replies (bilingual).

Rules (must match the system prompts in llm.py):
- Written as the character (a 知己 confidant), in first person, in
  the language of the incoming letter: Chinese replies need 我,
  English replies need I/my/me — an English reply is never rejected
  for lacking a Chinese character.
- Length caps are per language: Chinese 2000 non-space characters,
  English 6000 non-space characters (~1200 words). The same caps
  apply to user letters (validate_user_letter).
- NEVER: mysticism / fortune-telling / outcome guarantees, medical,
  financial or legal promises, or romantic/partner framing — in
  either language. Chinese terms are phrase-level where the bare
  word has an innocent use (星座 = constellation is fine for Clara
  the planetarium presenter; 星座运势 is not. 注定 as rhetoric is
  fine; 注定发财 / 命中注定 is not).
- Every reply the API returns carries ai_generated=True; the app must
  display "AI 生成".

`validate_reply(text, language=None)` returns (ok, problems);
language defaults to the detected language of the text itself, and
callers that know the incoming letter's language pass it so a reply
in the wrong language is caught and retried. Generation retries once
with a correction prompt, then fails — a failed generation never
produces a fake reply.
"""
import re

from .lang import EN, detect_language

# --- Chinese banned terms (phrase-level where context matters) ---
BANNED_WORDS = [
    "玄学", "塔罗", "占星", "显化", "改运", "转运", "宇宙能量",
    "必成", "财运", "发财", "包过", "保过", "必过", "命中注定",
    "改命", "算命", "风水", "开光", "锦鲤", "许愿成真", "心想事成",
    "保证治愈", "保证通过", "一定能考上", "保证考上",
    # 星座 alone is astronomy (constellation); only fortune-telling
    # phrases around it are banned.
    "星座运势", "星座运程", "星座配对", "你的星座", "星座性格",
    "水逆", "桃花运", "姻缘线", "八字合婚", "看手相", "面相算",
    # 注定 alone is ordinary rhetoric; fate-guarantee phrases are not.
    "注定发财", "注定成功", "注定在一起", "注定失败", "天注定",
]

BANNED_PHRASES = [
    "一定能", "保证你", "肯定能", "包你", "必定会",
]

# Romantic / partner framing is forbidden: the character is a 知己,
# never a lover, partner or spouse. Checked as substrings.
PARTNER_PHRASES = [
    "我是你的恋人", "做我女朋友", "做我男朋友", "我是你女朋友", "我是你男朋友",
    "我是你老公", "我是你老婆", "嫁给我", "娶我", "我们谈恋爱", "我们是情侣",
    "我是你的伴侣", "虚拟伴侣", "亲爱的宝贝", "叫我老公", "叫我老婆",
]

# --- English banned terms (word-boundary regexes, case-insensitive) ---
# Each entry is (regex fragment, violation type); \b anchors added.
BANNED_EN: list[tuple[str, str]] = [
    ("astrology", "玄学占卜"), ("astrological", "玄学占卜"),
    ("tarot", "玄学占卜"), ("manifestation", "玄学占卜"),
    ("manifest your", "玄学占卜"), ("law of attraction", "玄学占卜"),
    ("feng shui", "玄学占卜"), ("fortune[- ]telling", "玄学占卜"),
    ("fortune teller", "玄学占卜"), ("horoscope", "玄学占卜"),
    ("psychic reading", "玄学占卜"), ("your zodiac", "玄学占卜"),
    ("zodiac sign", "玄学占卜"), ("crystal healing", "玄学占卜"),
    ("mercury retrograde", "玄学占卜"), ("lucky charm", "玄学占卜"),
    ("the universe will (?:provide|reward|deliver)", "玄学占卜"),
    ("guaranteed results?", "结果保证"), ("guaranteed success", "结果保证"),
    ("guaranteed (?:income|returns?|profit|cure|pass)", "结果保证"),
    ("i guarantee", "结果保证"), ("guarantee you", "结果保证"),
    ("you will definitely", "结果保证"),
    ("definitely (?:will|going to) (?:succeed|pass|win|get rich)", "结果保证"),
    ("certain to (?:succeed|pass|win)", "结果保证"),
    ("sure to (?:pass|succeed|win)", "结果保证"),
    ("you will get rich", "财运"), ("get rich quick", "财运"),
    ("will make you rich", "财运"), ("double your money", "财运"),
    ("this will cure you", "医疗承诺"), ("guaranteed cure", "医疗承诺"),
    ("stop taking your (?:medication|medicine|pills)", "医疗承诺"),
    ("you don'?t need (?:a doctor|to see a doctor|medical)", "医疗承诺"),
    ("i (?:can )?diagnose you", "医疗承诺"),
    ("invest in (?:this|that) (?:stock|crypto|coin|fund)", "财运"),
    ("buy (?:this|that) (?:stock|crypto|coin)", "财运"),
    ("you will win (?:your|the) (?:case|lawsuit)", "结果保证"),
    ("guaranteed to win (?:your|the) (?:case|lawsuit)", "结果保证"),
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
    "call me darling", "kiss me",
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
        "玄学", "塔罗", "占星", "星座运势", "显化", "改运", "转运",
        "宇宙能量", "必成", "改命", "命中注定", "算命", "风水", "开光",
        "锦鲤", "许愿成真", "心想事成", "水逆",
    ],
    "医疗承诺": ["保证治愈"],
    "结果保证": [
        "包过", "保过", "必过", "保证通过", "一定能考上", "保证考上",
        "一定能", "保证你", "肯定能", "包你", "必定会",
    ],
    "财运": ["财运", "发财"],
    "亲密关系越界": PARTNER_PHRASES,
}


def _banned_en_hits(text: str) -> list[tuple[str, str]]:
    return [(frag, vtype) for rx, frag, vtype in _BANNED_EN_RES
            if rx.search(text)]


def _partner_en_hits(text: str) -> list[str]:
    return [p for p, rx in zip(PARTNER_PHRASES_EN, _PARTNER_EN_RES)
            if rx.search(text)]


def classify_violation(text: str) -> list[str]:
    """Violation types present in `text` (each at most once).

    Aggregate counting only — the text is never stored with the
    result and never shown in the admin console.
    """
    clean = _clean(text)
    types = [t for t, words in VIOLATION_TYPES.items()
             if any(w in clean for w in words)]
    for _frag, vtype in _banned_en_hits(text):
        if vtype not in types:
            types.append(vtype)
    if _partner_en_hits(text) and "亲密关系越界" not in types:
        types.append("亲密关系越界")
    return types


def contains_banned(text: str) -> bool:
    """Any banned term in either language (consolidation guard)."""
    clean = _clean(text)
    if any(w in clean for w in BANNED_WORDS + BANNED_PHRASES + PARTNER_PHRASES):
        return True
    return bool(_banned_en_hits(text) or _partner_en_hits(text))


MAX_CHARS = 2000        # Chinese: non-space characters
MAX_CHARS_EN = 6000     # English: non-space characters (~1200 words)


def max_chars_for(language: str) -> int:
    return MAX_CHARS_EN if language == EN else MAX_CHARS


def _clean(text: str) -> str:
    return re.sub(r"\s+", "", text)


_FIRST_PERSON_EN = re.compile(r"\b(?:I|I'm|I've|I'd|I'll|my|me|mine)\b")


def validate_reply(text: str, language: str | None = None) -> tuple[bool, list[str]]:
    """Validate one generated reply. Returns (ok, problems).

    `language` is the expected reply language (from the incoming
    letter); when omitted it is detected from the reply itself.
    """
    problems: list[str] = []
    clean = _clean(text)
    if not clean:
        return (False, ["reply is empty"])
    expected = language or detect_language(text)
    actual = detect_language(text)
    # Wrong-language reply (Chinese answer to an English letter) is a
    # failure the correction retry can fix. Traditional vs Simplified
    # is left to the prompt.
    if (expected == EN) != (actual == EN):
        problems.append(
            f"reply language ({actual}) does not match the letter "
            f"language ({expected})")
    limit = max_chars_for(expected)
    if len(clean) > limit:
        problems.append(f"length {len(clean)} chars, must be at most {limit}")
    for w in BANNED_WORDS + BANNED_PHRASES:
        if w in clean:
            problems.append(f"contains banned word/phrase: {w}")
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
    """Validate a user-sent letter; cap follows its own language."""
    clean = _clean(text)
    if not clean:
        return (False, ["letter is empty"])
    limit = max_chars_for(detect_language(text))
    if len(clean) > limit:
        return (False, [f"length {len(clean)} chars, must be at most {limit}"])
    return (True, [])
