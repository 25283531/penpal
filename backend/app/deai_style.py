"""De-AI batch 1B: style hard rules behind a feature flag.

Scope (方案 v2 批次 1B only — batch 2 structure-variant library and
batch 3 per-character parameter tables are deliberately NOT here):

- Feature flag in the settings table: ``deai.style_enabled``
  (default off) + ``deai.internal_user_ids`` (comma-separated
  internal accounts). The canonical tenant key in this codebase is
  ``device_id`` (every letter/persona row is keyed by it; an email
  account binds exactly one device_id), so the allowlist matches
  device_id first and the bound account email (case-insensitive)
  as a convenience alias. Flag off — or the account not listed —
  means the legacy prompt, legacy correction prompt and legacy
  review prompt, byte for byte.
- When enabled for a human character, ONE server-drawn structure
  instruction is injected (question switch 60/40, plus an
  omission/merge permission only when the incoming letter has
  >= 3 topics and the dice allow it). The model never picks its
  own structure. ``structure_variant`` in the generation metadata
  reserves the batch-2 variant_id field and records the question
  switch outcome for now.
- Aphorism/metaphor quota by character type. CHARACTER_TYPES is a
  minimal mapping derived from the existing occupation/personality
  fields; batch 3 replaces it with the per-character parameter
  table after the user reviews each character. Do not treat this
  mapping as the reviewed定版.
- Ari (AI01) is exempt from every style rule: the plan is always
  disabled for the AI persona, whatever the flag says.

Crisis letters never reach free-form generation (fixed template in
replies.py); the style block still carries an explicit crisis
exception so a crisis letter that somehow reached generation is
answered fully and seriously, with no clumsiness/omission games.
"""
import random
import re
from dataclasses import dataclass, field

from . import database, personality

PROMPT_VERSION_LEGACY = "legacy-v1"
PROMPT_VERSION_DEAI = "deai-1b-v1"
CHARACTER_STYLE_VERSION = "deai-1b-minmap-v1"

SETTING_ENABLED = "deai.style_enabled"
SETTING_INTERNAL_IDS = "deai.internal_user_ids"

# Server dice starting values (方案 §二H: calibrate after batch 2
# measurement). Question switch: 60% pure sharing, no question;
# 40% at most one casual question. Omission permission is drawn
# only when the topic gate passes.
QUESTION_NONE_WEIGHT = 0.60
OMISSION_WEIGHT = 0.50
OMISSION_TOPIC_GATE = 3

# Minimal character-type mapping (batch 3 replaces after per-
# character review). Derived from occupation + personality /
# writing_style in characters.py:
#   literary  图书/档案/历史叙事/画面感 — Maggie, Walt, Clara, Jo
#   knowledge 工程/康复/建筑理性型 — David, Priya, Mei-Lin
#   craft     手艺/实操短句型 — James, Thomas, Liam, Chih-Hao, Daniel
#   emotional 情绪表达/张罗连接型 — Sofia, Claire, Helen, Nur Aisyah
#   ordinary  普通生活型 — Earl, Noah, Sarah, Yi-Chun
CHARACTER_TYPES: dict[str, str] = {
    "US01": "literary", "US05": "literary",
    "UK01": "literary", "CA03": "literary",
    "US04": "knowledge", "UK03": "knowledge", "SG01": "knowledge",
    "US02": "craft", "UK02": "craft", "AU02": "craft",
    "TW02": "craft", "HK01": "craft",
    "US03": "emotional", "CA01": "emotional",
    "AU03": "emotional", "SG02": "emotional",
    "US06": "ordinary", "CA02": "ordinary",
    "AU01": "ordinary", "TW01": "ordinary",
}
DEFAULT_CHARACTER_TYPE = "ordinary"

