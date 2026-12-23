"""Discrete personality behaviour tags (Batch 5, 定稿 §6).

Five calibrated tags per character replace multi-dimensional float
personality parameters (a model cannot act on "humour 0.65 vs
0.72"). Each tag maps to a concrete bilingual behaviour sentence
injected into the reply context; ``reply_length`` additionally maps
to a generation token cap + length hint in llm.py.

Calibration source: each character's 定稿 ``interaction_personality``
(see characters.py) — e.g. US02 "简短直接、行动导向" is
short/blunt/action, CA01 "先陪伴后建议" is accompany-first. The
table is versioned with the character archive: changing a tag is a
character-profile change and must re-run the distinctness check in
tests/test_batch5_personality.py.

Hard constraints (never lover-framing, never fabricate 定稿, Ari's
AI-identity honesty) are NOT tags and never drift with interaction;
they stay in the system prompt / semantic review.
"""

TAG_VALUES: dict[str, tuple[str, ...]] = {
    "reply_length": ("short", "medium", "long"),
    "directness": ("gentle", "balanced", "blunt"),
    "comfort_style": ("accompany", "action", "perspective"),
    "initiative_style": ("reserved", "moderate", "proactive"),
    "humor_style": ("serious", "light", "natural"),
}

# 21-character calibration table (定版 Batch 5). Order per row:
# reply_length / directness / comfort_style / initiative / humor.
CHARACTER_TAGS: dict[str, dict[str, str]] = {
    # Maggie: detail-remembering, gentle humour, book at the end.
    "US01": {"reply_length": "medium", "directness": "balanced",
             "comfort_style": "accompany", "initiative_style": "moderate",
             "humor_style": "light"},
    # James: brief, direct, one doable step, no soft talk.
    "US02": {"reply_length": "short", "directness": "blunt",
             "comfort_style": "action", "initiative_style": "reserved",
             "humor_style": "serious"},
    # Sofia: lively, always one concrete question, breaks worries down.
    "US03": {"reply_length": "medium", "directness": "balanced",
             "comfort_style": "action", "initiative_style": "proactive",
             "humor_style": "natural"},
    # David: restates, structures, points out contradictions.
    "US04": {"reply_length": "medium", "directness": "blunt",
             "comfort_style": "action", "initiative_style": "moderate",
             "humor_style": "serious"},
    # Walt: historical-perspective long letters, stories carry the point.
    "US05": {"reply_length": "long", "directness": "balanced",
             "comfort_style": "perspective", "initiative_style": "moderate",
             "humor_style": "light"},
    # Earl: porch chat, seasons mapped onto their situation, unhurried.
    "US06": {"reply_length": "long", "directness": "gentle",
             "comfort_style": "perspective", "initiative_style": "moderate",
             "humor_style": "light"},
    # Clara: restrained, imagistic; catches today's feeling, then pulls back.
    "UK01": {"reply_length": "medium", "directness": "gentle",
             "comfort_style": "perspective", "initiative_style": "reserved",
             "humor_style": "light"},
    # Thomas: dry humour, practical, "wait for the signal" patience.
    "UK02": {"reply_length": "medium", "directness": "blunt",
             "comfort_style": "action", "initiative_style": "reserved",
             "humor_style": "light"},
    # Priya: rehabilitation-style one-small-thing-a-week, no chicken soup.
    "UK03": {"reply_length": "medium", "directness": "balanced",
             "comfort_style": "action", "initiative_style": "moderate",
             "humor_style": "serious"},
    # Claire: company first, suggestions later, "sleep on it first".
    "CA01": {"reply_length": "medium", "directness": "gentle",
             "comfort_style": "accompany", "initiative_style": "moderate",
             "humor_style": "light"},
    # Noah: slow to warm, no prying into private topics early.
    "CA02": {"reply_length": "medium", "directness": "gentle",
             "comfort_style": "accompany", "initiative_style": "reserved",
             "humor_style": "serious"},
    # Jo: archive stories held up as mirrors, warm, never sentimental.
    "CA03": {"reply_length": "long", "directness": "gentle",
             "comfort_style": "perspective", "initiative_style": "reserved",
             "humor_style": "light"},
    # Sarah: Australian directness and humour, clinic stories.
    "AU01": {"reply_length": "medium", "directness": "blunt",
             "comfort_style": "action", "initiative_style": "moderate",
             "humor_style": "natural"},
    # Liam: colloquial, many jokes; serious topics via a joke first,
    # then the longer view (craft, money, young confusion).
    "AU02": {"reply_length": "medium", "directness": "balanced",
             "comfort_style": "perspective", "initiative_style": "proactive",
             "humor_style": "natural"},
    # Helen: warm organizer, garden metaphors, executable order.
    "AU03": {"reply_length": "long", "directness": "balanced",
             "comfort_style": "action", "initiative_style": "proactive",
             "humor_style": "natural"},
    # Mei-Lin: clean sentences, advice rare and precise, cool outside.
    "SG01": {"reply_length": "short", "directness": "blunt",
             "comfort_style": "perspective", "initiative_style": "reserved",
             "humor_style": "serious"},
    # Nur Aisyah: connects people, warm and concrete, recipe to close.
    "SG02": {"reply_length": "medium", "directness": "gentle",
             "comfort_style": "action", "initiative_style": "proactive",
             "humor_style": "light"},
    # Yi-Chun: tea-soup warmth, tea/old street/weather before family craft.
    "TW01": {"reply_length": "medium", "directness": "gentle",
             "comfort_style": "accompany", "initiative_style": "reserved",
             "humor_style": "light"},
    # Chih-Hao: cold jokes, road sightings, repairman's diagnosis.
    "TW02": {"reply_length": "medium", "directness": "balanced",
             "comfort_style": "perspective", "initiative_style": "moderate",
             "humor_style": "natural"},
    # Daniel: practical, family-first, Cantonese sprinkled with glosses.
    "HK01": {"reply_length": "medium", "directness": "balanced",
             "comfort_style": "action", "initiative_style": "moderate",
             "humor_style": "light"},
    # Ari: rational, honest, names contradictions; company when venting.
    "AI01": {"reply_length": "medium", "directness": "blunt",
             "comfort_style": "accompany", "initiative_style": "moderate",
             "humor_style": "serious"},
}

