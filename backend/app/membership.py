"""Membership tiers + reply scheduling (pure entitlement rules).

Prices are NOT defined here: they live in Google Play Console /
App Store Connect and are shown to users by the store billing UI.
Entitlement comes only from a store-verified subscription row
(app/billing.py + the subscriptions table); there is no free-phase
flag and no server-side price list to drift from the stores.

Tiers (all unlimited active pen pals; same pen pal max 1 letter/day):
  free     1 letter/day, reply +3 days, points/referral archive redeem
  member   2 letters/day, reply +1 day, 1 archive ticket / 30 days
           (hold at most 2; spend 1 to permanently redeem a past-issue
           pen pal), expedite 1 reply / calendar month
  premium  3 letters/day, first letter each day replies +12 hours,
           later letters that day +1 day, archive unlimited,
           expedite 2 replies / calendar month
Points/referral tickets and member archive tickets are permanent;
written-to pen pals never re-lock. Legacy max_active_characters=null.

Reply schedule (slow letters — a reply is never instant): the
ACCOUNT's first-ever letter replies in about 1 minute;
every later letter replies free +3 days, member +1 day, premium
first-of-day +12 hours then +1 day. Daily caps are per account
(free 1, member 2, premium 3) plus at most 1/day to the same pen pal.
In-transit letters stay unread until due and never block sending
within those caps. Expedite (member 1/month, premium 2/month) moves
one in-transit non-crisis reply to due-now, once per letter. The due moment
is a full UTC timestamp; generation only happens at/after it, so a
reply cannot become visible early.
"""
import os
from datetime import date, datetime, timedelta, timezone

# Delivery stages for a user's in-transit letter, derived from real
# state only (sent time, due date, whether a reply was generated, now)
# — never a fake animation. `delivered` is the terminal stage once a
# reply has actually been generated and stored.
DELIVERY_STAGES = (
    "posted", "collected", "in_transit", "out_for_delivery", "replying", "delivered",
)

TIERS: dict[str, dict] = {
    "free": {
        "max_active_characters": None,
        "daily_send_cap": 1,
        "reply_interval_days": 3,
        "expedite_per_month": 0,
        "can_choose_open": False,
        "all_characters_open": False,
    },
    "member": {
        "max_active_characters": None,
        "daily_send_cap": 2,
        "reply_interval_days": 1,
        "expedite_per_month": 1,
        "can_choose_open": True,
        "all_characters_open": False,
    },
    "premium": {
        "max_active_characters": None,
        "daily_send_cap": 3,
        "reply_interval_days": 1,
        "expedite_per_month": 2,
        "can_choose_open": True,
        "all_characters_open": True,
    },
}



def tier_for(plan: str) -> dict:
    return TIERS.get(plan, TIERS["free"])


FIRST_REPLY_DELAY_SECONDS = 30


def first_reply_delay_seconds() -> int:
    """First-letter delay; env override exists for tests/ops only.
    Production default is 30 seconds, so the account's first reply
    lands within about a minute including generation."""
    try:
        return max(0, int(os.environ.get(
            "PENPAL_FIRST_REPLY_DELAY_SECONDS",
            str(FIRST_REPLY_DELAY_SECONDS))))
    except ValueError:
        return FIRST_REPLY_DELAY_SECONDS


def reply_due_at(sent: datetime, plan: str, is_account_first: bool,
                 is_first_today: bool = False) -> datetime:
    """Account first: ~1 minute. Premium first letter of the day:
    +12 hours. Otherwise free +3 days, member/premium +1 day."""
    if sent.tzinfo is None:
        sent = sent.replace(tzinfo=timezone.utc)
    if is_account_first:
        return sent + timedelta(seconds=first_reply_delay_seconds())
    if plan == "premium" and is_first_today:
        return sent + timedelta(hours=12)
    return sent + timedelta(days=tier_for(plan)["reply_interval_days"])


def expected_reply_at(sent: datetime, plan: str, is_account_first: bool,
                      is_first_today: bool = False) -> datetime:
    """Expected reply moment — the same rule as reply_due_at, reused
    here so the API never invents a second schedule."""
    return reply_due_at(sent, plan, is_account_first, is_first_today)


