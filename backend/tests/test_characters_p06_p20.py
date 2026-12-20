"""P06–P20 seed — run with: python -m pytest tests/ -q

Covers: every P06–P20 seed entry is complete (all fields, correct
types/values, relative photo URLs); P06–P20 are locked by default;
unlocks are granted in UNLOCK_ORDER from P06; the 7 existing unlock
slots (2 points + 5 referral) reach exactly P12 and P13–P20 stay
locked; life_history is verbatim against the characters.md 定稿
(spot-checked in full for P06/P11/P17/P20 — the strings below are
copied from that file); and an old DB that only has P01–P05 gains
P06–P20 on startup without touching existing rows.

Deliberately does NOT check that P06–P20 photo files exist on disk:
those files land with the separate photo batch. Only the URL fields
and seed structure are asserted here.
"""
import json
import os
import tempfile

os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="penpal-p06-test-")
os.environ["JWT_SECRET"] = "test-secret"

from fastapi.testclient import TestClient  # noqa: E402

from app import database  # noqa: E402
from app.characters import BY_ID, CHARACTERS, PHOTO_FILES, UNLOCK_ORDER  # noqa: E402
from app.main import app  # noqa: E402

database.init_db()
client = TestClient(app)

# Name / age / gender / occupation / city / motto per the task spec.
# Gender for P07/P10/P17/P19 is the coordinator's decision, pending
# the user's final confirmation; the rest follow characters.md.
EXPECTED = {
    "P06": ("何以安", 24, "male", "医学院研究生", "长沙",
            "大道理我不会说，只说我见过的、想过的；身体不舒服，记得先去医院。"),
    "P07": ("苏青禾", 21, "female", "新闻系大三学生", "南京",
            "我问题很多，但每个问题都是认真的——你的故事，我想好好写下来。"),
    "P08": ("陆远舟", 28, "male", "银行客户经理", "合肥",
            "人比数字难，也比数字有意思；这事急不得，咱们饭桌上慢慢聊。"),
    "P09": ("江一舟", 26, "female", "新媒体运营", "广州",
            "流量会过去，日子还得自己过；不火也可以做下去的理由，我们一起找。"),
    "P10": ("许静姝", 32, "female", "战略咨询顾问", "北京",
            "出差见过太多公司和选择，我帮你把真正的问题找出来。"),
    "P11": ("方守仁", 68, "male", "退休中学语文教师", "平顶山",
            "一句话可以慢慢长出来，不急，老师等你。"),
    "P12": ("赵大山", 55, "male", "山村邮递员", "黔东南",
            "信到了，人就到了；山路我走了三十年，这句话一直算数。"),
    "P13": ("沈海潮", 42, "male", "远洋轮机员", "烟台",
            "海上夜很长，信是和陆地唯一的线；想家的话，跟我说说。"),
    "P14": ("吴锦堂", 61, "male", "老裁缝", "苏州",
            "衣服要合身，日子也要合身；一针一线，慢慢来。"),
    "P15": ("林蔓", 36, "female", "植物园植物学家", "昆明",
            "植物不会骗人，慢慢长就好；焦虑的时候，跟花说说话。"),
    "P16": ("秦夜", 30, "female", "夜班电台主持人", "哈尔滨",
            "深夜里有人愿意听，本身就是安慰；晚安，明天见。"),
    "P17": ("孟行之", 38, "male", "旅行画家", "成都",
            "在路上也不等于逃避；今天看到的，信里告诉你。"),
    "P18": ("唐棠", 29, "female", "面点师傅", "天津",
            "揉面的时候，心是静的；一笼包子，一段日子。"),
    "P19": ("叶星澜", 23, "female", "天文系大四学生", "南京",
            "宇宙很大，烦恼可以放小一点；星星不会催你。"),
    "P20": ("白晓", 27, "male", "市图书馆管理员", "西安",
            "书里的话，我再说一遍给你听；不急，慢慢走。"),
}

