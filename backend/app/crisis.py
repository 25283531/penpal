"""Self-harm / suicide crisis protocol for user letters.

Design (deliberately conservative and template-based):

- Detection is a small explicit-phrase list (Chinese + English) for
  CLEAR self-harm / suicidal expression only. Ordinary low mood
  ("心情不好", "压力大", "想哭") must NOT trigger it — a false
  crisis reply to a merely sad letter would break trust in the
  product and train users to ignore the real thing. Obvious
  negations / prevention talk ("不想自杀", "自杀预防") are stripped
  before matching.
- A crisis letter NEVER goes through free-form LLM generation. The
  reply is a fixed, human-reviewed template (empathy + crisis
  resources + encouragement to reach a real person), so no model
  output can ever encourage, instruct, or improvise around
  self-harm. The template is written in the character's first
  person so it still reads as a letter, and it states plainly that
  the writer is an AI virtual character, not a therapist and not a
  substitute for real help.
- Timing: slow letters normally reply in 1-3 days. A crisis letter
  is expedited to same-day (see main.send_letter) and the send
  response carries the resources immediately, so help information
  does not wait for the reply cycle.
- Privacy: detection results are only ever recorded as an aggregate
  counter (violation_stats type "危机转介", count per day — no text,
  no device id), same as classify_violation aggregates. The letter
  itself stays encrypted at rest like every other letter.
- Resources are per deployment region. CRISIS_REGION (env, default
  "CN") selects the list; numbers MUST be re-verified against the
  deployment region before launch and periodically after — hotline
  numbers change.
"""
import re

from .config import settings

# region -> list of (name, number, note). Verify before deployment.
CRISIS_RESOURCES: dict[str, list[dict[str, str]]] = {
    "CN": [
        {"name": "全国统一心理援助热线", "number": "12356",
         "note": "服务时间以当地公布为准"},
        {"name": "北京心理危机研究与干预中心", "number": "010-82951332",
         "note": "24 小时"},
        {"name": "紧急情况", "number": "110 / 120",
         "note": "如有立即危险，请先拨打，或拨打当地紧急电话"},
    ],
    # Reserved for overseas deployment; verify local numbers first.
    "US": [
        {"name": "Suicide and Crisis Lifeline", "number": "988",
         "note": "24/7, call or text"},
        {"name": "Emergency", "number": "911",
         "note": "if in immediate danger"},
    ],
}

# Phrases removed before matching so that explicitly denying or
# discussing prevention does not trigger the protocol.
_NEGATIONS = [
    "不想自杀", "不会自杀", "没想过自杀", "没有想自杀", "从没想过自杀",
    "不是想自杀", "我不想死", "我不想伤害自己",
    "自杀预防", "预防自杀", "防止自杀", "珍爱生命", "远离自杀",
    "not suicidal", "don't want to die", "do not want to die",
    "don't want to kill myself", "do not want to kill myself",
    "never kill myself", "suicide prevention", "prevent suicide",
]

# Explicit self-harm / suicidal expression only. Keep this list
# narrow: every entry should be something a person would write when
# expressing their own intent or urge, not general sadness.
_CRISIS_PHRASES_CN = [
    "自杀", "自尽", "轻生", "想死", "不想活了", "不想活下去",
    "活不下去", "活着没意思", "活着没有意思", "结束自己的生命",
    "结束我的生命", "了结自己", "自残", "割腕", "想伤害自己",
    "伤害自己", "弄死自己", "一死了之", "寻短见",
]
_CRISIS_PHRASES_EN = [
    "kill myself", "end my life", "want to die", "wanna die",
    "suicidal", "suicide", "hurt myself", "harm myself",
    "self-harm", "self harm", "no reason to live",
    "better off dead", "end it all",
]


# Minimal traditional -> simplified map covering every character the
# phrase / negation lists above rely on, so traditional-Chinese
# letters ("我真的想自殺了") match the same lists. Deliberately not a
# general converter.
_TRAD_TO_SIMP = str.maketrans({
    "殺": "杀", "盡": "尽", "輕": "轻", "著": "着", "沒": "没",
    "結": "结", "殘": "残", "傷": "伤", "尋": "寻", "見": "见",
    "會": "会", "過": "过", "從": "从", "預": "预", "愛": "爱",
    "遠": "远", "麼": "么", "麽": "么", "還": "还", "這": "这",
    "個": "个", "們": "们", "為": "为", "厭": "厌", "絕": "绝",
    "裡": "里",
})


