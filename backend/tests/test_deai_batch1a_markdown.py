"""De-AI batch 1A: Markdown residue cleanup for generated letters.

Letters are plain text; paired emphasis, heading/list/quote
markers, inline code, URL links and rule/fence lines are stripped,
ordinary asterisks/hashes/underscores must survive. The last two
tests drive llm.generate_reply_text end to end (scripted provider
+ scripted semantic review, the _fake_generation pattern from
test_batch6_journal.py) to prove cleanup runs on the first draft
and on the semantic-revision draft alike.
"""
from app.content_filter import strip_markdown_residue


def test_paired_italic_stripped():
    text = "The book is *84, Charing Cross Road* by Helene Hanff."
    assert strip_markdown_residue(text) == \
        "The book is 84, Charing Cross Road by Helene Hanff."


def test_paired_bold_stripped():
    assert strip_markdown_residue("我推荐**这本书**给你。") == \
        "我推荐这本书给你。"


def test_bold_and_italic_together():
    assert strip_markdown_residue("**重要**，还有*这一句*。") == \
        "重要，还有这一句。"


def test_line_start_heading_stripped():
    text = "# 一封信\n正文第一段。\n## 小节\n正文第二段。"
    assert strip_markdown_residue(text) == \
        "一封信\n正文第一段。\n小节\n正文第二段。"


def test_multiplication_not_touched():
    text = "车库长宽是 2*3 米，另一间 4*5 米。"
    assert strip_markdown_residue(text) == text


def test_spaced_arithmetic_not_touched():
    text = "3 * 4 * 5 = 60"
    assert strip_markdown_residue(text) == text


def test_hash_number_not_touched():
    text = "这是 #1 号信箱，排第 #2。"
    assert strip_markdown_residue(text) == text


def test_plain_text_unchanged():
    text = "辉仔：\n\n丹佛冷了。天气冷，出门多穿一层。\n\nJames"
    assert strip_markdown_residue(text) == text


def test_unpaired_asterisk_kept():
    text = "备注*：这件事我还没想好。"
    assert strip_markdown_residue(text) == text


def test_idempotent():
    text = "# 标题\n推荐 *84, Charing Cross Road* 和 **诗集**。"
    once = strip_markdown_residue(text)
    assert strip_markdown_residue(once) == once


# ---- review fixes: nesting, CJK multiplication, wider coverage ----

def test_nested_emphasis_fully_unwrapped():
    # One pass strips only the inner *比喻*, leaving the outer **;
    # iteration to a fixed point must remove both layers.
    text = "**开头 *比喻* 结尾**"
    once = strip_markdown_residue(text)
    assert once == "开头 比喻 结尾"
    assert strip_markdown_residue(once) == once


def test_nested_italic_outside_bold_unwrapped():
    assert strip_markdown_residue("*开头 **比喻** 结尾*") == \
        "开头 比喻 结尾"


def test_triple_asterisk_stripped():
    assert strip_markdown_residue("我推荐***这本书***给你。") == \
        "我推荐这本书给你。"


def test_cjk_multiplication_not_touched():
    # Single * between CJK chars on both sides is multiplication.
    assert strip_markdown_residue("长*宽*高") == "长*宽*高"
    assert strip_markdown_residue("面积按长*宽*高算。") == \
        "面积按长*宽*高算。"


def test_single_asterisk_with_punctuation_side_still_stripped():
    # 3-character content is emphasis, not a formula variable,
    # even with CJK on one side and punctuation on the other.
    assert strip_markdown_residue("还有*这一句*。") == "还有这一句。"
    assert strip_markdown_residue("*这一句*是重点。") == "这一句是重点。"
    assert strip_markdown_residue("前*这一句*后") == "前这一句后"


def test_heading_indent_up_to_three_spaces():
    assert strip_markdown_residue("   ## 小节\n正文。") == "小节\n正文。"
    # 4+ spaces is code-block style, kept verbatim.
    assert strip_markdown_residue("    ## 小节") == "    ## 小节"


def test_heading_without_space():
    # Spaceless heading stripping is CJK-only; a spaceless ASCII
    # "#Title" is a hashtag and stays (second re-review P2).
    assert strip_markdown_residue("#标题\n正文。") == "标题\n正文。"
    assert strip_markdown_residue("##标题") == "标题"
    assert strip_markdown_residue("#Hello 世界") == "#Hello 世界"
    assert strip_markdown_residue("#MeToo 运动") == "#MeToo 运动"
    assert strip_markdown_residue("#Title") == "#Title"
    # With a separating space it is a heading in any language.
    assert strip_markdown_residue("# Hello") == "Hello"
    # # followed by a digit is a number, not a heading.
    assert strip_markdown_residue("#1号信箱") == "#1号信箱"


