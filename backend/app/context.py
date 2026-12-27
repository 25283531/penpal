"""Per-(user, character) context for reply generation.

Assembles the per-user part of the prompt: how to address the user,
the persona (stage + summary + traits with behavior mapping),
recent-letter excerpts, and memories selected by relevance to the
incoming letter + importance + recency (with exploration slots for
new memories). The fixed character setting, life history and
interaction_personality live ONLY in the system prompt (llm.py) —
they used to be duplicated here, wasting ~30% of input tokens and
diluting the interaction constraint.

Memory selection is hybrid (Batch 4, 定稿 §4): encrypted-vector
semantic similarity when available, keyword overlap (English word
tokens, Chinese character bigrams) always, plus importance /
recency / confidence. No embedding (provider down, user opted
out, sensitive memory) falls back to keyword scoring and never
fails the reply. Building the
context registers nothing: replies.py registers the recall exactly
once after the reply is generated, and only memories the reply
actually cites gain importance (see database.touch_memories and
replies.py), which stops the old saturation where the same top-20
all pinned at 1.0.

Labels follow the incoming letter's language so an English reply is
not steered by a wall of Chinese scaffolding.
"""
import math
import re
from datetime import date

from . import (database, eligibility, embeddings, journal,
               personality, usage_ledger)
from .lang import EN, detect_language

MEMORY_INJECT_LIMIT = 12
MEMORY_EXPLORE_SLOTS = 2

_STOP_EN = {
    "the", "and", "for", "with", "that", "this", "have", "has", "had",
    "you", "your", "yours", "are", "was", "were", "been", "being",
    "will", "would", "can", "could", "should", "about", "from",
    "they", "them", "then", "than", "what", "when", "where", "which",
    "while", "into", "over", "under", "again", "once", "here",
    "there", "all", "any", "but", "not", "too", "very", "just",
    "also", "because", "really", "much", "many", "some", "more",
    "most", "other", "only", "own", "same", "such", "how", "why",
    "who", "whom", "its", "it", "is", "am", "an", "as", "at", "be",
    "by", "do", "go", "if", "in", "me", "my", "of", "on", "or",
    "so", "to", "up", "us", "we", "i",
}


def _tokens(text: str) -> set[str]:
    """Keyword tokens: English words (len>=3, no stopwords) and
    Chinese character bigrams (single chars are too noisy)."""
    text = (text or "").lower()
    tokens = {w for w in re.findall(r"[a-z][a-z']+", text)
              if len(w) >= 3 and w not in _STOP_EN}
    cjk = re.findall(r"[\u4e00-\u9fff]", text)
    tokens.update(a + b for a, b in zip(cjk, cjk[1:]))
    return tokens


def relevance(memory_text: str, query_text: str) -> float:
    """Keyword-overlap relevance in [0, 1]."""
    q = _tokens(query_text)
    m = _tokens(memory_text)
    if not q or not m:
        return 0.0
    overlap = len(q & m)
    if not overlap:
        return 0.0
    return min(1.0, overlap / math.sqrt(len(m)))


# Hybrid weights (定稿 §4 initial experiment values, config
# constants to tune after Batch 4 probes): semantic + keyword +
# importance + recency + confidence, each normalised to [0, 1].
W_SEMANTIC = 0.35
W_KEYWORD = 0.20
W_IMPORTANCE = 0.15
W_RECENCY = 0.15
W_CONFIDENCE = 0.15
CONFIDENCE_SCORE = {"high": 1.0, "medium": 0.6, "low": 0.3}
ANCHOR_TOKEN_BUDGET = 800
INSIGHT_LIMIT = 1


def _recency_factor(memory: dict, today: date | None = None) -> float:
    """Recency by kind (定稿 §4): profile/milestone facts do not
    decay with age; plans and progress are time-sensitive; the
    rest decay to ~0.3 at 180 days."""
    kind = memory.get("kind")
    if kind in ("profile", "milestone"):
        return 1.0
    raw = str(memory.get("created_at") or "")[:10]
    try:
        created = date.fromisoformat(raw)
    except ValueError:
        return 0.5
    age = max(0, ((today or date.today()) - created).days)
    if kind in ("progress", "note"):
        return max(0.1, 1.0 / (1.0 + age / 30.0))
    return max(0.3, 1.0 / (1.0 + age / 60.0))


