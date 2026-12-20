"""Per-(user, character) context for reply generation.

Assembles everything the AI needs to reply as this character:
the fixed character setting + verbatim life history, the persona
(stage + summary + traits), live memories (top 20 by evolved
importance, faded excluded), and summaries of the last 3 letters —
NOT full history, so the cost stays flat as the thread grows.

Building the context also registers the recall: every memory
included here gets recall_count + 1 and a small importance bump.
"""
from . import crisis, database, evolution


def _is_crisis_letter(lt: dict) -> bool:
    """User crisis letter, or our own crisis template reply.

    Neither may enter later LLM context: the crisis letter was
    answered by a fixed template precisely so no model improvises
    around it, and that isolation must hold for every later round,
    not just the crisis round itself.
    """
    if lt["direction"] == "user":
        return crisis.detect_crisis(lt["text"])
    return crisis.is_crisis_template(lt["text"])


def build_reply_context(device_id: str, character_id: str) -> str:
    parts: list[str] = []
    char = database.get_character(character_id)
    if not char:
        return ""
    if char.get("is_ai_persona"):
        # Ari: explicitly an AI — no age, gender or geography, and no
        # fabricated human life. Never render "None 岁" / "0 岁".
        parts.append(
            f"【人物设定】{char['name']}，一位明确标注的 AI 数字知己，"
            "没有年龄、性别和固定地理位置，不假装真人、不编造人生经历。"
            f"性格：{char['personality']}"
            f"写信风格：{char['writing_style']}"
        )
    else:
        parts.append(
            f"【人物设定】{char['name']}，{char['age']} 岁，{char['occupation']}。"
            f"性格：{char['personality']}爱好：{'、'.join(char['hobbies'])}。"
            f"写信风格：{char['writing_style']}"
        )
    title = "身份定稿" if char.get("is_ai_persona") else "人生经历（定稿）"
    parts.append(f"【{title}】{char['life_history']}")
    # Long-term interaction constraint: how this character behaves in
    # every letter, not just a profile blurb. Admin-editable; seed
    # value is the fallback (see database._decode_character).
    interaction = (char.get("interaction_personality") or "").strip()
    if interaction:
        parts.append(
            f"【交流行为特征（长期约束）】{interaction}"
            "每一封回信都按这个方式与对方交流，不要因为话题变化就换一种人格。")

    # How to address the user: registered users chose a virtual-world
    # name — use it naturally, not every sentence. Anonymous users have
    # no name: address them as "你" and never invent one.
    user = database.get_user_by_device(device_id)
    display_name = (user or {}).get("display_name") or ""
    if display_name:
        parts.append(
            f"【对方在这个虚拟世界的名字】对方叫“{display_name}”。"
            "写信时可以自然地用这个名字称呼对方，不用每句都喊，顺其自然就好。"
        )
    else:
        parts.append(
            "【称呼】对方还没有起虚拟世界姓名，写信时用“你”称呼，不要编造名字。"
        )

    persona = database.get_persona(device_id, character_id)
    # Historical isolation: a summary distilled from crisis content
    # by an older version must not re-enter LLM context.
    summary = persona["summary"]
    if crisis.contains_crisis_content(summary):
        summary = ""
    summary = summary or (
        f"我是{char['name']}，我们才刚刚认识，我正在慢慢了解你。"
    )
    traits = persona["traits"]
    parts.append(
        f"【我现在的状态】{summary}\n"
        f"我们现在的关系：{persona['relationship_stage']}（已经通过"
        f" {persona['interaction_count']} 封信交流）。"
        f"我的状态：温暖 {traits.get('warmth', 0.5):.1f}，"
        f"自豪 {traits.get('pride', 0.5):.1f}。"
        "请以这个身份和你对对方的了解写信。"
    )

    # Recent letters, summaries only (first 120 chars each).
    # Crisis letters / template replies are skipped entirely (no
    # placeholder: even a marker invites the model to probe).
    thread = [lt for lt in database.list_thread(device_id, character_id)
              if not _is_crisis_letter(lt)]
    recent = thread[-6:]
    if recent:
        lines = []
        for lt in recent:
            who = "对方" if lt["direction"] == "user" else "我"
            lines.append(f"- {who}：{lt['text'][:120]}")
        parts.append("最近的信件（节选）：\n" + "\n".join(lines))

    memories = [m for m in database.list_memories(device_id, character_id)
                if not crisis.contains_crisis_content(m["text"])][:20]
    if memories:
        lines = []
        for m in memories:
            extra = f"（{m['emotion']}）" if m.get("emotion") else ""
            lines.append(f"- [{m['kind']}]{extra} {m['text']}")
        parts.append("关于这位笔友的记忆：\n" + "\n".join(lines))
        evolution.register_recall(device_id, character_id, [m["id"] for m in memories])

    insights = [m for m in memories if m["kind"] == "insight"]
    if insights:
        parts.append(f"【我对对方的最新感悟】{insights[0]['text']}")

    return "\n\n".join(parts)


def build_reply_context_dict(device_id: str, character_id: str) -> dict:
    """Structured version of the same context (for tests / debugging)."""
    persona = database.get_persona(device_id, character_id)
    memories = [m for m in database.list_memories(device_id, character_id)
                if not crisis.contains_crisis_content(m["text"])][:20]
    summary = persona["summary"]
    if crisis.contains_crisis_content(summary):
        summary = ""
    char = database.get_character(character_id) or {}
    return {
        "character_id": character_id,
        "interaction_personality": char.get("interaction_personality"),
        "persona": {
            "stage": persona["relationship_stage"],
            "summary": summary,
            "traits": persona["traits"],
            "interaction_count": persona["interaction_count"],
        },
        "recent_letters": [
            lt for lt in database.list_thread(device_id, character_id)
            if not _is_crisis_letter(lt)
        ][-3:],
        "memories": memories,
        "insight": next((m for m in memories if m["kind"] == "insight"), None),
    }
