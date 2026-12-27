"""Monthly character zip import (admin only).

Zip format (one pen pal per zip; a single wrapping folder is OK):

    profile.json   required, UTF-8 JSON object, fields below
    avatar.jpg     required, JPEG
    life1.jpg      optional, JPEG (enclosed when the moment is right)
    life2.jpg      optional, JPEG (enclosed when the moment is right)
    work.jpg       optional, JPEG (stored as life3.jpg, enclosed when the moment is right)

profile.json fields: id (e.g. US07), name, gender, occupation,
personality, writing_style, boundaries, life_history (required);
name_en, age (18-120), occupation_en, city, city_en, motto,
motto_en, personality_en, writing_style_en, boundaries_en,
life_history_en, interaction_personality, hobbies[], topics[]
(optional; bilingual *_en needed before an issue can publish).

Import always creates a draft; photo_status=ready only when all
four photos are present. Photos land in DATA_DIR/photos/<id>/ so
they survive image upgrades (seed photos stay in the image).
"""
import io
import json
import lzma
import re
import shutil
import zipfile
import zlib
from pathlib import Path

from . import database
from .config import settings

MAX_ZIP_BYTES = 20 * 1024 * 1024
MAX_ENTRIES = 20
MAX_PHOTO_BYTES = 5 * 1024 * 1024
MAX_PROFILE_BYTES = 256 * 1024
PHOTO_MAP = {"avatar.jpg": "avatar.jpg", "life1.jpg": "life1.jpg",
             "life2.jpg": "life2.jpg", "work.jpg": "life3.jpg",
             "life3.jpg": "life3.jpg"}
REQUIRED_FIELDS = ("id", "name", "gender", "occupation", "personality",
                   "writing_style", "boundaries", "life_history")

FORMAT_SPEC = {
    "format": "slowfriend-character-zip-v1",
    "files": {
        "profile.json": "required, UTF-8 JSON object",
        "avatar.jpg": "required JPEG",
        "life1.jpg": "optional JPEG, enclosed when the moment is right",
        "life2.jpg": "optional JPEG, enclosed when the moment is right",
        "work.jpg": "optional JPEG, stored as life3.jpg, enclosed when the moment is right",
    },
    "required_fields": list(REQUIRED_FIELDS),
    "optional_fields": [
        "name_en", "age", "occupation_en", "city", "city_en", "motto",
        "motto_en", "personality_en", "writing_style_en",
        "boundaries_en", "life_history_en", "interaction_personality",
        "hobbies", "topics"],
    "limits": {"zip_bytes": MAX_ZIP_BYTES, "photo_bytes": MAX_PHOTO_BYTES,
               "profile_bytes": MAX_PROFILE_BYTES},
    "notes": [
        "One pen pal per zip; a single wrapping folder is allowed.",
        "Import creates a draft; set ready after review.",
        "photo_status=ready only with all four photos.",
        "Bilingual *_en fields are required before issue publish.",
        "All photos are AI-generated virtual-person images; label "
        "them as such wherever shown.",
    ],
    "example_profile": {
        "id": "US07", "name": "示例", "name_en": "Example", "age": 35,
        "gender": "女", "occupation": "教师", "occupation_en": "Teacher",
        "city": "丹佛", "city_en": "Denver", "motto": "慢慢来",
        "motto_en": "Slowly, steadily",
        "personality": "温和", "personality_en": "Gentle",
        "writing_style": "长信", "writing_style_en": "Long letters",
        "boundaries": "知己，非恋人", "boundaries_en": "Confidant",
        "life_history": "定稿人生经历", "life_history_en": "Life story",
        "hobbies": ["园艺"], "topics": ["日常"],
    },
}


class CharacterImportError(ValueError):
    def __init__(self, problems):
        self.problems = list(problems)
        super().__init__("; ".join(self.problems))


# Expected failures when decompressing a damaged/hostile zip entry:
# CRC mismatch / truncated data (BadZipFile, EOFError), unsupported
# compression method (NotImplementedError), encrypted entry
# (RuntimeError), corrupt deflate stream (zlib.error). These are
# validation problems (400), never 500s. Deliberately not a broad
# Exception catch: programming/DB errors must still surface.
_DECOMPRESS_ERRORS = (zipfile.BadZipFile, zipfile.LargeZipFile,
                      NotImplementedError, RuntimeError, EOFError,
                      zlib.error, lzma.LZMAError)


def _read_capped(zf, info, limit: int) -> bytes | None:
    """Decompress at most limit+1 bytes; None when over. A forged
    header claiming a small file_size cannot expand unbounded.
    Raises _DECOMPRESS_ERRORS on corrupt/unsupported entries."""
    with zf.open(info) as fh:
        blob = fh.read(limit + 1)
    return None if len(blob) > limit else blob