def memory_score(memory: dict, query_text: str,
                 semantic: float | None = None) -> float:
    """Hybrid score in [0, 1]. ``semantic=None`` (no vector for
    this memory or no query vector) redistributes the semantic
    weight onto keyword overlap, so keyword-only memories are
    scored on the same scale instead of being systematically
    demoted below every vectorised one."""
    keyword = relevance(memory.get("text") or "", query_text)
    if semantic is None:
        semantic_part = (W_SEMANTIC + W_KEYWORD) * keyword
    else:
        semantic_part = W_SEMANTIC * semantic + W_KEYWORD * keyword
    score = (semantic_part
             + W_IMPORTANCE * float(memory.get("importance") or 0.5)
             + W_RECENCY * _recency_factor(memory)
             + W_CONFIDENCE * CONFIDENCE_SCORE.get(
                 memory.get("confidence") or "medium", 0.6))
    # Qualification penalties (定稿 §4): a disputed fact is conflict
    # background, never a settled fact; an expired plan is past.
    # Neither may win current-fact rank on similarity alone.
    if memory.get("status") == "disputed":
        score *= 0.5
    valid_until = memory.get("valid_until")
    if valid_until and str(valid_until)[:10] < date.today().isoformat():
        score *= 0.5
    return score


def _anchor_tokens(memory: dict) -> int:
    # Rough token estimate: CJK ~1 token/char, Latin ~1/4.
    text = memory.get("text") or ""
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    return cjk + (len(text) - cjk) // 4 + 4


def select_memories(memories: list[dict], query_text: str,
                    limit: int = MEMORY_INJECT_LIMIT,
                    query_vector: list[float] | None = None,
                    vectors: dict[int, list[float]] | None = None,
                    explore: bool = True,
                    ) -> list[dict]:
    """Pick the memories to inject (定稿 §4 quotas): anchor
    residence first (lifecycle-valid, hard cap 5, token budget),
    then hybrid-ranked recall to ``limit`` including 2 exploration
    slots for the newest never-recalled memories, insight at most
    1. Disabled / inactive-status memories never inject, whatever
    the caller passed in."""
    pool = [m for m in memories
            if not m.get("disabled")
            and (m.get("status") or "active") not in (
                "superseded", "historical", "resolved")]
    vectors = vectors or {}

    def score(m: dict) -> float:
        semantic = None
        if query_vector is not None:
            vector = vectors.get(m.get("current_revision_id"))
            if vector is not None:
                semantic = embeddings.cosine(query_vector, vector)
        return memory_score(m, query_text, semantic)

    ranked = sorted(pool, key=lambda m: -score(m))
    selected: list[dict] = []
    seen: set[int] = set()
    insights = 0

    def take(m: dict) -> bool:
        nonlocal insights
        if m["id"] in seen or len(selected) >= limit:
            return False
        if m.get("kind") == "insight" and insights >= INSIGHT_LIMIT:
            return False
        selected.append(m)
        seen.add(m["id"])
        if m.get("kind") == "insight":
            insights += 1
        return True

    # Anchor residence: persisted flag AND lifecycle-valid now
    # (a fact superseded/disputed/expired since the last refresh
    # must not ride its stale flag into context).
    anchors = [m for m in ranked
               if m.get("anchor") and database.anchor_eligible(m)]
    anchors.sort(key=lambda m: (
        -float(m.get("importance") or 0),
        ))
    budget = ANCHOR_TOKEN_BUDGET
    for m in anchors[:database.ANCHOR_MAX]:
        cost = _anchor_tokens(m)
        # Hard budget: even a single over-budget anchor is not
        # resident (it can still enter via ranked recall).
        if cost > budget:
            continue
        budget -= cost
        take(m)
    # Exploration slots: newest never-recalled, so fresh memories
    # can enter instead of the oldest top set occupying it forever.
    # Wallet Batch 2: exploration slots are optional injection;
    # past the 50k letter tier / daily line (or counting
    # failure) they are skipped, ranked recall is unaffected.
    explore_pool = [m for m in pool
                    if explore and not m.get("recall_count")
                    and m["id"] not in seen]
    explore_pool.sort(key=lambda m: str(m.get("created_at") or ""),
                      reverse=True)
    for m in explore_pool[:MEMORY_EXPLORE_SLOTS]:
        take(m)
    for m in ranked:
        if len(selected) >= limit:
            break
        take(m)
    selected.sort(key=lambda m: -score(m))
    return selected