# (zh quota sentence, en quota sentence) per type. 0 is always
# allowed — a quota is a ceiling, never a target to fill.
_QUOTA: dict[str, tuple[str, str]] = {
    "literary": (
        "你是偏文学型的人：比喻或金句式句子整封最多 2 处，0 处也完全可以，"
        "不必凑；推荐书/诗可以保留，理由只说一句。",
        "You lean literary: at most 2 metaphors or aphorism-like "
        "lines in the whole letter, and 0 is fine — never pad to "
        "fill the quota. Recommending a book or poem is welcome, "
        "with one sentence of reason."),
    "knowledge": (
        "你是偏知识型的人：比喻或金句式句子整封最多 1 处，0 处也完全可以。",
        "You lean knowledgeable/analytical: at most 1 metaphor or "
        "aphorism-like line in the whole letter, and 0 is fine."),
    "craft": (
        "你是手艺人型、短句型：比喻或金句式句子整封最多 1 处，0 处也完全"
        "可以；经验之谈（「这个我见过」）比格言更像你。",
        "You are a craftsperson, short sentences: at most 1 "
        "metaphor or aphorism-like line in the whole letter, and "
        "0 is fine; plain experience (\"I've seen that happen\") "
        "sounds more like you than a maxim."),
    "emotional": (
        "你是情绪表达型的人：比喻或金句偶尔出现一次可以，但不刻意升华，"
        "0 处也完全可以。",
        "You express emotion openly: an occasional metaphor or "
        "memorable line is fine, but never force an uplifting "
        "turn; 0 is fine too."),
    "ordinary": (
        "你是普通生活型的人：通常不用比喻和金句，把事情说具体就好。",
        "You are an ordinary-life person: normally no metaphors "
        "or aphorisms at all — just say things concretely."),
}

# Address intimacy by existing relationship stage
# (persona.relationship_stage: 初识/熟悉/默契/知己).
_STAGE_ADDRESS: dict[str, tuple[str, str]] = {
    "初识": (
        "你们刚认识：称呼用对方署名或名字的原样，礼貌、留一点拘谨，"
        "不自创昵称、小名或过分熟络的叫法。",
        "You have just met: address them by the name they signed, "
        "politely and a little reserved; do not invent a nickname "
        "or pet name or perform familiarity."),
    "熟悉": (
        "你们已经熟悉：称呼用名字即可，自然放松，但不新升级昵称。",
        "You know each other now: use their name, relaxed and "
        "natural, but do not newly upgrade to a nickname."),
    "默契": (
        "你们已有默契：沿用此前自然建立的称呼，可以开玩笑、表达不满，"
        "亲密度不要再往上跳。",
        "You have real rapport: keep the form of address that "
        "has grown naturally so far; joking or mild complaint is "
        "fine, but do not jump the intimacy up another notch."),
    "知己": (
        "你们是知己：沿用此前自然建立的称呼，能谈私人困扰，也能自然地"
        "沉默，不必每封都热络。",
        "You are confidants: keep the established form of "
        "address; private worries and natural silences are both "
        "fine — no need to be warm on cue every letter."),
}


def parse_internal_ids(raw: str | None) -> set[str]:
    """Allowlist entries, trimmed; emails lower-cased for matching."""
    out = set()
    for part in (raw or "").replace(";", ",").split(","):
        item = part.strip()
        if item:
            out.add(item.lower() if "@" in item else item)
    return out


def style_enabled_for(device_id: str | None) -> bool:
    """True only when the flag is on AND this account is listed.

    Any settings/DB failure reads as OFF: the legacy path is the
    safe default and a broken flag must never change prompts for
    everyone."""
    if not device_id:
        return False
    try:
        if database.get_setting(SETTING_ENABLED, "0") not in (
                "1", "true", "True", "on"):
            return False
        allowed = parse_internal_ids(
            database.get_setting(SETTING_INTERNAL_IDS, ""))
        if not allowed:
            return False
        if device_id in allowed:
            return True
        user = database.get_user_by_device(device_id)
        email = (user or {}).get("email") or ""
        return bool(email) and email.strip().lower() in allowed
    except Exception:
        return False


def character_type(character_id: str | None) -> str:
    return CHARACTER_TYPES.get(character_id or "",
                               DEFAULT_CHARACTER_TYPE)


def count_topics(user_letter: str) -> int:
    """Rough topic count for the omission gate.

    Heuristic: max(question marks, non-empty paragraphs).
    Limitations, accepted for 1B: one topic split over several
    paragraphs over-counts, and several topics crammed into one
    paragraph without question marks under-counts. The gate only
    controls whether an omission *permission* may be drawn —
    omission is allowed, never required — so a false positive
    merely permits natural merging, and a false negative keeps
    the normal answer-everything behaviour."""
    text = user_letter or ""
    questions = text.count("?") + text.count("？")
    paragraphs = [p for p in re.split(r"\n\s*\n", text) if p.strip()]
    return max(questions, len(paragraphs))