def test_heading_closing_sequence_stripped():
    assert strip_markdown_residue("## 标题 ##\n正文。") == "标题\n正文。"
    assert strip_markdown_residue("## 标题 ##  ") == "标题"


def test_underscore_emphasis_stripped():
    assert strip_markdown_residue("我推荐__这本书__给你。") == \
        "我推荐这本书给你。"
    assert strip_markdown_residue("the _book_ here") == "the book here"
    assert strip_markdown_residue("_这一句_。") == "这一句。"


def test_snake_case_not_touched():
    text = "my_file_name 和 other_name 都不变。"
    assert strip_markdown_residue(text) == text
    # Single _ around a <=2-char CJK span next to CJK text:
    # identifier / formula reading wins, same guard as single *.
    assert strip_markdown_residue("变量_名称_说明") == "变量_名称_说明"


def test_inline_code_stripped():
    assert strip_markdown_residue("用 `print` 输出。") == "用 print 输出。"
    assert strip_markdown_residue("``code`` 片段") == "code 片段"
    # Single-line triple-backtick spans unwrap too (iteration
    # peels one layer at a time); documented as stripped.
    assert strip_markdown_residue("```code```") == "code"


def test_link_and_image_unwrapped_to_text():
    assert strip_markdown_residue(
        "见[这篇文章](https://example.com/a)吧。") == "见这篇文章吧。"
    assert strip_markdown_residue(
        "![图](https://example.com/i.png)") == "图"
    assert strip_markdown_residue(
        "看 <https://example.com> 这里。") == \
        "看 https://example.com 这里。"
    # Narrowed scope: relative-path links stay verbatim.
    assert strip_markdown_residue("[注](/relative/path)") == \
        "[注](/relative/path)"


def test_rule_lines_dropped():
    assert strip_markdown_residue("上文。\n\n---\n\n下文。") == \
        "上文。\n\n下文。"
    assert strip_markdown_residue("上文。\n***\n下文。") == "上文。\n下文。"
    assert strip_markdown_residue("上文。\n- - -\n下文。") == "上文。\n下文。"


def test_code_fence_lines_dropped_content_kept():
    assert strip_markdown_residue("```python\nprint(1)\n```") == "print(1)"


def test_unordered_list_markers_stripped():
    assert strip_markdown_residue("- 第一\n- 第二") == "第一\n第二"
    assert strip_markdown_residue("* 第一\n+ 第二") == "第一\n第二"
    assert strip_markdown_residue("  - 子项") == "  子项"
    # No space after the marker: a negative number, not a list.
    assert strip_markdown_residue("-5 度") == "-5 度"
    # Narrowed scope: ordered-list numbering carries meaning.
    assert strip_markdown_residue("1. 第一") == "1. 第一"


def test_blockquote_and_strikethrough_stripped():
    assert strip_markdown_residue("> 引用一句") == "引用一句"
    assert strip_markdown_residue("~~划掉~~保留") == "划掉保留"


def test_idempotent_across_residue_kinds():
    samples = [
        "**开头 *比喻* 结尾**",
        "# 标题 ##\n- **重要**，还有*这一句*。\n\n---\n\n> 引用 `code`",
        "长*宽*高，my_file_name，#1号信箱。",
        "见[这篇文章](https://example.com/a)，用 __强调__ 和 ~~划掉~~。",
        "#MeToo 运动\n按 长*宽* 计算，__init__ 不动。",
    ]
    for text in samples:
        once = strip_markdown_residue(text)
        assert strip_markdown_residue(once) == once, text


# ---- re-review P2 fixes ----

def test_bold_wrapping_italic_without_spaces_unwrapped():
    # No separating spaces: the outer ** content contains the
    # inner * pair, and the inner pair's CJK neighbours would
    # normally keep it as multiplication — inside ** it is
    # emphasis, so both layers go.
    once = strip_markdown_residue("**这是*重点*内容**")
    assert once == "这是重点内容"
    assert strip_markdown_residue(once) == once
    assert strip_markdown_residue("__这是_重点_内容__") == "这是重点内容"
    # Guards the wider content must not break:
    assert strip_markdown_residue("长*宽*高") == "长*宽*高"
    assert strip_markdown_residue("**开头 *比喻* 结尾**") == \
        "开头 比喻 结尾"
    assert strip_markdown_residue("车库长宽是 2*3 米，另一间 4*5 米。") == \
        "车库长宽是 2*3 米，另一间 4*5 米。"
    assert strip_markdown_residue("3 * 4 * 5 = 60") == "3 * 4 * 5 = 60"
    # Identifier-shaped __…__ is kept whole (second re-review
    # P2, identifier reading wins) — this supersedes the earlier
    # "__my_file_name__" -> "my_file_name" expectation.
    assert strip_markdown_residue("__my_file_name__") == \
        "__my_file_name__"


