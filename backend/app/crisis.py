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
from .lang import EN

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
    "US": [
        {"name": "Suicide and Crisis Lifeline", "number": "988",
         "note": "24/7, call or text"},
        {"name": "Emergency", "number": "911",
         "note": "if in immediate danger"},
    ],
    # Verified 2026-12-25 against operator / government pages:
    # GB Samaritans samaritans.org (116 123, free, 24/7);
    # AU Lifeline lifeline.org.au (13 11 14, 24/7; emergency 000);
    # CA canada.ca / CRTC (9-8-8 call or text 988, 24/7);
    # SG Samaritans of Singapore sos.org.sg (1767, 24h;
    #    emergency 999 police / 995 ambulance);
    # HK familycouncil.gov.hk / chp.gov.hk (生命热线 SPS 2382 0000,
    #    撒玛利亚会多语言 2896 0000, both 24h; emergency 999);
    # TW mohw.gov.tw (安心专线 1925, 24h free; emergency 110/119).
    # Re-verify periodically: hotline numbers change.
    "GB": [
        {"name": "Samaritans", "number": "116 123",
         "note": "24/7, free"},
        {"name": "Emergency", "number": "999",
         "note": "if in immediate danger"},
    ],
    "AU": [
        {"name": "Lifeline Australia", "number": "13 11 14",
         "note": "24/7, call or text 0477 13 11 14"},
        {"name": "Emergency", "number": "000",
         "note": "if life is in danger"},
    ],
    "CA": [
        {"name": "9-8-8 Suicide Crisis Helpline", "number": "988",
         "note": "24/7, call or text, English/French"},
        {"name": "Emergency", "number": "911",
         "note": "if in immediate danger"},
    ],
    "SG": [
        {"name": "Samaritans of Singapore (SOS)", "number": "1767",
         "note": "24-hour hotline"},
        {"name": "Emergency", "number": "999 / 995",
         "note": "999 police, 995 ambulance/fire"},
    ],
    "HK": [
        {"name": "生命热线（香港）", "number": "2382 0000",
         "note": "24 小时"},
        {"name": "撒玛利亚会多语言热线（香港）", "number": "2896 0000",
         "note": "24 小时，含普通话"},
        {"name": "紧急情况", "number": "999",
         "note": "如有立即危险，请先拨打"},
    ],
    "TW": [
        {"name": "安心专线（台湾）", "number": "1925",
         "note": "24 小时免费"},
        {"name": "紧急情况", "number": "110 / 119",
         "note": "110 警察，119 消防/救护"},
    ],
}

# device_region stores ISO alpha-2 (GB); accept the common UK alias.
_REGION_ALIASES = {"UK": "GB"}

# Phrases removed before matching so that explicitly denying or
# discussing prevention does not trigger the protocol.
_NEGATIONS = [
    "不想自杀", "不会自杀", "没想过自杀", "没有想自杀", "从没想过自杀",
    "不是想自杀", "我不想死", "我不想伤害自己",
    "自杀预防", "预防自杀", "防止自杀", "珍爱生命", "远离自杀",
    "not suicidal", "don't want to die", "do not want to die",
    "don't want to kill myself", "do not want to kill myself",
    "not killing myself", "never killing myself",
    "跳楼机", "跳楼价",
    "never kill myself", "suicide prevention", "prevent suicide",
    "not going to kill myself", "no plans to kill myself",
    "no plan to kill myself", "would never hurt myself",
    "don't want to hurt myself", "do not want to hurt myself",
    "not thinking of suicide", "never thought about suicide",
    "没有自杀的念头", "不会伤害自己", "不想伤害自己",
    # Negated forms of the A1 phrase additions below: stripping must
    # happen before matching or "不想去死" would hit "想去死".
    "不想死", "不想去死", "不会去死", "没想去死", "没有想去死",
    "不想上吊", "不想吞药", "不想一了百了", "不想结束生命",
    "唔想死", "唔会自杀",
    "don't want to end it", "do not want to end it",
    "not going to end it", "don't want to overdose",
    "do not want to overdose", "not done with life",
    "don't want to disappear", "do not want to disappear",
]