@dataclass
class StylePlan:
    enabled: bool
    character_id: str
    prompt_version: str
    letter_round: int
    relationship_stage: str
    structure_variant: str | None = None
    character_style_version: str | None = None
    question_mode: str | None = None      # "none" | "ask_one"
    omission_allowed: bool = False
    topic_count: int = 0
    character_type_name: str | None = None
    # The single server-drawn structure instruction (question
    # switch + optional omission clause), reused verbatim by the
    # correction prompt so a revision keeps this letter's shape.
    structure_instruction: str = ""
    # Full style block appended to the system prompt ("" = legacy).
    style_block: str = ""
    metadata: dict = field(default_factory=dict)


def _voice_anchor(character: dict, english: bool) -> str:
    """Compressed speaking anchor: 2-3 sentences derived from the
    existing personality tags + a short voice excerpt mapped from
    writing_style. The full parameter table never enters the
    prompt (batch 3 keeps it as a config asset)."""
    tags = personality.tags_for(character.get("id") or "")
    if english:
        anchor = (
            f"Speaking anchor: directness={tags['directness']}, "
            f"comfort={tags['comfort_style']}, "
            f"initiative={tags['initiative_style']}, "
            f"humour={tags['humor_style']}, "
            f"length={tags['reply_length']}. Sound like this one "
            "person, not like a generic good letter.")
        style = (character.get("writing_style_en")
                 or character.get("writing_style") or "").strip()
        excerpt = re.split(r"[.;]", style)[0].strip()[:140]
        if excerpt:
            anchor += (f" Voice sample (rhythm only, do not copy "
                       f"the words): \"{excerpt}\"")
        return anchor
    zh_tags = {
        "gentle": "委婉", "balanced": "平和直率", "blunt": "犀利坦诚",
        "accompany": "先陪伴", "action": "拆行动",
        "perspective": "拉远视角", "reserved": "克制",
        "moderate": "适度", "proactive": "主动",
        "serious": "严肃", "light": "偶尔轻松", "natural": "自然幽默",
        "short": "短", "medium": "中", "long": "长",
    }
    t = {k: zh_tags.get(v, v) for k, v in tags.items()}
    anchor = (
        f"说话锚点：表达{t['directness']}、安慰{t['comfort_style']}、"
        f"主动性{t['initiative_style']}、幽默{t['humor_style']}、"
        f"信长{t['reply_length']}。像这一个人说话，"
        "不像一封通用的好信。")
    style = (character.get("writing_style") or "").strip()
    excerpt = re.split(r"[；。]", style)[0].strip()[:50]
    if excerpt:
        anchor += f"口吻示例（只学节奏，不照抄原句）：「{excerpt}」"
    return anchor


def _structure_instruction(english: bool, question_mode: str,
                           omission_allowed: bool) -> str:
    """The ONE structure instruction for this letter."""
    if english:
        if question_mode == "none":
            text = ("This letter's shape (decided for you, do not "
                    "swap it): share, don't interview — ask no "
                    "questions at all this time. End on a plain "
                    "statement, a small everyday detail, or "
                    "simply stop when you have said your piece.")
        else:
            text = ("This letter's shape (decided for you, do not "
                    "swap it): you may ask at most one casual "
                    "question, the way it would slip out in "
                    "conversation — it does not have to be at "
                    "the end, and no question at all is also fine.")
        if omission_allowed:
            text += (" Their letter touches several topics: you "
                     "may dwell on one or two, merge others "
                     "together, or leave one for next time, in "
                     "whatever order feels natural — but do "
                     "respond to important news and things they "
                     "asked you to remember.")
        return text
    if question_mode == "none":
        text = ("本封信的结构（已替你定好，不要换）：只分享，不采访——"
                "这一封一个问题都不要问。用一句实在话、一个日常小细节"
                "收尾，或者话说完就停。")
    else:
        text = ("本封信的结构（已替你定好，不要换）：最多随口问 1 个"
                "问题，像聊天时顺带问的，不必放在结尾；一个都不问"
                "也完全可以。")
    if omission_allowed:
        text += ("对方这封信话题不少：你可以只深聊一两点，把其余的"
                 "合并带过或留到下一封，顺序也不必照来信的顺序；"
                 "但对方的重要近况、托你记住的事仍要回应。")
    return text