def parse_character_zip(data: bytes) -> tuple[dict, dict[str, bytes], list[str]]:
    """Return (profile, {stored_filename: bytes}, warnings)."""
    problems: list[str] = []
    warnings: list[str] = []
    if not data:
        raise CharacterImportError(["empty upload"])
    if len(data) > MAX_ZIP_BYTES:
        raise CharacterImportError(
            [f"zip exceeds {MAX_ZIP_BYTES // 1024 // 1024}MB"])
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise CharacterImportError(["not a valid zip file"])
    infos = [i for i in zf.infolist() if not i.is_dir()]
    if len(infos) > MAX_ENTRIES:
        problems.append(f"too many files (max {MAX_ENTRIES})")
    # Normalise: strip one common wrapping folder.
    names = [i.filename.replace("\\", "/") for i in infos]
    prefixes = {n.split("/")[0] for n in names if "/" in n}
    strip = ""
    if len(prefixes) == 1 and all("/" in n for n in names):
        strip = prefixes.pop() + "/"
    entries: dict[str, zipfile.ZipInfo] = {}
    for info, name in zip(infos, names):
        rel = name[len(strip):] if strip else name
        if (rel.startswith("/") or ".." in rel.split("/")
                or "/" in rel):
            problems.append(f"unsafe or nested path: {name}")
            continue
        if info.external_attr >> 28 == 0xA:  # symlink
            problems.append(f"symlink not allowed: {name}")
            continue
        base = rel.lower()
        if base in entries:
            problems.append(f"duplicate file: {rel}")
            continue
        entries[base] = info
    profile = None
    info = entries.get("profile.json") or entries.get("character.json")
    if info is None:
        problems.append("profile.json is required")
    elif info.file_size > MAX_PROFILE_BYTES:
        problems.append("profile.json too large")
    else:
        try:
            blob = _read_capped(zf, info, MAX_PROFILE_BYTES)
        except _DECOMPRESS_ERRORS as e:
            problems.append(f"profile.json unreadable in zip: {e}")
            blob = b"{}"
        if blob is None:
            problems.append("profile.json too large")
            blob = b"{}"
        try:
            profile = json.loads(blob.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as e:
            problems.append(f"profile.json invalid: {e}")
        if profile is not None and not isinstance(profile, dict):
            problems.append("profile.json must be a JSON object")
            profile = None
    photos: dict[str, bytes] = {}
    for src, stored in PHOTO_MAP.items():
        info = entries.get(src)
        if info is None:
            continue
        if stored in photos:
            problems.append(f"both work.jpg and life3.jpg given")
            continue
        if info.file_size > MAX_PHOTO_BYTES:
            problems.append(f"{src} exceeds 5MB")
            continue
        try:
            blob = _read_capped(zf, info, MAX_PHOTO_BYTES)
        except _DECOMPRESS_ERRORS as e:
            problems.append(f"{src} unreadable in zip: {e}")
            continue
        if blob is None:
            problems.append(f"{src} exceeds 5MB")
            continue
        if not blob.startswith(b"\xff\xd8\xff"):
            problems.append(f"{src} is not a JPEG")
            continue
        photos[stored] = blob
    if "avatar.jpg" not in photos:
        problems.append("avatar.jpg is required (JPEG)")
    for stored in ("life1.jpg", "life2.jpg", "life3.jpg"):
        if stored not in photos:
            warnings.append(f"missing {stored}: photo_status stays pending")
    unknown = set(entries) - set(PHOTO_MAP) - {
        "profile.json", "character.json"}
    for name in sorted(unknown):
        warnings.append(f"ignored unknown file: {name}")
    if profile is not None:
        string_fields = (
            "id", "name", "name_en", "gender", "occupation",
            "occupation_en", "city", "city_en", "motto", "motto_en",
            "personality", "personality_en", "writing_style",
            "writing_style_en", "boundaries", "boundaries_en",
            "life_history", "life_history_en",
            "interaction_personality")
        for field in string_fields:
            v = profile.get(field)
            if v is not None and not isinstance(v, str):
                problems.append(f"profile.{field} must be a string")
        for field in REQUIRED_FIELDS:
            v = profile.get(field)
            if not (isinstance(v, str) and v.strip()):
                problems.append(f"profile.{field} is required")
        cid = profile.get("id")
        if isinstance(cid, str) and cid.strip() and not re.fullmatch(
                r"[A-Z]{2}\d{2}", cid.strip().upper()):
            problems.append(
                "profile.id must look like US07 (2 letters + 2 digits)")
        age = profile.get("age")
        if age is not None and not (isinstance(age, int)
                                    and not isinstance(age, bool)
                                    and 18 <= age <= 120):
            problems.append("profile.age must be 18-120")
        for field in ("hobbies", "topics"):
            v = profile.get(field)
            if v is not None and not (
                    isinstance(v, list)
                    and all(isinstance(x, str) for x in v)):
                problems.append(f"profile.{field} must be a string list")
    if problems:
        raise CharacterImportError(problems)
    return profile, photos, warnings


def import_character_zip(data: bytes) -> dict:
    profile, photos, warnings = parse_character_zip(data)
    cid = str(profile["id"]).strip().upper()
    if not re.fullmatch(r"[A-Z]{2}\d{2}", cid):
        raise CharacterImportError(
            ["profile.id must look like US07 (2 letters + 2 digits)"])
    fields = {k: v for k, v in profile.items()
              if k in FORMAT_SPEC["required_fields"]
              or k in FORMAT_SPEC["optional_fields"]}
    fields["id"] = cid
    fields["listing_status"] = "draft"
    fields["photo_status"] = (
        "ready" if len(photos) == 4 else "pending")
    fields["photo_url"] = f"/static/photos/{cid}/avatar.jpg"
    dest = settings.DATA_DIR / "photos" / cid
    if dest.exists():
        raise CharacterImportError(
            [f"photos for {cid} already exist; refusing overwrite"])
    created = database.create_character(fields)  # validates id/dupes
    try:
        dest.mkdir(parents=True)
        for name, blob in photos.items():
            (dest / name).write_bytes(blob)
    except OSError as e:
        shutil.rmtree(dest, ignore_errors=True)
        with database.connect() as conn:
            conn.execute("DELETE FROM characters WHERE id = ?", (cid,))
        raise CharacterImportError([f"photo write failed: {e}"])
    return {"character": created, "photos": sorted(photos),
            "warnings": warnings}