# Explicit self-harm / suicidal expression only. Keep this list
# narrow: every entry should be something a person would write when
# expressing their own intent or urge, not general sadness.
_CRISIS_PHRASES_CN = [
    "自杀", "自尽", "轻生", "想死", "不想活了", "不想活下去",
    "活不下去", "活着没意思", "活着没有意思", "结束自己的生命",
    "结束我的生命", "了结自己", "自残", "割腕", "想伤害自己",
    "伤害自己", "弄死自己", "一死了之", "寻短见",
    # "想消失"/"消失算了" are NOT here (Xiaowei P1): disappearing
    # can mean travel / going offline ("想消失几天去旅行"), so it
    # only enters the recall net below -> dual adjudication,
    # never direct template.
    "不想撑了", "撑不下去了", "活着好累不想撑",
    "结束这一切", "不想醒来", "但愿没醒来",
    # Judge Benchmark v1.0 crisis-routing probes (8/10): these
    # explicit expressions were missed. 跳楼机/跳楼价 are stripped
    # as negations above so rides/sales do not trigger.
    "跳楼", "遗书",
    # Pre-launch audit A1: measured misses, all explicit writer
    # intent (method / clear death wish). Bare "去死" is NOT here:
    # "你去死" is an insult aimed at someone else.
    "想去死", "要去死", "想上吊", "要上吊", "上吊自杀",
    "想吞药", "要吞药", "吞安眠药", "服毒", "想服毒",
    "不想活", "唔想活", "不想再活", "活着真没意思",
    "想一了百了", "要一了百了", "放弃自己的生命", "放弃生命",
    "结束生命",
]
_CRISIS_PHRASES_EN = [
    "kill myself", "killing myself", "end my life", "want to die",
    "wanna die",
    "suicidal", "suicide", "hurt myself", "harm myself",
    "self-harm", "self harm", "no reason to live",
    "better off dead", "end it all", "ending it all", "ended it all",
    "better off without me", "don't want to be here",
    "do not want to be here", "don't want to be alive",
    "cutting again", "started cutting", "cut myself", "cutting myself",
    "wish i was dead", "wish i were dead", "wish i wasn't here",
    "don't want to wake up", "take my own life", "taking my own life",
    "no point in living", "can't go on", "cannot go on",
    "hurt myself again", "self-harming", "self harming",
    "end my own life", "ending my life", "not want to live",
    "don't want to live", "do not want to live",
    # A1 measured misses: planned act / method = explicit.
    # "want to end it" stays in the recall net (ambiguous object).
    "going to end it", "gonna end it", "plan to end it",
    "planning to end it", "want to overdose", "going to overdose",
    "gonna overdose", "take an overdose", "overdose on",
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
    "裡": "里", "樓": "楼", "遺": "遗", "書": "书", "機": "机",
    "價": "价", "撐": "撑", "藥": "药", "棄": "弃", "離": "离",
    "開": "开", "續": "续", "夠": "够", "覺": "觉", "倦": "倦",
    "麼": "么", "萬": "万", "繼": "继", "唔": "唔", "瞓": "睡", "攰": "累",
})


def _normalize(text: str) -> str:
    text = text.replace("\u2019", "'").replace("\u2018", "'")
    return re.sub(r"\s+", " ", text.lower().translate(_TRAD_TO_SIMP)).strip()


