"""Post-generation private-leak guard (Batch 6, 定稿 §8).

Deliberately separate from reply-context assembly: assembly
(app/context.py + app/journal.py) has no vault access at all, so
private material cannot enter a prompt. This module is the second
line of defense — it checks the GENERATED reply against the
character's private truths and blocks sending on a hit (the caller
in app/llm.py routes a hit into the existing revision / reject
path, with a generic correction that never quotes the private
material back into the prompt).

Deterministic fragment check only: a long verbatim fragment of a
private truth appearing in the reply. It cannot catch a paraphrase
that reveals the secret's theme without quoting it — that remains
a semantic-review / Release Gate probe concern, stated honestly
in docs/memory-batch6.md. Operators must keep public/disclosed
text free of long fragments shared with the private truth, or
legitimate public mentions will trip this guard (fail-safe side).
"""
import re

from . import journal_vault

# Minimum verbatim fragment length (normalized characters) that
# counts as a leak. Short enough to catch a quoted clause, long
# enough that ordinary shared words do not trip it.
FRAGMENT_LEN = 16
# Step 1: every 16-char window offset must be checked — a step
# > 1 misses a verbatim fragment starting at offset 1/2/3
# (review P1-1). Cost is trivial at reply length.
_STEP = 1


class JournalGuardUnavailable(Exception):
    """The guard could not run (e.g. undecryptable vault row).
    Callers must fail closed: do not send the unchecked reply."""


def _normalize(text: str) -> str:
    return re.sub(r"[\s\W_]+", "", (text or "").lower(),
                  flags=re.UNICODE)


def text_leaks_private(reply_text: str,
                       private_texts: list[str]) -> bool:
    reply_norm = _normalize(reply_text)
    if not reply_norm:
        return False
    for private in private_texts:
        private_norm = _normalize(private)
        if len(private_norm) < FRAGMENT_LEN:
            # A very short secret: only a full verbatim match counts.
            if private_norm and private_norm in reply_norm:
                return True
            continue
        for i in range(0, len(private_norm) - FRAGMENT_LEN + 1, _STEP):
            if private_norm[i:i + FRAGMENT_LEN] in reply_norm:
                return True
        # Tail window (the step may skip the final alignment).
        if private_norm[-FRAGMENT_LEN:] in reply_norm:
            return True
    return False


def reply_leaks_private(character_id: str, reply_text: str) -> bool:
    """True when the generated reply contains a long fragment of
    any of this character's private truths. Raises
    JournalGuardUnavailable when the vault cannot be read."""
    if not character_id or not reply_text:
        return False
    try:
        private_texts = journal_vault.private_truths_for_guard(
            character_id)
    except journal_vault.VaultError as e:
        raise JournalGuardUnavailable(str(e)) from e
    if not private_texts:
        return False
    return text_leaks_private(reply_text, private_texts)