def _hybrid_inputs(device_id: str, character_id: str,
                   query_text: str):
    """(query_vector, vectors) for recall, or (None, {}) for pure
    keyword. Honours the per-user cloud-embedding switch; any
    provider failure degrades to keyword and is counted, never
    raised into reply generation."""
    try:
        if not database.memory_embedding_enabled(
                device_id, character_id):
            return None, {}
        if embeddings.text_is_sensitive(query_text):
            # Sensitive incoming letter never leaves for a query
            # vector (embed_query re-checks as defence in depth).
            embeddings._count(embeddings.COUNT_SKIPPED_SENSITIVE)
            embeddings._count(embeddings.COUNT_FALLBACK)
            return None, {}
        target = embeddings.resolve_embedding_target()
        vectors = embeddings.load_vectors(
            device_id, character_id, target)
        if not vectors:
            # Nothing vectorised yet: do not spend a query call.
            embeddings._count(embeddings.COUNT_FALLBACK)
            return None, {}
        query_vector, _ = embeddings.embed_query(query_text, target)
        if query_vector is None:
            embeddings._count(embeddings.COUNT_FALLBACK)
            return None, {}
        return query_vector, vectors
    except Exception:
        embeddings._count(embeddings.COUNT_FALLBACK)
        return None, {}


def cited_memory_ids(memories: list[dict], reply_text: str) -> list[int]:
    """Memories the generated reply actually drew on (keyword overlap
    above a small threshold). Only these gain importance."""
    return [m["id"] for m in memories
            if relevance(m.get("text") or "", reply_text) >= 0.25]


def _eligible_summary(device_id: str, character_id: str,
                      summary: str) -> str:
    """Persona summary through the unified eligibility gate (§1.1).

    A summary distilled from crisis content by an older version, or
    whose lineage sources have since been invalidated, must not
    re-enter LLM context via the historical-summary path. Fail
    closed: any判定 failure blanks the summary (the caller falls
    back to the generic introduction)."""
    if not summary:
        return ""
    summary_id = eligibility.persona_summary_id(device_id, character_id)
    try:
        eligibility.evaluate_text(
            summary_id, eligibility.TYPE_PERSONA_SUMMARY, summary)
    except Exception:
        return ""
    if not eligibility.is_eligible(
            summary_id, eligibility.TYPE_PERSONA_SUMMARY):
        return ""
    return summary


_STAGE_BEHAVIOR = {
    "初识": ("刚认识：多倾听、多问具体小问题，不假装已经很熟，不急着给结论。",
             "Just met: listen more, ask concrete small questions, do not "
             "pretend to be close already, do not rush to conclusions."),
    "熟悉": ("已经熟悉：可以自然回扣之前聊过的事，语气放松一些。",
             "Familiar now: naturally refer back to earlier letters, a "
             "more relaxed tone."),
    "默契": ("已有默契：可以更坦诚地指出对方说法里的矛盾，也分享自己的感受。",
             "Real rapport: you may gently point out contradictions in "
             "what they say and share your own feelings more openly."),
    "知己": ("知己：深度信任，可以聊更私人的话题，但依然不越界、不迎合。",
             "Confidants: deep trust, more personal topics are fine, "
             "still never crossing boundaries or flattering."),
}