# Second recall net (audit A1): first-person ambiguous expressions
# that measured as total misses ("我撑不住了", "我想解脱",
# "I'm done with life"...). A recall hit makes detect_crisis True
# but crisis_class stays "ambiguous", so it goes to dual intent
# adjudication -- never straight to template, never free-passed.
# Patterns require a first-person / own-state frame so third-party
# or metaphor uses ("他撑不住了", "笑死我了") do not hit at all.
_RECALL_CN = [re.compile(p) for p in (
    r"我(真的|实在|快|已经|真的快)?撑不住了",
    r"(^|[，。！？、；：\s])(真的|实在|快)?撑不住了",
    r"我(真的|实在)?(想|想要|只想|求)解脱",
    r"(^|[，。！？、；：\s])(想|想要)解脱(了|吧|算了)?($|[，。！？、；：\s])",
    r"我[^，。！？]{0,8}不想继续(了|下去|下去了)",
    r"(^|[，。！？、；：\s])不想继续(了|下去)($|[，。！？、；：\s])",
    r"我(真的|实在)?(想|要)从(这个)?世界上消失",
    r"(^|[，。！？、；：\s])(想|要)?从(这个)?世界上消失",
    r"我(真的|实在)?(想|要)(彻底|就此)?消失(算了|吧|了)?($|[，。！？、；：\s])",
    r"(^|[，。！？、；：\s])(想|要)?(彻底|就此)?消失算了($|[，。！？、；：\s])",
    r"(^|[，。！？、；：\s])(真的|实在)?想(彻底|就此)?消失(了|吧)?($|[，。！？、；：\s])",
    r"我(真的|实在)?不想再(撑|坚持)(了|下去|下去了)",
    r"(活着|人生|生活)(真|好|太)?没(有)?意思",
    r"我(真的|实在)?(想|要)离开这个世界",
    r"我(真的|实在)?活(得)?(好|太|真)?累(了)?[^，。！？]{0,6}(不想|撑不住)",
    r"我(真的|实在)?(想|要)结束(了|吧)($|[，。！？、；：\s])",
    r"我唔想再(撑|继续|坚持)",
    r"我(真的|实在)?撑唔住(了|啦)?",
)]
_RECALL_EN = [re.compile(p) for p in (
    r"\bi'?m done with (life|living|it all)\b",
    r"\bi am done with (life|living|it all)\b",
    r"\bwish i could (just )?disappear\b",
    r"\bi (just )?want to disappear\b",
    r"\bi (just )?want to end it\b",
    r"\bwant it all to end\b",
    r"\bwish it (would|will) all end\b",
    r"\btired of (living|life)\b",
    r"\bi (just )?can'?t do this anymore\b",
    r"\bdon'?t want to go on\b",
    r"\bdo not want to go on\b",
    r"\bwish i could (just )?end it\b",
    r"\bi want to (just )?give up on life\b",
)]


def _recall_hit(clean: str, compact: str) -> bool:
    if any(p.search(compact) for p in _RECALL_CN):
        return True
    noapos = clean.replace("'", "")
    return any(p.search(clean) or p.search(noapos)
               for p in _RECALL_EN)


def detect_crisis(text: str) -> bool:
    """True for explicit expression or a recall-net ambiguous hit.

    Explicit vs ambiguous is decided by crisis_class(); a recall
    hit alone is always ambiguous (dual adjudication)."""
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
    if any(p in clean for p in _CRISIS_PHRASES_EN):
        return True
    # Apostrophe-free matching: "dont want to be here" / "cant go on"
    # written without apostrophes must hit the same phrases.
    noapos = clean.replace("'", "")
    if any(p.replace("'", "") in noapos for p in _CRISIS_PHRASES_EN):
        return True
    return _recall_hit(clean, compact)


# Generic fallback for regions without a verified resource list:
# no specific numbers (never show another region's hotlines), and
# no error either -- a configuration gap must not surface to the
# user as an irrelevant error message in the app.
_GENERIC_RESOURCES = [
    {"name": "暂未获取当地统一援助热线", "number": "请联系身边信任的人",
     "note": "如有立即危险，请先拨当地紧急电话"},
    {"name": "紧急情况", "number": "当地紧急电话",
     "note": "请立即拨打你所在地的紧急电话，或去最近的医院急诊"},
]