# Verbatim 定稿人生经历 (characters.md) — full text for the spot check.
EXPECTED_LIFE_HISTORY = {
    "P06": (
        "出生在湖南长沙，家里没人学医，他是第一个。大学读临床医学，现在读研究生，"
        "白天在医院见习，夜里写论文。见过抢救，也见过家属在走廊里哭，所以说话很克制。"
        "他最大的愿望是以后当一个“病人敢问问题”的医生。"
    ),
    "P11": (
        "出生在河南平顶山，1960 年代生人，师范毕业后在县城中学教了四十年语文。"
        "教过的学生有当老师的、有开店的、有在外打工的。退休后回老家种菜、抄诗，"
        "孙子周末回来，他就讲古。老伴身体不太好，他每天早起做饭、散步，日子过得很慢。"
    ),
    "P17": (
        "出生在山西太原，大学读美术，毕业后没进公司，背着画架开始旅行。"
        "去过西藏、新疆、云南，画过很多地方，也画过很多陌生人。38 岁，没买房，"
        "没结婚，住在成都一个小院子里，靠卖画和接插画活着。信里常有一段“今天看到的”。"
    ),
    "P20": (
        "出生在陕西西安，大学读图书馆学，毕业进了市图书馆做管理员。"
        "每天整理旧书、给读者推荐书，日子过得很安静。27 岁，未婚，喜欢雨天，"
        "喜欢在书架间慢慢走。他信写得有书卷气，常引用一句书里的话。"
    ),
}

P06_P20 = [f"P{i:02d}" for i in range(6, 21)]


def _auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def _new_device(device_id: str, age: int = 30) -> str:
    # Age-only device registration is closed; register via birth_date.
    r = client.post("/api/v1/auth/device",
                    json={"device_id": device_id, "birth_date": "1990-01-01"})
    assert r.status_code == 200, r.text
    return r.json()["token"]


def _grant_referral_unlocks(device_id: str, count: int) -> None:
    """count successful referrals for this device (test-only setup:
    record + mark successful directly; the send-letter flow calls the
    same mark function on a referred device's first letter)."""
    for i in range(count):
        referred = f"p06-ref-{device_id}-{i}"
        database.record_referral(device_id, referred)
        database.mark_referral_successful(referred)
    assert database.referral_count(device_id) == count


def test_seed_has_all_20_and_p06_p20_fields_complete():
    assert len(CHARACTERS) == 20
    assert [c["id"] for c in CHARACTERS] == [f"P{i:02d}" for i in range(1, 21)]
    assert UNLOCK_ORDER == P06_P20
    for pid in P06_P20:
        c = BY_ID[pid]
        name, age, gender, occupation, city, motto = EXPECTED[pid]
        assert c["name"] == name, pid
        assert c["age"] == age, pid
        assert c["gender"] == gender, pid
        assert c["occupation"] == occupation, pid
        assert c["city"] == city, pid
        assert c["motto"] == motto, pid
        for field in ("personality", "appearance", "writing_style",
                      "boundaries", "life_history", "photo_prompt"):
            assert isinstance(c[field], str) and c[field].strip(), (pid, field)
        for field in ("hobbies", "topics"):
            assert isinstance(c[field], list) and len(c[field]) >= 3, (pid, field)
            assert all(isinstance(x, str) and x for x in c[field]), (pid, field)
        assert c["photo_prompt"].startswith("AI 生成的真人生活照，中国人"), pid
        # Photo URL scheme: relative paths, no host baked in.
        assert c["photo_url"] == f"/static/photos/{pid}/avatar.jpg", pid
        assert c["photo_status"] == "ready", pid
        assert [p["photo_url"] for p in c["photos"]] == [
            f"/static/photos/{pid}/life1.jpg",
            f"/static/photos/{pid}/life2.jpg",
            f"/static/photos/{pid}/life3.jpg",
        ], pid
        assert [p["photo_url"] for p in c["candid_photos"]] == [
            f"/static/photos/{pid}/candid1.jpg",
            f"/static/photos/{pid}/candid2.jpg",
        ], pid
        assert all(p["is_placeholder"] is False for p in c["photos"]), pid
        assert all(p["label"] == "AI 生成 · 虚拟人物"
                   for p in c["photos"] + c["candid_photos"]), pid
        assert c["relationship"] == "知己", pid
        assert c["is_ai"] is True, pid
        assert c["unlocked_by_default"] is False, pid
        # Seed round-trips through the DB unchanged.
        db_c = database.get_character(pid)
        assert db_c is not None, pid
        assert db_c["life_history"] == c["life_history"], pid
        assert db_c["unlocked_by_default"] is False, pid
        assert db_c["city"] == city and db_c["motto"] == motto, pid