def test_link_url_with_balanced_parentheses_unwrapped():
    # One level of balanced parentheses inside the URL
    # (Wikipedia-style Foo_(bar)) unwraps to the link text.
    assert strip_markdown_residue(
        "[维基](https://en.wikipedia.org/wiki/Foo_(bar))") == "维基"
    assert strip_markdown_residue(
        "见[维基](https://en.wikipedia.org/wiki/Foo_(bar))，"
        "后面(括号)。") == "见维基，后面(括号)。"
    assert strip_markdown_residue(
        "![图](https://example.com/i_(1).png)") == "图"
    # Ordinary parentheses / non-URL brackets are not links.
    assert strip_markdown_residue("普通括号(说明文字)保留") == \
        "普通括号(说明文字)保留"
    assert strip_markdown_residue("[注](见下文)") == "[注](见下文)"


def test_blockquote_before_digit_kept_as_inequality():
    # Line-start > before a digit reads as "greater than".
    assert strip_markdown_residue("> 3 小时") == "> 3 小时"
    assert strip_markdown_residue(">3小时") == ">3小时"
    # A real quote marker still goes, digit later in the line
    # or not.
    assert strip_markdown_residue("> 引用一句") == "引用一句"
    assert strip_markdown_residue("> 引用 3 小时") == "引用 3 小时"
    assert strip_markdown_residue("上文。\n> 3 小时\n> 引用一句") == \
        "上文。\n> 3 小时\n引用一句"


# ---- second re-review P2 fixes ----

def test_cjk_multiplication_guard_skips_space_and_fullwidth_punct():
    # The old both-sides-immediate-CJK guard failed when a space
    # or full-width punctuation sat between the span and the
    # neighbouring CJK character. Rule now: content of <=2 CJK
    # chars + a CJK neighbour on EITHER side (skipping spaces /
    # full-width punctuation) keeps the markers — formula
    # reading wins, 宁漏清不误伤.
    assert strip_markdown_residue("按 长*宽* 计算") == "按 长*宽* 计算"
    assert strip_markdown_residue("长*宽*，高") == "长*宽*，高"
    assert strip_markdown_residue("长 *宽* 高") == "长 *宽* 高"
    assert strip_markdown_residue("长，*宽*，高") == "长，*宽*，高"
    assert strip_markdown_residue("*宽*，高") == "*宽*，高"
    # Same guard for single underscores.
    assert strip_markdown_residue("按 长_宽_ 计算") == "按 长_宽_ 计算"
    assert strip_markdown_residue("长_宽_，高") == "长_宽_，高"
    # 3-char content is still emphasis, punctuation side or not.
    assert strip_markdown_residue("还有*这一句*。") == "还有这一句。"
    assert strip_markdown_residue("还有_这一句_。") == "还有这一句。"
    # Non-CJK content next to CJK text is still emphasis.
    assert strip_markdown_residue("读了*book*。") == "读了book。"


def test_short_cjk_italic_next_to_cjk_kept_as_tradeoff():
    # Accepted leak of the multiplication guard: a genuine
    # two-character italic adjacent to CJK text is kept, since
    # it is indistinguishable from a formula variable. With no
    # CJK neighbour at all it is still stripped.
    assert strip_markdown_residue("还有*重点*。") == "还有*重点*。"
    assert strip_markdown_residue("*重点*。") == "重点。"
    # Inside a double marker the guard does not apply.
    assert strip_markdown_residue("**这是*重点*内容**") == "这是重点内容"


def test_double_underscore_identifier_kept():
    # Pure ASCII identifier content: identifier reading wins.
    assert strip_markdown_residue("__init__") == "__init__"
    assert strip_markdown_residue("__init__() 方法") == "__init__() 方法"
    assert strip_markdown_residue("__my_file_name__") == \
        "__my_file_name__"
    # Accepted leak: an identifier-shaped English word leaks too.
    assert strip_markdown_residue("__important__") == "__important__"
    # CJK / non-identifier content is still emphasis.
    assert strip_markdown_residue("__这本书__") == "这本书"
    assert strip_markdown_residue("我推荐__这本书__给你。") == \
        "我推荐这本书给你。"
    assert strip_markdown_residue("__a-b__") == "a-b"
    # Asterisk bold has no identifier reading.
    assert strip_markdown_residue("**init**") == "init"


