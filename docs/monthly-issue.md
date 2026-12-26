# Monthly issue （月度征友启事）

One unified issue per month, same roster for everyone. The clock is
server-unified **Asia/Shanghai** (fixed UTC+8); the client clock never
decides current/grace/archive.

## Rules

- Each regular issue lists **10–12** pen pals; **Ari (AI01) is
  resident** in every issue.
- The first issue after this feature ships is the **inaugural issue**:
  the current month, whole ready cast (21), published automatically
  on first boot when no issue exists. Later months are created and
  published by the admin — the server never invents a roster.
- Anyone may write a **first letter** to a pen pal in the current
  issue, and for **7 days after it ends** （补寄期 / grace).
- **Republish （复刊）**: at most 3 issues per pen pal per calendar
  year, at least 2 issues between appearances (Ari exempt; the
  inaugural issue does not count as history, or it would block the
  whole cast from the next two issues).
- Contacts / access / tickets stay separate:
  - **Contact** = a letter actually written. Permanent, survives
    issue end and subscription downgrade.
  - **Access** = subscription tier. Premium reads past issues in
    full and may write to anyone in them; downgrading loses archive
    access (and reply speed), never contacts.
  - **Tickets** = existing `unlocks` rows. Points/invite redeems are
    permanent; member/premium choice re-locks after expiry unless
    communicated. Archive redeem uses exactly these existing paths
    (`POST /api/v1/unlocks/{id}/open`, points queue, referrals).
- Free/member browsing a past issue sees **名录卡** (avatar, name,
  city, occupation, motto) with detail locked — in the archive
  endpoint and in the character list/detail. Premium, communicated
  and redeemed pen pals see full detail.
- A pen pal who has **never been published** cannot be written to or
  redeemed early, premium included. Draft characters are invisible;
  retired characters keep contacts/tickets but listings no longer
  open them.
- Write gate is **server-enforced** in `POST /api/v1/letters`:
  current/grace listing, communicated, or unlocked — otherwise
  `403 character_not_in_current_issue`.

## API

- `GET /api/v1/issues/current` — current issue + full roster, plus
  the previous issue while in grace (`grace_issue`,
  `grace_characters`).
- `GET /api/v1/issues/archive` — past issues newest first;
  `access: "cards" | "full"` by tier, per-character `detail_locked`.
- Character list/detail gain `issue_status`
  (`current|grace|archive|unpublished`), `issue_key`,
  `is_new_in_issue`, `is_resident`, `communicated`, `can_write`,
  `detail_locked`, and `open_paths.archive_redeem`. Legacy
  `unlocked` keeps its exact old meaning (ticket/access), so old
  clients keep working; new clients gate writing on `can_write`.

## Admin

`/admin` → 人物与内容：

- **月度征友启事**: create a draft (issue key `YYYY-MM`, window must
  be month 1st → next month 1st Asia/Shanghai, roster ids, optional
  new-in-issue ids), **校验** (full problem list at once), publish,
  delete draft. Published rosters/windows are immutable history.
  Publish validation: 10–12, Ari present, no overlap, republish
  gap/year cap, every character `ready` with bilingual fields and
  `photo_status=ready`. Region crowding / gender imbalance are
  warnings, not blockers.
- **新增人物**: creates a draft character (bilingual dossier fields);
  mark `ready` in the character list once the dossier is final and
  photos are ready, then it can be listed. Photo files still ship
  with the image/data volume — `photo_status` is the gate, there is
  no upload endpoint in this MVP.
- API: `GET/POST /api/v1/admin/issues`,
  `PUT/DELETE /api/v1/admin/issues/{id}`,
  `POST /api/v1/admin/issues/{id}/validate|publish`,
  `POST /api/v1/admin/characters`,
  `PUT /api/v1/admin/characters/{id}`.

## Known limits (MVP)

- Points queue still covers the original 15 in fixed order; a new
  admin character is redeemable by member choice / premium (and by
  being listed), not by points.
- No archive翻阅 UI in the App yet — DTOs, endpoints, status stamps
  （本期刊登/补寄期/已通信/往期） and the `can_write` gate are in;
  the archive browsing page is a follow-up.
- No 本期预告 / 纪念册 / conversion dashboard yet.