def _familiarity_behavior(familiarity: float, english: bool) -> str:
    """Recent-familiarity tone (定稿 §6): after a long silence the
    stage is unchanged but closeness is re-warmed gradually."""
    if familiarity < 0.4:
        return ("Recent familiarity is still low: keep a measured "
                "closeness, care shows in specifics, do not presume "
                "intimacy." if english else
                "近期熟悉度还不高：亲疏有分寸，关心落在具体细节上，不假装已经很亲近。")
    if familiarity > 0.7:
        return ("You know them well lately: proactively ask after "
                "details they mentioned before." if english else
                "近来已经很了解对方：主动关心对方提过的细节。")
    return ("Warm but measured; follow their lead on closeness."
            if english else "温暖有分寸，亲疏跟着对方的节奏走。")


# Batch 5 (定稿 §6/§7): emotion tags drive this letter's tone
# directly (no more warmth +0.05 bookkeeping). Coarse bilingual
# markers on the incoming letter only; crisis content never
# reaches this context (eligibility gate above).
_EMOTION_MARKERS = {
    "grief": ("去世", "过世", "葬礼", "丧事", "passed away",
              "funeral", "grieving", "grief"),
    "low": ("低落", "难过", "想哭", "哭了", "沮丧", "没劲",
            "feeling low", "so sad", "depressed", "crying",
            "feel down"),
    "anxious": ("焦虑", "担心", "睡不着", "紧张不安", "anxious",
                "worried", "can't sleep", "cannot sleep"),
    "happy": ("开心", "高兴", "好消息", "成功了", "自豪",
              "so happy", "great news", "excited", "proud of"),
}
_EMOTION_BEHAVIOR = {
    "grief": ("他们在经历丧失：先陪伴、承认这份失去，不急着安慰出结论，不用玩笑，不讲大道理。",
              "They are grieving: accompany first, acknowledge the loss, "
              "do not rush to a comforting conclusion, no jokes, no lectures."),
    "low": ("他们情绪低落：语气放慢放轻，先接住感受；建议只给最小的一步，或者先不给。",
            "They are low: slow down, soften, catch the feeling first; "
            "any suggestion is the smallest step, or none yet."),
    "anxious": ("他们焦虑：帮对方把担心说具体、分清能控制与不能控制的，不打包票说没事。",
                "They are anxious: help name the worry concretely and "
                "separate what they can control from what they cannot; "
                "never promise it will be fine."),
    "happy": ("他们开心：真心替对方高兴，追问细节、一起庆祝，不泼冷水也不抢话头。",
              "They are happy: be glad with them, ask for details, "
              "celebrate together; no cold water, no stealing the moment."),
}
_DISCOMFORT_MARKERS = ("别问了", "不想聊这个", "太私人", "别追问",
                       "让我不舒服", "stop asking", "too personal",
                       "don't want to talk about",
                       "do not want to talk about")
_CONFLICT_MARKERS = ("你根本不懂", "别敷衍", "你不在乎", "你不理解我",
                     "you don't understand", "you do not understand",
                     "you don't care", "stop patronizing")


def _detect_emotion(text: str) -> str | None:
    lowered = (text or "").lower()
    for emotion, markers in _EMOTION_MARKERS.items():
        if any(m in lowered for m in markers):
            return emotion
    return None


_CADENCE_BEHAVIOR = {
    "quiet": ("隔了一段时间没写信：自然带一句久别重逢的温和寒暄，不指责、不催促、不假设对方这段时间的近况。",
              "Some time has passed since the last letter: one warm "
              "long-time-no-see greeting, no blame, no urging, and do "
              "not assume anything about their recent life."),
    "dormant": ("很久没写信了：先暖场、问问近况，再慢慢续上深聊；不指责、不催促、不假设对方这段时间发生了什么，关系阶段没有退步。",
                "It has been a long silence: warm up first, ask how "
                "they have been, then ease back into depth; no blame, "
                "no urging, no assumptions about the gap — the "
                "relationship itself has not gone backwards."),
}


def build_reply_context(device_id: str, character_id: str,
                        query_text: str | None = None,
                        language: str | None = None) -> str:
    text, _memories = build_reply_context_with_memories(
        device_id, character_id, query_text=query_text, language=language)
    return text


