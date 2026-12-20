"""Golden comparison: seeded characters vs the finalized dossier.

Source of truth fixture: docs/characters-intl.md (定稿档案, copied
2026-12-20). Asserts the Chinese seed fields match the dossier
verbatim so an accidental rewrite during seeding is caught.
English fields (added by the english-pipeline branch) are not
asserted here.
"""
import os
import re
import tempfile
from pathlib import Path

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="penpal-test-golden-"))
os.environ.setdefault("JWT_SECRET", "test-secret")

from app.characters import CHARACTERS  # noqa: E402

DOSSIER = (Path(__file__).resolve().parents[2]
           / "docs" / "characters-intl.md").read_text(encoding="utf-8")

FIELD_MAP = {
    "宣言": "motto",
    "性格": "personality",
    "人生经历（定稿）": "life_history",
    "工作内容": "work_content",
    "信件风格": "writing_style",
    "边界": "boundaries",
    "interaction_personality（交流行为特征，后端长期约束）":
        "interaction_personality",
    "视觉识别色": "visual_color",
}

REGION_CODES = {"美国": "US", "英国": "UK", "加拿大": "CA",
                "澳大利亚": "AU", "新加坡": "SG", "台湾": "TW",
                "香港": "HK", "全球": "global"}


def _sections() -> dict[str, str]:
    parts = re.split(r"\n## (?=[A-Z]{2}\d{2} )", DOSSIER)
    out = {}
    for part in parts[1:]:
        out[part[:4]] = part
    return out


def _field(section: str, label: str) -> str:
    m = re.search(rf"- \*\*{re.escape(label)}：\*\* (.+)", section)
    assert m, f"missing dossier field {label}"
    return m.group(1).strip()


def test_all_21_characters_match_dossier_verbatim():
    sections = _sections()
    assert len(CHARACTERS) == 21
    for char in CHARACTERS:
        section = sections[char["id"]]
        # Heading: name / age / city / occupation
        heading = section.splitlines()[0]
        assert char["name"].split("（")[0] in heading, char["id"]
        if char["age"] is not None:
            assert f"{char['age']} 岁" in heading, char["id"]
        assert char["city"].split("，")[0] in heading, char["id"]
        assert char["occupation"].split("／")[0] in heading, char["id"]
        for label, key in FIELD_MAP.items():
            expected = _field(section, label)
            if key == "motto":
                expected = expected.strip('"')
            assert char[key] == expected, f"{char['id']}.{key}"
        # Hobbies are a subset of the dossier 兴趣爱好 line.
        hobbies_line = _field(section, "兴趣爱好")
        for hobby in char["hobbies"]:
            assert hobby in hobbies_line, f"{char['id']} hobby {hobby}"
        # Region weights: top-weighted region appears in dossier line.
        weights = char.get("region_weights") or {}
        if weights:
            top = max(weights, key=weights.get)
            line = _field(section, "区域排序权重")
            names = [n for n, c in REGION_CODES.items() if c == top]
            assert any(n in line for n in names), char["id"]


def test_ari_golden_flags():
    ari = next(c for c in CHARACTERS if c["id"] == "AI01")
    assert ari["is_ai_persona"] is True
    assert ari["age"] is None
    assert "AI" in ari["occupation"]
