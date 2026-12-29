"""Golden comparison: seeded characters vs the finalized dossier.

Source of truth fixture: docs/characters-intl.md (定稿档案, copied
2026-12-20; appendix added 2026-12-20 by fix2/ari-golden C3).
Asserts every seed field of all 21 characters against the dossier
so an accidental rewrite during seeding is caught:

- Main dossier sections (verbatim Chinese 定稿): motto, personality,
  life_history, work_content, writing_style, boundaries,
  interaction_personality, visual_color — plus heading/hobbies/
  region prose cross-checks.
- Appendix 「种子字段黄金对照」 (exact values, source-noted there):
  name, age, gender, city, occupation, appearance, hobbies, topics,
  region_weights, photo_prompt, photo_url, photo_status, photos,
  candid_photos, relationship, is_ai, is_ai_persona,
  unlocked_by_default, and all English fields (occupation_en,
  city_en, personality_en, hobbies_en, writing_style_en,
  boundaries_en, interaction_personality_en, life_history_en).
- id: the dossier section heading itself.

That is all 36 seed fields; test_seed_field_coverage_is_complete
fails if the seed ever grows a field that is not asserted here.
Uncovered seed fields: none. (Dossier prose that is not a seed
field — 习惯 sentences, 性格摩擦, photo-prompt pointers — is not
asserted; it has no seed counterpart to drift from.)
"""
import json
import os
import re
import tempfile
from pathlib import Path

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="penpal-test-golden-"))
os.environ.setdefault("JWT_SECRET", "test-secret")

from app.characters import CHARACTERS  # noqa: E402

DOSSIER = (Path(__file__).resolve().parents[2]
           / "docs" / "characters-intl.md").read_text(encoding="utf-8")
APPENDIX_MARKER = "## 附录：种子字段黄金对照"
MAIN_DOSSIER, _, APPENDIX = DOSSIER.partition(APPENDIX_MARKER)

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

# Appendix fields compared as plain single-line strings.
APPENDIX_PLAIN_FIELDS = (
    "name", "gender", "city", "occupation", "appearance",
    "photo_prompt", "photo_status", "relationship",
    "occupation_en", "city_en", "personality_en", "writing_style_en",
    "boundaries_en", "interaction_personality_en", "life_history_en",
)
# Appendix fields written as JSON (lists / dicts / bools / null / int).
APPENDIX_JSON_FIELDS = (
    "age", "hobbies", "topics", "region_weights", "photo_url",
    "photos", "candid_photos", "is_ai", "is_ai_persona",
    "unlocked_by_default", "hobbies_en", "topics_en",
)

REGION_CODES = {"美国": "US", "英国": "UK", "加拿大": "CA",
                "澳大利亚": "AU", "新加坡": "SG", "台湾": "TW",
                "香港": "HK", "全球": "global"}


def _sections() -> dict[str, str]:
    parts = re.split(r"\n## (?=[A-Z]{2}\d{2} )", MAIN_DOSSIER)
    out = {}
    for part in parts[1:]:
        out[part[:4]] = part
    return out


def _appendix_sections() -> dict[str, str]:
    parts = re.split(r"\n### (?=[A-Z]{2}\d{2} )", APPENDIX)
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
    assert set(sections) == {c["id"] for c in CHARACTERS}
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


def test_all_21_characters_match_appendix_exactly():
    """Every field the main dossier lacks (English *_en, gender,
    appearance, topics, photo/relationship/unlock structure, exact
    name/age/city/occupation/hobbies/region_weights) matches the
    appendix exact values, field by field."""
    assert APPENDIX, "dossier appendix missing"
    sections = _appendix_sections()
    assert [c["id"] for c in CHARACTERS] == list(sections), (
        "appendix must list all 21 characters in seed order")
    for char in CHARACTERS:
        section = sections[char["id"]]
        for key in APPENDIX_PLAIN_FIELDS:
            expected = _field(section, key)
            assert char[key] == expected, f"{char['id']}.{key}"
        for key in APPENDIX_JSON_FIELDS:
            expected = json.loads(_field(section, key))
            assert char[key] == expected, f"{char['id']}.{key}"


def test_seed_field_coverage_is_complete():
    """No seed field may exist without a golden assertion above:
    main-dossier fields + appendix fields + id == the seed key set
    (uniform across all 21 characters)."""
    covered = ({"id"} | set(FIELD_MAP.values())
               | set(APPENDIX_PLAIN_FIELDS) | set(APPENDIX_JSON_FIELDS))
    for char in CHARACTERS:
        assert set(char) == covered, (
            f"{char['id']}: uncovered={sorted(set(char) - covered)} "
            f"stale={sorted(covered - set(char))}")
    assert len(covered) == 36


def test_ari_golden_flags():
    ari = next(c for c in CHARACTERS if c["id"] == "AI01")
    assert ari["is_ai_persona"] is True
    assert ari["age"] is None
    assert ari["gender"] == "none"
    assert "AI" in ari["occupation"]
    humans = [c for c in CHARACTERS if c["id"] != "AI01"]
    assert all(c["is_ai_persona"] is False for c in humans)
    assert sum(c["gender"] == "female" for c in humans) == 11
    assert sum(c["gender"] == "male" for c in humans) == 9