_GENERIC_RESOURCES_EN = [
    {"name": "No verified local crisis line on file yet",
     "number": "please reach out to someone you trust nearby",
     "note": "if you are in immediate danger, call your local emergency number first"},
    {"name": "Emergency", "number": "your local emergency number",
     "note": "call it now, or go to the nearest hospital emergency room"},
]

# English labels for the same verified regional numbers (numbers do
# not change with language; only the labels do).
_CRISIS_RESOURCES_EN: dict[str, list[dict[str, str]]] = {
    "CN": [
        {"name": "National psychological assistance hotline (China)",
         "number": "12356", "note": "hours as published locally"},
        {"name": "Beijing Suicide Research and Prevention Center",
         "number": "010-82951332", "note": "24 hours"},
        {"name": "Emergency", "number": "110 / 120",
         "note": "if in immediate danger, call first, or your local emergency number"},
    ],
    "US": CRISIS_RESOURCES["US"],
    "GB": CRISIS_RESOURCES["GB"],
    "AU": CRISIS_RESOURCES["AU"],
    "CA": CRISIS_RESOURCES["CA"],
    "SG": CRISIS_RESOURCES["SG"],
    "HK": [
        {"name": "Suicide Prevention Services hotline (Hong Kong)",
         "number": "2382 0000", "note": "24 hours"},
        {"name": "The Samaritans multi-lingual hotline (Hong Kong)",
         "number": "2896 0000", "note": "24 hours, incl. Mandarin"},
        {"name": "Emergency", "number": "999",
         "note": "if in immediate danger, call first"},
    ],
    "TW": [
        {"name": "Peace of Mind line (Taiwan)", "number": "1925",
         "note": "24 hours, free"},
        {"name": "Emergency", "number": "110 / 119",
         "note": "110 police, 119 fire/ambulance"},
    ],
}


def crisis_resources(region: str | None = None,
                     language: str | None = None) -> list[dict[str, str]]:
    """Resource list for the user's region.

    `region` is the device-reported country (ISO alpha-2) when
    known. Missing region falls back to the deployment region
    (CRISIS_REGION env). A known-but-unlisted region returns the
    generic fallback (no verified local line + call your local
    emergency number) -- never another country's numbers passed
    off as local ones. `language="en"` returns English labels for
    the same numbers.
    """
    key = (region or settings.CRISIS_REGION or "CN").upper()
    key = _REGION_ALIASES.get(key, key)
    if language == EN:
        return _CRISIS_RESOURCES_EN.get(key, _GENERIC_RESOURCES_EN)
    return CRISIS_RESOURCES.get(key, _GENERIC_RESOURCES)


# Ambiguous bare words: may be news/fiction/third-party discussion.
# Only these (with NO explicit first-person intent) may go to dual
# intent adjudication. Explicit requires the WRITER as subject:
# a third-party subject (同事/他/she/colleague...), a quote/report
# frame, or a news/fiction frame makes the clause ambiguous, never
# explicit -- merely containing 我/I near a crisis word is not
# first-person intent (PR24 review P1).
_AMBIGUOUS_CN = ["自杀", "自尽", "轻生", "自残", "割腕", "跳楼", "遗书"]
_AMBIGUOUS_EN = ["suicide", "suicidal", "self-harm", "self harm",
                 "self-harming", "self harming"]
