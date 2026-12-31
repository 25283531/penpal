"""De-AI batch 1A: Markdown residue cleanup for generated letters.

Letters are plain text; paired emphasis and line-start heading
markers are stripped, ordinary asterisks/hashes must survive.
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