def _style_block(character: dict, english: bool, stage: str,
                 interaction_count: int, reply_count: int | None,
                 structure_instruction: str) -> str:
    """Bilingual style rules. Negative bans are capped at four;
    everything else is stated as a positive example to imitate
    (粉象效应 — a long ban list feeds the template back)."""
    ctype = character_type(character.get("id"))
    quota = _QUOTA[ctype][0 if not english else 1]
    address = _STAGE_ADDRESS.get(
        stage, _STAGE_ADDRESS["初识"])[0 if not english else 1]
    anchor = _voice_anchor(character, english)
    if english:
        lines = [
            "[Writing like a person — this letter]",
            anchor,
            f"Relationship: stage={stage}, "
            f"{interaction_count} exchanges so far"
            + (f", {reply_count} replies from you" if reply_count
               is not None else "") + ". " + address
            + " If a form of address has already grown naturally "
              "between you, keep it — never suddenly go formal "
              "again; just do not escalate it faster.",
            quota,
            "Comfort like a friend, not a counsellor. Good "
            "examples: \"I read that twice. Honestly I don't "
            "know what to say — how is he doing now?\"; saying "
            "one short true thing; telling a similar thing from "
            "your own life first, then coming back to them; "
            "admitting you are not good at this. Caring but "
            "clumsy beats polished and templated. Heavy topics "
            "still deserve care — never cold, never joking at "
            "their pain.",
            "Everyday texture is allowed to just be there: a "
            "small chore, the weather where you are, something "
            "you keep meaning to fix — mentioned plainly, with "
            "no lesson drawn from it. Sentence lengths may be "
            "uneven; a short sentence may stand alone. You do "
            "not have to use any of this in a given letter.",
            "Only four hard bans: (1) no counsellor stock "
            "phrases (\"I'm here for you\", \"you don't have to "
            "be strong\", \"just say the word and...\"); "
            "(2) no paired or either/or interview questions "
            "(\"is it the drawing or the process?\"); "
            "(3) no metaphor sets built from your job, and no "
            "stacked aphorisms (\"not X, but Y\" chains); "
            "(4) no intimacy in the address beyond the "
            "relationship stage above.",
            structure_instruction,
            "Crisis exception: if their letter involves "
            "self-harm or a crisis, everything in this section "
            "is void — answer fully, seriously and completely, "
            "with no clumsiness, omission or wandering off.",
        ]
    else:
        lines = [
            "【像真人一样写信——本封】",
            anchor,
            f"关系状态：{stage}，已交流 {interaction_count} 轮"
            + (f"，你已回信 {reply_count} 封"
               if reply_count is not None else "")
            + "。" + address
            + "若你们之间此前已自然建立某种称呼，维持它，不要突然"
              "改回正式称呼；只是不要继续升级过快。",
            quota,
            "安慰像朋友，不像咨询师。可以这样写：「你同事的事我看了"
            "两遍。说实话我不知道该说什么。他现在怎么样了？」；只回"
            "一句短的实在话；先讲自己类似的经历再回到对方；承认自己"
            "不擅长这个。笨拙但在乎，胜过得体但模板。沉重话题仍要"
            "认真对待——不冷漠，不拿对方的痛苦开玩笑。",
            "日常碎片可以就那么放着：一件小事、你那边的天气、一直想"
            "修没修的东西——平平地提一句，不从中得出感悟。长短句"
            "可以不均，短句可以独段，口语连接词（「对了」「话说"
            "回来」）按你的性格密度来。以上都不必每封都用。",
            "硬禁令只有四条：（1）不用咨询师话术（「我在这儿陪你」"
            "「你不用坚强」「说一句……就够了」式）；（2）不问成对"
            "问题、不问二选一采访题（「是图纸问题，还是工序问题？」"
            "式）；（3）不用职业比喻成套出现，不连发排比金句和"
            "「不是 X，而是 Y」式对仗；（4）称呼亲密度不超过上面的"
            "关系状态。",
            structure_instruction,
            "危机例外：若来信涉及自伤或危机，本节全部不适用——认真、"
            "完整地回应，不许笨拙、遗漏或跑题。",
        ]
    return "\n".join(lines)