def build_reply_context_full(device_id: str, character_id: str,
                             query_text: str | None = None,
                             language: str | None = None,
                             cadence_state: str | None = None) -> dict:
    """Context text + injected memories + journal selection.

    The journal selection (Batch 6, 定稿 §8) is what replies.py
    needs after generation to record public-event usage/disclosure
    for this user. Assembly reads only the public journal objects
    via app/journal.py — it has no Private Vault access."""
    return _build_reply_context_impl(
        device_id, character_id, query_text=query_text,
        language=language, cadence_state=cadence_state)


def build_reply_context_with_memories(
        device_id: str, character_id: str,
        query_text: str | None = None,
        language: str | None = None,
        cadence_state: str | None = None) -> tuple[str, list[dict]]:
    """Context text + the memories injected into it (for citation
    registration after the reply is generated)."""
    full = _build_reply_context_impl(
        device_id, character_id, query_text=query_text,
        language=language, cadence_state=cadence_state)
    return full["text"], full["memories"]


def _build_reply_context_impl(device_id: str, character_id: str,
                              query_text: str | None = None,
                              language: str | None = None,
                              cadence_state: str | None = None) -> dict:
    char = database.get_character(character_id)
    if not char:
        return {"text": "", "memories": [], "journal": None}
    thread_all = database.list_thread(device_id, character_id)
    # Unified eligibility gate (§1.1): crisis letters, crisis
    # template replies and anything pending/invalidated never enter
    # ordinary context — excerpts, memory scoring query, or summary.
    # Delivered exchange only: in-transit user letters (reply not
    # yet delivered) never enter reply context. The letter being
    # answered arrives separately as query_text at its due moment.
    eligible_thread = [
        lt for lt in eligibility.filter_eligible_letters(thread_all)
        if not (lt["direction"] == "user"
                and lt.get("status") == "in_transit")]
    if query_text is None:
        user_letters = [lt for lt in eligible_thread
                        if lt["direction"] == "user"]
        query_text = user_letters[-1]["text"] if user_letters else ""
    lang = language or detect_language(query_text)
    english = lang == EN
    parts: list[str] = []

    # How to address the user: registered users chose a virtual-world
    # name — use it naturally, not every sentence. Anonymous users
    # have no name: never invent one.
    user = database.get_user_by_device(device_id)
    display_name = (user or {}).get("display_name") or ""
    if display_name:
        parts.append(
            f"[Their name in this virtual world] They go by "
            f"\"{display_name}\". Use it naturally when writing, not in "
            "every sentence."
            if english else
            f"【对方在这个虚拟世界的名字】对方叫“{display_name}”。"
            "写信时可以自然地用这个名字称呼对方，不用每句都喊，顺其自然就好。")
    else:
        parts.append(
            "[Address] They have not chosen a virtual-world name yet; "
            "address them as \"you\" and do not invent a name."
            if english else
            "【称呼】对方还没有起虚拟世界姓名，写信时用“你”称呼，不要编造名字。")

    persona = database.get_persona(device_id, character_id)
    summary = _eligible_summary(device_id, character_id, persona["summary"])
    if not summary:
        summary = (f"I am {char['name']}. We have only just met, and I am "
                   "slowly getting to know you."
                   if english else
                   f"我是{char['name']}，我们才刚刚认识，我正在慢慢了解你。")
    familiarity = float(persona.get("interaction_familiarity") or 0.2)
    stage = persona["relationship_stage"]
    # Per-letter snapshot wins over current persona state (the
    # reply may be generated days after arrival); legacy letters
    # without a snapshot fall back to persona state.
    cadence = cadence_state or persona.get("cadence_state") or "active"
    emotion = _detect_emotion(query_text)
    lowered_query = (query_text or "").lower()
    discomfort = any(m in lowered_query for m in _DISCOMFORT_MARKERS)
    conflict = any(m in lowered_query for m in _CONFLICT_MARKERS)
    # Per-letter behaviour block (定稿 §6): five calibrated tags as
    # concrete sentences + cadence/emotion overrides for this letter.
    behavior = personality.behavior_lines(
        character_id, english,
        suppress_humor=emotion in ("grief", "low"),
        lower_initiative=discomfort)
    if cadence in _CADENCE_BEHAVIOR:
        behavior.append(_CADENCE_BEHAVIOR[cadence][1 if english else 0])
    if emotion:
        behavior.append(_EMOTION_BEHAVIOR[emotion][1 if english else 0])
    if conflict:
        behavior.append(
            "There is friction between you: repair first — acknowledge "
            "their feeling, own your part plainly, do not argue or "
            "get defensive." if english else
            "你们之间有摩擦：先修复——承认对方的感受、坦白自己的部分，不争辩、不防御。")
    behavior_text = " ".join(behavior)
    stage_note = _STAGE_BEHAVIOR.get(stage, ("", ""))[1 if english else 0]
    # Ari (is_ai_persona) has no human "where I am now" state: label
    # the persona summary with the fixed-identity wording llm.py
    # uses (身份定稿 / fixed identity text) so the context never
    # steers Ari into narrating a human life situation. Human
    # personas keep the original heading.
    is_ai_persona = bool(char.get("is_ai_persona"))
    if english:
        heading = "[Fixed identity]" if is_ai_persona else "[Where I am now]"
        closing = ("Write as this AI digital confidant, with what you "
                   "know of them." if is_ai_persona else
                   "Write as this person, with what you know of them.")
        parts.append(
            f"{heading} {summary}\n"
            f"Our relationship: {stage} ({persona['interaction_count']} "
            f"letters exchanged). {stage_note} "
            f"{_familiarity_behavior(familiarity, True)} "
            f"{behavior_text} "
            f"{closing}")
    else:
        heading = "【身份定稿】" if is_ai_persona else "【我现在的状态】"
        closing = ("请以 AI 数字知己的身份和你对对方的了解写信。"
                   if is_ai_persona else
                   "请以这个身份和你对对方的了解写信。")
        parts.append(
            f"{heading}{summary}\n"
            f"我们现在的关系：{stage}（已经通过"
            f" {persona['interaction_count']} 封信交流）。{stage_note}"
            f"{_familiarity_behavior(familiarity, False)}"
            f"{behavior_text}"
            f"{closing}")

    # Recent letters, excerpts only: the last 6 ELIGIBLE letters
    # (ineligible/pending ones are skipped and older eligible
    # letters backfill). English excerpts are longer: 120 chars of
    # English is barely a greeting.
    recent = eligible_thread[-6:]
    if recent:
        excerpt = 400 if english else 150
        lines = []
        for lt in recent:
            who = ("Them" if lt["direction"] == "user" else "Me") if english \
                else ("对方" if lt["direction"] == "user" else "我")
            lines.append(f"- {who}: {lt['text'][:excerpt]}" if english
                         else f"- {who}：{lt['text'][:excerpt]}")
        parts.append(("Recent letters (excerpts):\n" if english
                      else "最近的信件（节选）：\n") + "\n".join(lines))

    # Memories: user switch off -> inject nothing and say so plainly
    # (Ari's memory-honesty rule depends on this being visible).
    memories: list[dict] = []
    if database.memory_disabled_all(device_id, character_id):
        parts.append(
            "[Memory] The user has turned memory off for this "
            "character. Do not claim to remember anything beyond this "
            "conversation."
            if english else
            "【记忆】用户已停用对这个人物的记忆。不要声称记得本次对话之外的事情。")
    else:
        pool = eligibility.filter_eligible_memories(
            database.list_memories(device_id, character_id))
        query_vector, vectors = _hybrid_inputs(
            device_id, character_id, query_text)
        memories = select_memories(
            pool, query_text, query_vector=query_vector,
            vectors=vectors,
            explore=usage_ledger.exploration_allowed(
                device_id,
                usage_ledger.current_attribution().get(
                    "letter_id")))
        if memories:
            lines = []
            for m in memories:
                extra = f" ({m['emotion']})" if m.get("emotion") else ""
                # Batch 2 confidence/status口径 (定稿 §2.2/§2.3):
                # disputed or low-confidence facts are tentative —
                # never state them as settled; an expired plan is
                # past, not ongoing. Superseded/historical/resolved
                # memories never reach this pool (list_memories).
                notes = []
                if m.get("status") == "disputed" \
                        or m.get("confidence") == "low":
                    notes.append(
                        "uncertain; if mentioned, use a tentative tone"
                        if english else
                        "不确定，如提起请用试探口吻")
                valid_until = m.get("valid_until")
                if valid_until and str(valid_until)[:10] < \
                        date.today().isoformat():
                    notes.append(
                        "past plan; do not treat as still ongoing"
                        if english else
                        "过往计划，请勿当作仍在进行")
                suffix = f" ({'; '.join(notes)})" if notes else ""
                lines.append(
                    f"- [{m['kind']}]{extra} {m['text']}{suffix}")
            header = ("Memories about this pen pal (as told by them, "
                      "unverified; refer naturally, do not recite):\n"
                      if english else
                      "关于这位笔友的记忆（对方自述，未核实；自然引用，不要逐条复述）：\n")
            parts.append(header + "\n".join(lines))
            # No recall registration here: replies.py registers the
            # recall exactly once after the reply is generated, with
            # cited_ids so only cited memories gain importance.
            # Registering at injection too double-counted recall_count
            # (and touched last_recalled_at) for every reply.

    insights = [m for m in memories if m["kind"] == "insight"]
    if insights:
        parts.append(
            f"[My latest insight about them] {insights[0]['text']}"
            if english else
            f"【我对对方的最新感悟】{insights[0]['text']}")

    # Batch 6 character journal (定稿 §8.4.5): stage-filtered
    # current state + at most one unmentioned approved public
    # event + de-themed behavior tone. Public objects only — this
    # assembly path has no access to the Private Vault. Ari gets
    # no journal block (no human life events).
    journal_selection = journal.select_journal_context(
        device_id, character_id, stage, english)
    if journal_selection["text"]:
        parts.append(journal_selection["text"])

    return {"text": "\n\n".join(parts), "memories": memories,
            "journal": journal_selection}