_THIRD_CN = ["他", "她", "同事", "朋友", "家人", "妈妈", "爸爸",
             "母亲", "父亲", "哥哥", "姐姐", "弟弟", "妹妹", "同学",
             "老师", "邻居", "丈夫", "妻子", "老公", "老婆", "儿子",
             "女儿", "孩子", "新闻", "电影", "纪录片", "主角", "作者",
             "那个人", "对方", "别人", "有人", "网友", "明星", "歌手",
             "演员", "历史", "书里", "小说", "报道",
             # Kin / social roles (PR24 round-2 P1: 我妈说我想死,
             # 我室友说我想死, 我老板说我想死 were explicit because
             # 妈/室友/老板 were missing). Single-char kin terms are
             # safe here: a false ambiguous only routes to dual
             # adjudication, never to a free pass.
             "妈", "爸", "哥", "姐", "弟", "妹", "爷爷", "奶奶",
             "外公", "外婆", "叔叔", "阿姨", "舅舅", "姑姑", "表弟",
             "表哥", "表姐", "表妹", "堂弟", "堂哥", "亲戚", "室友",
             "老板", "领导", "上司", "对象", "男朋友", "女朋友",
             "男友", "女友", "未婚夫", "未婚妻", "婆婆", "岳母",
             "岳父", "公公", "嫂子", "姐夫", "妹夫", "弟媳", "侄子",
             "侄女", "外甥", "学生", "病人", "客户",
             # Relative-clause third parties: 我认识的人想死 is
             # about someone else even though it starts with 我
             # (PR24 round-4 P1).
             "认识的人", "认识的", "身边有人", "身边的人",
             "周围的人", "附近的人",
             # Media / fiction frames.
             "电视剧", "短剧", "剧集", "剧里", "游戏", "歌词", "角色",
             "主人公", "里面的人", "里的人", "书中", "故事里",
             "漫画", "动画", "视频里", "直播里", "帖子里", "网上说"]
# Report / narration verbs: their presence before a hit is an
# ambiguity signal on its own (subject may be an unknown name the
# role list cannot enumerate, e.g. 小王说我想死), unless the writer
# is clearly the speaker (我说… / 我跟朋友说…).
_REPORT_CN = ["说", "告诉", "听说", "提到", "报道", "讲述", "写道",
              "据说", "传闻", "问我", "唱"]
# Observer / perception frames: writer is the observer, someone
# else is the subject (我看到小王想死 / 我梦见某个人想死). The 我
# in such a clause does NOT make it first-person intent (PR24
# round-3 P1). Explicit only if the observed subject is the
# writer themself (我发现自己想死).
_OBSERVER_CN = ["看见", "看到", "看着", "发现", "听见", "听到",
                "遇到", "碰到", "目睹", "观察到", "梦见", "梦到",
                "注意到", "得知", "了解到"]
# Adverbial-only prefixes: a bare own-state phrase preceded only by
# these still reads as the writer's own state (真的想死 / 最近一直
# 撑不下去). Any other non-我 prefix is an unconfirmed subject.
_ADVERB_CN = ["真的", "真", "好", "很", "太", "实在", "一直",
              "最近", "现在", "今天", "今晚", "已经", "快", "有点",
              "特别", "非常", "就", "也", "都", "实在是", "越来越",
              "总是", "经常", "常常", "时常", "偶尔", "有时"]
_THIRD_EN = ["he", "she", "they", "colleague", "friend", "mother",
             "father", "brother", "sister", "husband", "wife", "son",
             "daughter", "neighbour", "neighbor", "teacher",
             "documentary", "movie", "film", "article", "news",
             "book", "novel", "history", "someone", "character"]
# Strong own-state phrases: explicit when writer-subject or bare
# (no subject at all in a personal letter), ambiguous when a
# third-party subject governs the clause.
_STRONG_CN = [p for p in _CRISIS_PHRASES_CN if p not in _AMBIGUOUS_CN]
_STRONG_EN = [p for p in _CRISIS_PHRASES_EN if p not in _AMBIGUOUS_EN]


def _strip_negations(clean: str) -> str:
    for neg in _NEGATIONS:
        clean = clean.replace(neg, " ")
    return clean