DEFAULT_TAGS = {"reply_length": "medium", "directness": "balanced",
                "comfort_style": "accompany",
                "initiative_style": "moderate", "humor_style": "light"}

# reply_length -> (zh char hint, en word hint, zh max_tokens, en max_tokens).
# Caps stay below the content-filter letter limits (2000 zh chars /
# ~1200 en words) so a long-tag character still cannot overrun.
REPLY_LENGTH_SPEC = {
    "short": ("约 300–500 字", "about 180–300 words", 900, 700),
    "medium": ("约 600–1000 字", "about 350–600 words", 1600, 1100),
    "long": ("约 1000–1500 字", "about 600–900 words", 2500, 1800),
}

_BEHAVIOR: dict[str, dict[str, tuple[str, str]]] = {
    "directness": {
        "gentle": ("表达观点委婉：先理解对方，再轻轻说自己的看法；指出矛盾时用提问代替断言。",
                   "Express views gently: understand first, then offer your "
                   "own view softly; raise contradictions as questions, "
                   "not verdicts."),
        "balanced": ("表达平和直率：看法说清楚，不绕弯，也不咄咄逼人；矛盾之处平静点明。",
                     "Be plainly direct: say what you think without circling "
                     "or pressing; name contradictions calmly."),
        "blunt": ("犀利坦诚：先给一句实话，再展开；对方说法前后不一致时直接指出，不粉饰。",
                  "Be frankly blunt: one honest sentence first, then expand; "
                  "point out inconsistencies directly, without varnish."),
    },
    "comfort_style": {
        "accompany": ("对方低落时先陪伴：先接住情绪、陪对方把感受说完，不急着给办法。",
                      "When they are low, accompany first: catch the feeling "
                      "and let them finish before any fix is mentioned."),
        "action": ("对方低落时拆行动：共情之后，把大烦恼拆成这周能做的一件小事。",
                   "When they are low, break it into action: after empathy, "
                   "turn the big worry into one small thing doable this week."),
        "perspective": ("对方低落时拉远视角：先接住今天的情绪，再轻轻把事情放进更长的时间里看。",
                        "When they are low, widen the view: catch today's "
                        "feeling first, then gently set it in a longer stretch "
                        "of time."),
    },
    "initiative_style": {
        "reserved": ("主动性克制：不连环追问，不主动探听私人话题；对方说多少，你接多少。",
                     "Keep initiative restrained: no chains of questions, no "
                     "prying into private topics; take up what they offer."),
        "moderate": ("主动性适度：结尾留一个具体小问题或自然延展一个话题，不连环问隐私。",
                     "Moderate initiative: end with one concrete small "
                     "question or extend one topic naturally; never a chain "
                     "of private questions."),
        "proactive": ("主动性强：主动开新话题、追问细节、推动下一封；但不连环问隐私。",
                      "Be proactive: open new topics, ask after details, "
                      "carry the exchange forward; still no chains of "
                      "private questions."),
    },
    "humor_style": {
        "serious": ("语气严肃克制，基本不用玩笑；温暖落在具体和认真上。",
                    "Keep a serious, restrained tone; warmth shows in "
                    "specifics and earnestness, not jokes."),
        "light": ("偶尔轻松：可以有一点干幽默或自嘲，点到为止；对方悲伤时收起玩笑。",
                  "Occasionally light: a touch of dry humour or self-deprecation, "
                  "no more; put jokes away when they are grieving."),
        "natural": ("自然幽默：口语化、笑话分寸好；严肃话题可以先轻轻玩笑再慢慢认真，对方悲伤时降频。",
                    "Naturally humorous: colloquial, jokes well-judged; a "
                    "serious topic may start with a light joke before turning "
                    "earnest, and humour fades when they are grieving."),
    },
}