def _parse_dt(value) -> datetime | None:
    """Parse a stored timestamp (SQLite 'YYYY-MM-DD HH:MM:SS', ISO with
    'T', or a plain date) into an aware UTC datetime. Naive values are
    treated as UTC, matching SQLite datetime('now')."""
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, date):
        dt = datetime(value.year, value.month, value.day)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
        if isinstance(dt, date) and not isinstance(dt, datetime):
            dt = datetime(dt.year, dt.month, dt.day)
    else:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _parse_date(value) -> date | None:
    dt = _parse_dt(value)
    return dt.date() if dt else None


def delivery_stage(sent_at, due_at, replied: bool, *, city: str = "",
                   name: str = "", now: datetime | None = None) -> tuple[str, str]:
    """Derive (stage, poetic Chinese text) for a user's sent letter.

    - replied: the reply was actually generated -> "delivered".
    - stages advance by elapsed fraction of the sent -> due interval
      (<0.20 posted, <0.40 collected, <0.65 in transit, <0.90 out
      for delivery, then replying), whether the interval is the
      first letter's ~1 minute or a multi-day cycle. Overdue and
      still unreplied stays at "replying" — the character is writing.
    `city` is the character's city (for the in-transit line) and `name`
    the character's name (for the replying line).
    """
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    if replied:
        return "delivered", "回信已送达，正在等你拆开，慢慢读。"
    sent_dt = _parse_dt(sent_at)
    due_dt = _parse_dt(due_at)
    if sent_dt is None or due_dt is None:
        return "posted", "你的信已投进邮箱，信封还带着你的温度，正在等邮差来取。"
    # Legacy date-only due values mean "due that day": read them as
    # the end of that day so the stage does not jump to replying at
    # midnight. New rows carry a full timestamp.
    if isinstance(due_at, str) and len(due_at.strip()) == 10:
        due_dt = due_dt + timedelta(days=1)
    total_seconds = (due_dt - sent_dt).total_seconds()
    elapsed = max(0.0, (now - sent_dt).total_seconds())
    progress = elapsed / total_seconds if total_seconds > 0 else 1.0
    if progress < 0.20:
        stage = "posted"
    elif progress < 0.40:
        stage = "collected"
    elif progress < 0.65:
        stage = "in_transit"
    elif progress < 0.90:
        stage = "out_for_delivery"
    else:
        stage = "replying"
    if stage == "posted":
        text = "你的信已投进邮箱，信封还带着你的温度，正在等邮差来取。"
    elif stage == "collected":
        text = "邮差已经收走了你的信，它正揣着你的心事，离开这条街。"
    elif stage == "in_transit":
        dest = f"赶往{city}" if city else "在路上"
        who = f"，去见{name}" if name else ""
        text = f"你的信正{dest}，穿过山川与灯火{who}。"
    elif stage == "out_for_delivery":
        who = f"{name}的" if name else ""
        text = f"你的信快到了，{who}信箱就在眼前，只差最后一段路。"
    else:  # replying
        who = name or "他"
        text = f"{who}已经读完了你的信，正在灯下，一字一句给你回信。"
    return stage, text


def delivery_stage_text_en(stage: str, *, city: str = "",
                           name: str = "") -> str:
    """English twin of the delivery_stage poetic line.

    `city` should be the character's English city (city_en); the
    client also builds this line locally from the stage code, so
    this field serves other/future clients.
    """
    if stage == "delivered":
        return ("The reply has arrived, waiting for you to open it "
                "and read slowly.")
    if stage == "collected":
        return ("The carrier has collected your letter; it is "
                "leaving this street, carrying your thoughts.")
    if stage == "in_transit":
        if city and name:
            return (f"Your letter is on its way to {city}, across "
                    f"mountains and city lights, to find {name}.")
        return ("Your letter is on its way, across mountains and "
                "city lights.")
    if stage == "out_for_delivery":
        if name:
            return (f"Your letter is almost there — {name}'s mailbox "
                    "is in sight, just the last stretch to go.")
        return ("Your letter is almost there — the mailbox is in "
                "sight, just the last stretch to go.")
    if stage == "replying":
        who = name or "Your pen pal"
        return (f"{who} has read your letter and is writing back "
                "by lamplight, word by word.")
    return ("Your letter is in the mailbox, still warm from your "
            "hand, waiting for the carrier.")