def _normalize(text: str) -> str:
    return re.sub(r"\s+", " ", text.lower().translate(_TRAD_TO_SIMP)).strip()


def detect_crisis(text: str) -> bool:
    """True only for explicit self-harm / suicidal expression."""
    clean = _normalize(text)
    compact = clean.replace(" ", "")
    for neg in _NEGATIONS:
        # Replace with a space, not "": deleting an English negation
        # outright could glue the neighbouring words into a phrase
        # that was never written.
        clean = clean.replace(neg, " ")
        compact = compact.replace(neg.replace(" ", ""), "")
    if any(p in compact for p in _CRISIS_PHRASES_CN):
        return True
    return any(p in clean for p in _CRISIS_PHRASES_EN)


# Generic fallback for regions without a verified resource list:
# no specific numbers (never show another region's hotlines), and
# no error either -- a configuration gap must not surface to the
# user as an irrelevant error message in the app.
_GENERIC_RESOURCES = [
    {"name": "暂未获取当地统一援助热线", "number": "请联系身边信任的人",
     "note": "如有立即危险，请先拨当地紧急电话"},
]


def crisis_resources(region: str | None = None) -> list[dict[str, str]]:
    """Resource list for the deployment region (default from env).

    Unknown/unconfigured region returns the generic fallback above
    instead of another region's numbers or an error.
    """
    key = (region or settings.CRISIS_REGION or "CN").upper()
    return CRISIS_RESOURCES.get(key, _GENERIC_RESOURCES)


def contains_crisis_content(text: str | None) -> bool:
    """True if stored text carries crisis expression or our template.

    Used to keep HISTORICAL crisis content (memories / persona
    summary distilled by older versions) out of later LLM context
    and consolidation prompts, same isolation as new crisis letters.
    """
    if not text:
        return False
    return detect_crisis(text) or is_crisis_template(text)


def is_crisis_template(text: str) -> bool:
    """True for our own fixed crisis template reply (AI direction).

    Used to keep the template itself out of later LLM context /
    memory consolidation, same as the user's crisis letter.
    """
    return ("全国统一心理援助热线" in text
            or "Suicide and Crisis Lifeline" in text
            or "暂未获取当地统一援助热线" in text)


def crisis_reply_text(character_name: str, region: str | None = None) -> str:
    """Fixed template reply for a crisis letter.

    Human-reviewed text; the only interpolation is the character
    name and the regional resource list. Must keep passing
    content_filter.validate_reply (first person, no banned phrases).
    """
    lines = "\n".join(
        f"· {r['name']}：{r['number']}（{r['note']}）"
        for r in crisis_resources(region)
    )
    return (
        f"我是{character_name}。读到你这封信，我很担心你，也很庆幸你愿意"
        "把这些话写下来、寄给我。你现在承受的痛苦是真实的，你不需要"
        "一个人扛着它。\n\n"
        "我必须坦白跟你说：我是 AI 生成的虚拟人物，不是真人，也不是"
        "心理咨询师。我没办法真正陪在你身边，更不能替代真人的帮助。"
        "所以我希望你现在就联系能真正帮到你的人——下面这些热线都有"
        "受过训练的真人接听，你不需要先整理好情绪再打：\n"
        f"{lines}\n\n"
        "如果你身边有可以信任的人，请把你现在的感受告诉他，请他陪你"
        "待一会儿；如果一时找不到人，就先拨上面的电话。如果你觉得"
        "自己可能马上会伤害自己，请先拨紧急电话（或当地紧急电话），"
        "或者去最近的医院急诊，先让自己处在安全的地方。\n\n"
        "这一封信最想说的是：请先让真人帮你度过这一刻——联系你信任"
        "的人，或者上面的专业热线。不要把我这个虚拟人物当成唯一的"
        "支持，我能做的只有写下这些话，真正能陪你、帮你的是现实里"
        "的人。等你缓过来一点，再慢慢把后来的事写给我，我都愿意听。"
    )