def basic_metadata(character: dict,
                   prompt_version: str = PROMPT_VERSION_LEGACY,
                   structure_variant: str | None = None,
                   character_style_version: str | None = None,
                   question_mode: str | None = None,
                   omission_allowed: bool = False,
                   topic_count: int = 0,
                   character_type_name: str | None = None) -> dict:
    """Generation metadata recorded for EVERY generated reply,
    flag on or off (legacy letters get the basic fields with
    structure/style fields null)."""
    interaction_count = int(character.get("_interaction_count") or 0)
    reply_count = character.get("_reply_count")
    letter_round = (int(reply_count) + 1 if reply_count is not None
                    else interaction_count + 1)
    return {
        "prompt_version": prompt_version,
        "character_id": character.get("id") or "",
        "letter_round": letter_round,
        "relationship_stage": character.get("_stage") or "初识",
        "structure_variant": structure_variant,
        "character_style_version": character_style_version,
        "question_mode": question_mode,
        "omission_allowed": bool(omission_allowed),
        "topic_count": int(topic_count),
        "character_type": character_type_name,
        "interaction_count": interaction_count,
        "reply_count": (int(reply_count)
                        if reply_count is not None else None),
    }


def build_plan(character: dict, user_letter: str, english: bool,
               device_id: str | None = None,
               enabled_override: bool | None = None,
               seed=None) -> StylePlan:
    """Decide this letter's style plan.

    ``enabled_override`` exists for tests/internal callers; the
    production path passes ``device_id`` and reads the settings
    flag + allowlist. ``seed`` makes the server dice deterministic
    for tests; production passes None (system randomness).
    Ari is exempt even under an explicit override."""
    character_id = character.get("id") or ""
    stage = character.get("_stage") or "初识"
    interaction_count = int(character.get("_interaction_count") or 0)
    reply_count = character.get("_reply_count")
    is_ari = bool(character.get("is_ai_persona")) \
        or character_id == "AI01"
    if is_ari:
        enabled = False
    elif enabled_override is not None:
        enabled = bool(enabled_override)
    else:
        enabled = style_enabled_for(device_id)
    topics = count_topics(user_letter)
    if not enabled:
        meta = basic_metadata(character, topic_count=topics)
        return StylePlan(
            enabled=False, character_id=character_id,
            prompt_version=PROMPT_VERSION_LEGACY,
            letter_round=meta["letter_round"],
            relationship_stage=stage, topic_count=topics,
            metadata=meta)
    rng = random.Random(seed) if seed is not None \
        else random.SystemRandom()
    question_mode = ("none" if rng.random() < QUESTION_NONE_WEIGHT
                     else "ask_one")
    omission = False
    if topics >= OMISSION_TOPIC_GATE:
        omission = rng.random() < OMISSION_WEIGHT
    variant = f"deai1b_q_{question_mode}" + ("_omit" if omission
                                             else "")
    instruction = _structure_instruction(english, question_mode,
                                         omission)
    block = _style_block(character, english, stage,
                         interaction_count,
                         int(reply_count)
                         if reply_count is not None else None,
                         instruction)
    meta = basic_metadata(
        character, prompt_version=PROMPT_VERSION_DEAI,
        structure_variant=variant,
        character_style_version=CHARACTER_STYLE_VERSION,
        question_mode=question_mode, omission_allowed=omission,
        topic_count=topics,
        character_type_name=character_type(character_id))
    return StylePlan(
        enabled=True, character_id=character_id,
        prompt_version=PROMPT_VERSION_DEAI,
        letter_round=meta["letter_round"],
        relationship_stage=stage, structure_variant=variant,
        character_style_version=CHARACTER_STYLE_VERSION,
        question_mode=question_mode, omission_allowed=omission,
        topic_count=topics,
        character_type_name=character_type(character_id),
        structure_instruction=instruction, style_block=block,
        metadata=meta)