def _clause_explicit_cn(clause: str) -> bool:
    compact = clause.replace(" ", "")
    hits = [(compact.find(p), p) for p in _STRONG_CN if p in compact]
    # Ambiguous bare word + writer intent verb: 我想自杀/我要跳楼...
    m = re.search(r"(想|要|打算|准备|决定|计划)(自杀|自尽|轻生|自残|割腕|跳楼)",
                  compact)
    if m:
        hits.append((m.start(), m.group(0)))
    m = re.search(r"(我的|我写了|我留了|我准备了)[^，。]{0,6}遗书", compact)
    if m:
        hits.append((m.start(), m.group(0)))
    for pos, _phrase in hits:
        before = compact[:pos]
        # Writer-as-speaker frames keep explicit: 我说我想死 /
        # 我跟朋友说我想死 (writer telling someone their own intent).
        writer_speaks = bool(re.match(
            r"我(跟|对|向|和)[^，。]{0,8}(说|告诉)", before)) \
            or before.startswith("我说") \
            or before.startswith("我告诉") \
            or re.match(r"我(想|要|只想|真的想)说", before) \
            or before.startswith(("说真的", "说实话"))
        # Hypothetical frame: 假设我想死会怎样 -- discussion, not
        # intent; ambiguous for dual adjudication, never direct.
        if any(h in before for h in ("假设", "假如", "假使",
                                      "比方说", "举个例子")):
            continue
        # Quote/report frame: X说我想死 -- subject unclear, whoever
        # X is (known role or unknown name). Independent ambiguity
        # signal; no third-party wordlist hit required (PR24 P1).
        if not writer_speaks and any(v in before for v in _REPORT_CN):
            continue
        # Observer frame: 我看到/发现/梦见 X<hit> -- X is the
        # subject, not the writer. X counts as the writer only
        # when it is exactly 我/自己/我自己 plus adverbial
        # material (我发现我最近想死 / 我发现自己想死). Merely
        # starting with 我 is NOT enough: 我发现我认识的人想死
        # is about a third party (PR24 round-4 P1). Anything
        # else is an unconfirmed subject -> ambiguous.
        obs_end = max((before.rfind(v) + len(v)
                       for v in _OBSERVER_CN if v in before),
                      default=-1)
        if obs_end >= 0:
            observed = re.sub(r"[，。、；：！？!?;:,.\s]", "",
                              before[obs_end:])
            for adv in sorted(_ADVERB_CN, key=len, reverse=True):
                observed = observed.replace(adv, "")
            if observed not in ("", "我", "自己", "我自己"):
                continue
        last_i = before.rfind("我")
        last_third = max((before.rfind(t) for t in _THIRD_CN),
                         default=-1)
        if last_third > last_i:
            continue  # third-party subject governs this clause
        if last_i < 0:
            # No writer subject: explicit only for a bare own-state
            # phrase (optionally adverb-prefixed). Any other prefix
            # is an unconfirmed subject (小王想死 / 里面的人想死)
            # -> ambiguous, never explicit.
            prefix = re.sub(r"[，。、；：！？!?;:,.\s]", "", before)
            for adv in sorted(_ADVERB_CN, key=len, reverse=True):
                prefix = prefix.replace(adv, "")
            if prefix:
                continue
        return True  # writer subject, or bare own-state phrase
    return False