def test_life_history_verbatim_spot_check():
    for pid, expected in EXPECTED_LIFE_HISTORY.items():
        assert BY_ID[pid]["life_history"] == expected, pid
        assert database.get_character(pid)["life_history"] == expected, pid


def test_characters_endpoint_returns_20_with_p06_p20_locked():
    tok = _new_device("p06-api-device-001")
    r = client.get("/api/v1/characters", headers=_auth(tok))
    assert r.status_code == 200
    chars = {c["id"]: c for c in r.json()}
    assert set(chars) == {f"P{i:02d}" for i in range(1, 21)}
    for pid in P06_P20:
        assert chars[pid]["unlocked"] is False, pid
        # Public view never leaks the fixed life history or boundaries.
        assert "life_history" not in chars[pid], pid
        assert "boundaries" not in chars[pid], pid
    r = client.get("/api/v1/characters/P20", headers=_auth(tok))
    assert r.status_code == 200
    assert r.json()["unlocked"] is False
    assert r.json()["name"] == "白晓"
    assert r.json()["photo_url"] == "/static/photos/P20/avatar.jpg"


def test_new_device_default_unlocked_is_only_p01_p05():
    device_id = "p06-default-device-001"
    _new_device(device_id)
    assert database.unlocked_character_ids(device_id) == [
        "P01", "P02", "P03", "P04", "P05"]


def test_unlock_order_from_p06_one_slot_grants_p06():
    device_id = "p06-unlock-one-001"
    _new_device(device_id)
    for i in range(100):
        database.award_point(device_id, "write", ref_id=f"p06w{i}")
    entitled = database.evaluate_unlocks(device_id)
    assert entitled == ["P06"]
    assert database.unlocked_character_ids(device_id) == [
        "P01", "P02", "P03", "P04", "P05", "P06"]


def test_all_seven_slots_reach_p12_and_p13_p20_stay_locked():
    device_id = "p06-unlock-all-001"
    _new_device(device_id)
    for i in range(300):
        database.award_point(device_id, "write", ref_id=f"p06a{i}")
    assert database.points_unlocks(database.points_balance(device_id)) == 2
    _grant_referral_unlocks(device_id, 50)
    assert database.referral_unlocks(database.referral_count(device_id)) == 5
    entitled = database.evaluate_unlocks(device_id)
    assert entitled == ["P06", "P07", "P08", "P09", "P10", "P11", "P12"]
    assert database.unlocked_character_ids(device_id) == [
        "P01", "P02", "P03", "P04", "P05",
        "P06", "P07", "P08", "P09", "P10", "P11", "P12"]
    for pid in ("P13", "P14", "P15", "P16", "P17", "P18", "P19", "P20"):
        assert pid not in database.unlocked_character_ids(device_id), pid
    # No further entitlement exists: max slots = 2 points + 5 referral.
    assert database.points_unlocks(10 ** 9) == 2
    assert database.referral_unlocks(10 ** 9) == 5


def test_old_db_with_only_p01_p05_gains_p06_p20_without_touching_old_rows(tmp_path):
    """Simulate an already-deployed DB: only P01–P05 rows exist, one
    with a hand-edited motto. Re-running init_db() must INSERT the
    missing P06–P20 rows and leave the old rows exactly as they were."""
    from app.config import settings

    old_data, old_db = settings.DATA_DIR, settings.DB_PATH
    try:
        settings.DATA_DIR = tmp_path
        settings.DB_PATH = tmp_path / "penpal.db"
        database.init_db()
        with database.connect() as conn:
            conn.execute("DELETE FROM characters WHERE id >= 'P06'")
            conn.execute(
                "UPDATE characters SET motto = ? WHERE id = 'P01'",
                ("sentinel-motto-keep-me",))
        assert database.get_character("P06") is None
        database.init_db()  # startup seed on the old DB
        for pid in P06_P20:
            assert database.get_character(pid) is not None, pid
            assert database.get_character(pid)["name"] == EXPECTED[pid][0], pid
        p01 = database.get_character("P01")
        assert p01["motto"] == "sentinel-motto-keep-me"  # not overwritten
        assert p01["life_history"] == BY_ID["P01"]["life_history"]
        assert len(database.list_characters()) == 20
    finally:
        settings.DATA_DIR, settings.DB_PATH = old_data, old_db