def test_list_marker_indent_capped_at_three_spaces():
    assert strip_markdown_residue("   - 子项") == "   子项"
    # 4+ spaces is code-block style, kept verbatim — same cap as
    # headings / quotes / fences / rules.
    assert strip_markdown_residue("    - 子项") == "    - 子项"
    assert strip_markdown_residue("    * 子项") == "    * 子项"


def test_strikethrough_needs_boundary():
    assert strip_markdown_residue("~~划掉~~保留") == "划掉保留"
    assert strip_markdown_residue("前 ~~gone~~ 后") == "前 gone 后"
    # Glued to letters/digits on either side: not strikethrough.
    assert strip_markdown_residue("a~~b~~c") == "a~~b~~c"
    assert strip_markdown_residue("2~~3~~4") == "2~~3~~4"
    assert strip_markdown_residue("~~gone~~a") == "~~gone~~a"
    # Triple tilde is not strikethrough; no partial stripping.
    assert strip_markdown_residue("~~~划掉~~~") == "~~~划掉~~~"


# ---- integration: generate_reply_text cleans every attempt ----

_CHARACTER = {
    "name": "James", "age": 40, "occupation": "教师",
    "personality": "温和", "hobbies": ["读书"],
    "writing_style": "平实", "boundaries": "知己",
    "life_history": "在丹佛教书。", "_stage": "初识",
    "_interaction_count": 0,
}


def _fake_generation(monkeypatch, replies, review_results):
    """Scripted provider outputs + scripted semantic review (the
    _fake_generation pattern from test_batch6_journal.py). Returns
    (sent_prompts, reviewed_drafts)."""
    from app import llm

    sent, reviewed = [], []
    outputs, results = list(replies), list(review_results)

    def fake_call(messages, **kwargs):
        sent.append([dict(m) for m in messages])
        return outputs.pop(0)

    def fake_review(character, draft, **kwargs):
        reviewed.append(draft)
        return results.pop(0)

    # No DB setting writes: provider config is stubbed outright.
    monkeypatch.setattr(
        llm, "_provider_config",
        lambda pid: {"base_url": "https://example.invalid",
                     "api_key": "test-key", "model": "gen-x",
                     "enabled": True})
    monkeypatch.setattr(llm, "_call_with_failover", fake_call)
    monkeypatch.setattr("app.semantic_review.review_reply", fake_review)
    return sent, reviewed


def test_first_draft_markdown_cleaned_before_review(monkeypatch):
    from app import llm
    from app.semantic_review import ReviewResult

    draft = "我读了**这本书**，还有*这一句*。我想了很久。"
    _sent, reviewed = _fake_generation(
        monkeypatch, [draft], [ReviewResult(ok=True)])
    text = llm.generate_reply_text(
        dict(_CHARACTER), "你最近在读什么？",
        provider="qwen", model="gen-x")
    assert text == "我读了这本书，还有这一句。我想了很久。"
    # Semantic review saw the cleaned text, not the raw draft.
    assert reviewed == [text]


def test_revision_draft_markdown_also_cleaned(monkeypatch):
    from app import llm
    from app.semantic_review import ReviewResult

    first = "我觉得你一定会好起来的，别担心。"
    revision = "# 标题\n我重新想了想，**慢慢来**就好，我陪你聊。"
    sent, reviewed = _fake_generation(
        monkeypatch, [first, revision],
        [ReviewResult(ok=False, findings=[{
            "category": "implicit_promise",
            "reason": "outcome promise"}]),
         ReviewResult(ok=True)])
    text = llm.generate_reply_text(
        dict(_CHARACTER), "我最近有点撑不住。",
        provider="qwen", model="gen-x")
    assert len(sent) == 2
    assert text == "标题\n我重新想了想，慢慢来就好，我陪你聊。"
    # Both drafts reached review already cleaned: the correction
    # round reuses the same cleanup call site as the first draft.
    assert reviewed == [first, text]


def test_cjk_formula_with_number_not_touched():
    assert strip_markdown_residue("长*2*高") == "长*2*高"
    assert strip_markdown_residue("宽*1.5*高") == "宽*1.5*高"