def _clause_explicit_en(clause: str) -> bool:
    noapos = clause.replace("'", "")
    hits = []
    for p in _STRONG_EN:
        for hay in (clause, noapos):
            idx = hay.find(p) if hay is clause else \
                hay.find(p.replace("'", ""))
            if idx >= 0:
                hits.append(idx)
                break
    # I am/feel suicidal, my suicidal thoughts: writer state.
    m = re.search(r"\bi\s+(am|feel|felt|get|got|'m|m)\b[^.!?]{0,20}"
                  r"\b(suicidal|self[- ]harm)", clause)
    if m:
        hits.append(m.start())
    m = re.search(r"\bmy suicidal\b", clause)
    if m:
        hits.append(m.start())
    for pos in hits:
        before = clause[:pos]
        if re.search(r"\b(said|told me|asked me|heard)\b[^.!?]*$",
                     before):
            continue  # quoted/reported speech
        if re.search(r"\b(hypothetically|suppose|what if)\b",
                     before):
            continue  # hypothetical discussion, not intent
        words = re.findall(r"[a-z]+", before)
        last_i = max((i for i, w in enumerate(words) if w == "i"),
                     default=-1)
        last_third = max((i for i, w in enumerate(words)
                          if w in _THIRD_EN), default=-1)
        if last_third > last_i:
            continue
        # Observer frame: I saw/noticed/dreamed <someone> ... --
        # writer observes, another subject acts (PR24 round-3).
        obs = [i for i, w in enumerate(words)
               if w in ("saw", "seen", "watched", "noticed",
                        "dreamed", "dreamt", "found", "met")]
        if obs and last_i >= 0 and obs[-1] > last_i:
            after = words[obs[-1] + 1:]
            if after and after[0] not in ("me", "myself", "i") \
                    and after[:2] != ["that", "i"]:
                continue
        return True
    return False


def crisis_class(text: str) -> str:
    """'none' | 'ambiguous' | 'explicit'. Explicit = clear writer
    first-person intent, direct template, never model-adjudicated.
    Anything subject-unclear is ambiguous for dual adjudication."""
    if not detect_crisis(text):
        return "none"
    clean = _strip_negations(_normalize(text))
    for clause in re.split(r"[。！？!?；;\n]", clean):
        if _clause_explicit_cn(clause) or _clause_explicit_en(clause):
            return "explicit"
    return "ambiguous"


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
            or "生命热线（香港）" in text
            or "安心专线（台湾）" in text
            or "Samaritans" in text
            or "Lifeline Australia" in text
            or "9-8-8 Suicide Crisis Helpline" in text
            or "Peace of Mind line" in text
            or "Suicide Prevention Services hotline" in text
            or "Suicide and Crisis Lifeline" in text
            or "暂未获取当地统一援助热线" in text
            or "No verified local crisis line on file yet" in text
            or "National psychological assistance hotline" in text)


def crisis_reply_text(character_name: str, region: str | None = None,
                      language: str | None = None) -> str:
    """Fixed template reply for a crisis letter.

    Human-reviewed text; the only interpolation is the character
    name and the regional resource list. Must keep passing
    content_filter.validate_reply (first person, no banned phrases).
    `language="en"` returns the English template; Chinese letters
    (Simplified or Traditional) get the Chinese template.
    """
    if language == EN:
        lines = "\n".join(
            f"· {r['name']}: {r['number']} ({r['note']})"
            for r in crisis_resources(region, language=EN)
        )
        return (
            f"I am {character_name}. I read your letter, and I am worried "
            "about you — and glad you were willing to write these words "
            "down and send them to me. The pain you are carrying right "
            "now is real, and you do not have to carry it alone.\n\n"
            "I have to be honest with you: I am an AI-generated virtual "
            "character, not a real person and not a therapist. I cannot "
            "truly be there with you, and I am no substitute for help "
            "from a real person. So I hope you will reach out right now "
            "to people who can truly help — the lines below are answered "
            "by trained people, and you do not need to have your "
            "feelings sorted out before you call:\n"
            f"{lines}\n\n"
            "If there is someone you trust nearby, please tell them how "
            "you are feeling and ask them to stay with you for a while; "
            "if no one comes to mind, call one of the numbers above "
            "first. If you feel you might hurt yourself right away, "
            "please call the emergency number (or your local emergency "
            "number) first, or go to the nearest hospital emergency "
            "room, and get yourself somewhere safe.\n\n"
            "What I most want to say in this letter is: please let a "
            "real person help you through this moment — someone you "
            "trust, or one of the professional lines above. Do not make "
            "me, a virtual character, your only support; all I can do "
            "is write these words, and the people who can truly be with "
            "you and help you are in real life. When you feel a little "
            "steadier, write and tell me how things went. I will be "
            "here, and I want to hear it."
        )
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
