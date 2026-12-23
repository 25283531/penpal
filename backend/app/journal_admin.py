"""Journal review-flow service (Batch 6, 定稿 §8.4).

The one place allowed to touch both the public journal objects
(app/journal.py) and the Private Vault (app/journal_vault.py) in a
single operator action: creating an event bundle (public text +
optional private truth + optional behavior state) and moving it
through draft -> approved / rejected / revoked.

Hard rules enforced here on top of each DAO's own checks:
- A bundle carrying private truth may not carry a GLOBAL behavior
  state: the private side can never derive global behavior
  (定稿 §8.2). Its behavior, if any, is a private_guard bound to
  one scope owner, unauthorized until the reviewer explicitly
  authorizes it on approval.
- No user-memory input keys anywhere in the bundle (§8.6).
- Ari bundles are refused by both DAOs.
- Plaintext private truth goes straight into the encrypted vault
  and is never returned, logged, or copied into audit notes.
"""
from . import journal, journal_vault


def create_event_bundle(payload: dict) -> dict:
    journal.reject_forbidden_inputs(
        payload, allow=frozenset({"private_truth", "behavior"}))
    behavior = payload.get("behavior") or None
    if behavior:
        journal.reject_forbidden_inputs(behavior)
    private_truth = payload.get("private_truth") or None
    if private_truth and behavior and \
            (behavior.get("scope") or "global") == "global":
        raise journal.JournalError(
            "an event with private truth cannot carry a global "
            "behavior state; use a private_guard bound to one user")
    from . import database
    public_payload = {k: v for k, v in payload.items()
                      if k not in ("private_truth", "behavior")}
    with database.connect() as conn:
        event = journal.create_public_event(public_payload, conn=conn)
        behavior_row = None
        if behavior:
            behavior_payload = dict(behavior)
            behavior_payload.setdefault("character_id",
                                        event["character_id"])
            behavior_payload["event_id"] = event["event_id"]
            # Behavior interval defaults to the event interval.
            behavior_payload.setdefault("starts_at", event["starts_at"])
            if event.get("ends_at"):
                behavior_payload.setdefault("ends_at", event["ends_at"])
            if behavior_payload.get("scope") == "private_guard":
                behavior_payload.setdefault("source", "vault_review")
            behavior_row = journal.create_behavior_state(
                behavior_payload, conn=conn)
        vault_meta = {"exists": False}
        if private_truth:
            journal_vault.upsert_private_truth(
                event["event_id"], event["character_id"],
                private_truth, conn=conn)
        conn.commit()
    if private_truth:
        vault_meta = journal_vault.vault_metadata(event["event_id"])
    return {"event": event, "behavior": behavior_row,
            "vault": vault_meta}


def transition_event(event_id: str, status: str,
                     approved_by: str | None = None,
                     authorize_private_guard: bool = False) -> dict:
    from . import database
    with database.connect() as conn:
        event = journal.set_event_status(
            event_id, status, approved_by=approved_by,
            authorize_private_guard=authorize_private_guard, conn=conn)
        if status in ("revoked", "rejected"):
            # Terminal states: vault row is revoked (the guard
            # still checks revoked rows — rejecting/revoking an
            # event never makes its secret public).
            journal_vault.set_vault_status(event_id, "revoked",
                                           conn=conn)
        elif status == "approved":
            journal_vault.set_vault_status(event_id, "active",
                                           conn=conn)
        conn.commit()
    return {"event": event,
            "behavior": journal.list_behavior_states(event_id=event_id),
            "vault": journal_vault.vault_metadata(event_id)}


def list_events(character_id: str | None = None,
                status: str | None = None,
                limit: int = 200) -> list[dict]:
    events = journal.list_public_events(character_id=character_id,
                                        status=status, limit=limit)
    vault_map = journal_vault.vault_metadata_map(
        [e["event_id"] for e in events])
    out = []
    for event in events:
        out.append({
            "event": event,
            "behavior": journal.list_behavior_states(
                event_id=event["event_id"]),
            # Existence/version only — plaintext never leaves vault.
            "vault": vault_map.get(event["event_id"],
                                   {"exists": False}),
        })
    return out