def build_reply_context_dict(device_id: str, character_id: str,
                             query_text: str | None = None) -> dict:
    """Structured version of the same context (for tests / debugging).
    Does not register recalls."""
    persona = database.get_persona(device_id, character_id)
    eligible_thread = [
        lt for lt in eligibility.filter_eligible_letters(
            database.list_thread(device_id, character_id))
        if not (lt["direction"] == "user"
                and lt.get("status") == "in_transit")]
    if query_text is None:
        user_letters = [lt for lt in eligible_thread
                        if lt["direction"] == "user"]
        query_text = user_letters[-1]["text"] if user_letters else ""
    disabled_all = database.memory_disabled_all(device_id, character_id)
    if disabled_all:
        memories = []
    else:
        pool = eligibility.filter_eligible_memories(
            database.list_memories(device_id, character_id))
        query_vector, vectors = _hybrid_inputs(
            device_id, character_id, query_text)
        memories = select_memories(
            pool, query_text, query_vector=query_vector,
            vectors=vectors,
            explore=usage_ledger.exploration_allowed(
                device_id,
                usage_ledger.current_attribution().get(
                    "letter_id")))
    summary = _eligible_summary(device_id, character_id, persona["summary"])
    char = database.get_character(character_id) or {}
    return {
        "character_id": character_id,
        "language": detect_language(query_text),
        "memory_disabled_all": disabled_all,
        "interaction_personality": char.get("interaction_personality"),
        "interaction_personality_en": char.get("interaction_personality_en"),
        "persona": {
            "stage": persona["relationship_stage"],
            "summary": summary,
            "summary_version": persona.get("summary_version", 0),
            "traits": persona["traits"],
            "interaction_count": persona["interaction_count"],
            "relationship_depth": persona.get("relationship_depth", 0),
            "interaction_familiarity":
                persona.get("interaction_familiarity", 0.2),
            "cadence_state": persona.get("cadence_state", "active"),
            "cadence_gap_days": persona.get("cadence_gap_days"),
            "personality_tags": personality.tags_for(character_id),
        },
        "recent_letters": eligible_thread[-3:],
        "memories": memories,
        "insight": next((m for m in memories if m["kind"] == "insight"), None),
        "journal": journal.select_journal_context(
            device_id, character_id,
            persona["relationship_stage"],
            detect_language(query_text) == EN),
    }