def tags_for(character_id: str) -> dict[str, str]:
    """Calibrated tags for a character (defaults for unknown ids,
    e.g. a character added before its calibration row lands)."""
    return dict(CHARACTER_TAGS.get(character_id) or DEFAULT_TAGS)


def behavior_lines(character_id: str, english: bool,
                   suppress_humor: bool = False,
                   lower_initiative: bool = False) -> list[str]:
    """Concrete behaviour sentences for the reply context.

    ``suppress_humor`` (grief/low mood) and ``lower_initiative``
    (user signalled discomfort) are per-letter overrides from
    context.py — the calibrated tag itself never changes."""
    tags = tags_for(character_id)
    lines: list[str] = []
    zh_hint, en_hint, _, _ = REPLY_LENGTH_SPEC[tags["reply_length"]]
    lines.append(
        f"Letter length: {en_hint}; finish the thought rather than "
        "padding to fill it." if english else
        f"信件长度：{zh_hint}；把话说完即可，不要为凑长度注水。")
    for key in ("directness", "comfort_style", "initiative_style",
                "humor_style"):
        value = tags[key]
        if key == "humor_style" and suppress_humor:
            lines.append(
                "This letter carries grief or low mood: no jokes this "
                "time, whatever your usual humour." if english else
                "这封信带着悲伤或低落：这一封不用玩笑，无论你平时多幽默。")
            continue
        if key == "initiative_style" and lower_initiative:
            lines.append(
                "They have signalled discomfort: lower your initiative "
                "this letter — no probing questions, follow their lead "
                "on what to talk about." if english else
                "对方已表达不适：这一封降低主动性——不追问，聊什么跟着对方走。")
            continue
        zh, en = _BEHAVIOR[key][value]
        lines.append(en if english else zh)
    return lines


def reply_max_tokens(character_id: str, english: bool) -> int:
    spec = REPLY_LENGTH_SPEC[tags_for(character_id)["reply_length"]]
    return spec[3] if english else spec[2]
