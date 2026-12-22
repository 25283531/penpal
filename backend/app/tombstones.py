"""Deletion tombstones with an independent fault domain (Batch 2).

Design source: Slowfriend 记忆性格演化架构设计定稿 §2.5 (v7.3) plus
the two reviewers' implementation assertions:

- A deletion is only *committed* (an irreversible promise) when the
  independent fault domain has durably confirmed it. The local
  checkpoint is a mirror/cache of the independent checkpoint and
  NEVER advances first (local mirror <= independent checkpoint is
  an invariant; a mirror ahead of it is a hard block).
- Commit is a manifest publish: first persist the tombstone record
  and the sequence high-water mark in the independent domain, then
  atomically publish the commit manifest/checkpoint that covers
  them (single-object PUT for object storage, temp-file + fsync +
  rename + directory fsync for a local directory). The manifest
  publish is the commit point.
- Sequence numbers are formally allocated only after the reserved
  high-water mark is confirmed in BOTH the independent domain and
  locally. A reserved-but-unused number (crash after reservation)
  is a waste number: recovery fills it with a signed ``abort``
  tombstone before the checkpoint may pass it. Numbers are never
  reused.
- Startup recovery replays tombstones up to the independent
  checkpoint before the service serves traffic (database.init_db
  calls :func:`recover`); the four recovery branches are:

  1. local/independent records beyond the checkpoint, contiguous
     and valid -> uncommitted intent: continue syncing to the
     independent domain, publish the manifest, then erase.
  2. a committed sequence (<= checkpoint) has no tombstone, or the
     local mirror is ahead of the independent checkpoint -> hard
     block (manual recovery).
  3. a gap at/below the checkpoint, an HMAC failure on a complete
     record, or an unrecognisable record -> hard block. (A gap
     above the checkpoint that the high-water mark explains as a
     waste number is abort-filled, then branch 1 continues.)
  4. an incomplete record at EOF (truncated JSON / missing HMAC)
     whose sequence is > independent checkpoint (i.e. it was
     never committed and success was never returned for it) ->
     safe truncation, then branches 1-3 continue. The truncation
     condition is ``seq > independent_checkpoint`` — NOT
     ``seq > high_watermark``: a reserved sequence above the
     high-water comparison would still be uncommitted, and a
     sequence at/below the checkpoint must never be truncated.

- Every record carries ``key_version`` and an HMAC over its
  canonical form; old records verify with their own key version
  (rotation via PENPAL_TOMBSTONE_HMAC_KEYS_JSON). A missing key is
  a hard block, never a skip.

Independent fault domain, option (a) from the design: an
S3-compatible object-storage interface (configurable endpoint,
bucket, prefix, credentials from env — never logged). When no
object endpoint is configured the store degrades to a local
independent *directory* (PENPAL_TOMBSTONE_INDEPENDENT_DIR, default
``DATA_DIR/tombstone-independent``). Honest fault-model limit: if
that directory is on the same volume as the main database it is
NOT an independent fault domain — it protects against main-DB
rollback/restore resurrecting deleted rows, but not against loss
of the whole volume. Deletion promises must be worded accordingly
(docs/memory-batch2.md); this module never pretends otherwise.
``independent_is_remote()`` reports which mode is active.

Records contain zero plaintext / zero PII: deletion_id, target
type/id, device_id, character_id, sequence_no, deleted_at,
key_version, HMAC. (device_id is the opaque account-scoped id the
main DB already keys on; it is required to scope replay.)
"""
import fcntl
import hashlib
import hmac
import json
import logging
import os
import re
import threading
import urllib.error
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path

from .config import settings

LOCAL_TOMBSTONES = "memory_tombstones.jsonl"
LOCAL_CHECKPOINT = "memory_tombstone_checkpoint.json"
LOCAL_HIGHWATER = "memory_tombstone_highwater.json"
LOCK_FILENAME = ".memory_tombstones.lock"
HMAC_KEY_FILENAME = ".tombstone-hmac.key"
MANIFEST_NAME = "commit-manifest.json"
HIGHWATER_NAME = "highwater.json"
TOMBSTONES_NAME = "memory_tombstones.jsonl"

_RECORD_FIELDS = (
    "deletion_id", "target_type", "target_id", "memory_id",
    "device_id", "character_id", "sequence_no", "deleted_at",
    "kind", "key_version",
)

_lock = threading.RLock()
logger = logging.getLogger(__name__)

# Fail-closed latch: set when a committed tombstone's erase
# failed AND isolating its target also failed, so the target may
# still be usable despite a committed deletion. While set, the
# API layer refuses normal traffic (see main.py middleware);
# only a later full replay in which every committed record is
# erased (or isolated) clears it. Never silently swallowed.
_fail_closed_reason: str | None = None


def fail_closed_reason() -> str | None:
    return _fail_closed_reason


def _set_fail_closed(reason: str) -> None:
    global _fail_closed_reason
    _fail_closed_reason = reason
    logger.error("tombstone fail-closed latched: %s", reason)


def _clear_fail_closed() -> None:
    global _fail_closed_reason
    if _fail_closed_reason is not None:
        logger.warning("tombstone fail-closed cleared: %s",
                       _fail_closed_reason)
    _fail_closed_reason = None


class TombstoneError(RuntimeError):
    """Base class for tombstone protocol failures."""


class DeletionNotCommitted(TombstoneError):
    """The independent domain did not confirm; the deletion stays
    an uncommitted intent (pending, target isolated) and success
    must NOT be reported to the user."""


class TombstoneEraseFailed(TombstoneError):
    """Committed tombstone(s) could not be erased from the main
    DB, but every failed target WAS isolated. Deletion is not
    complete; retry/recovery settles it. Distinct from
    DeletionNotCommitted (manifest not yet published)."""


class TombstoneIsolationFailed(TombstoneError):
    """A committed tombstone's erase failed AND isolating the
    target failed too: the target may still be usable. The
    fail-closed latch is set; the service must refuse normal
    traffic until a replay confirms every committed record is
    erased or isolated."""


class TombstoneHardBlock(TombstoneError):
    """Recovery cannot prove all committed deletions are present
    and valid. Fail closed: do not serve traffic, manual recovery."""


class SimulatedCrash(TombstoneError):
    """Raised by test fault hooks to simulate a crash mid-protocol."""


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# ---- paths / configuration (read at call time) ----

def local_dir() -> Path:
    override = os.environ.get("PENPAL_TOMBSTONE_DIR", "").strip()
    return Path(override) if override else Path(settings.DATA_DIR)


def independent_dir() -> Path:
    override = os.environ.get(
        "PENPAL_TOMBSTONE_INDEPENDENT_DIR", "").strip()
    if override:
        return Path(override)
    return Path(settings.DATA_DIR) / "tombstone-independent"


def _object_config() -> dict | None:
    endpoint = os.environ.get(
        "PENPAL_TOMBSTONE_OBJECT_ENDPOINT", "").strip().rstrip("/")
    bucket = os.environ.get(
        "PENPAL_TOMBSTONE_OBJECT_BUCKET", "").strip()
    if not endpoint or not bucket:
        return None
    return {
        "endpoint": endpoint,
        "bucket": bucket,
        "prefix": os.environ.get(
            "PENPAL_TOMBSTONE_OBJECT_PREFIX",
            "slowfriend-tombstones").strip().strip("/"),
        "access_key": os.environ.get(
            "PENPAL_TOMBSTONE_OBJECT_ACCESS_KEY", ""),
        "secret_key": os.environ.get(
            "PENPAL_TOMBSTONE_OBJECT_SECRET_KEY", ""),
        "region": os.environ.get(
            "PENPAL_TOMBSTONE_OBJECT_REGION", "us-east-1"),
    }


def independent_is_remote() -> bool:
    """True only when a real object-storage endpoint is configured.
    The local-directory fallback must not be described as an
    independent fault domain when it shares the main volume."""
    return _object_config() is not None


# ---- HMAC keys ----

def _hmac_keys() -> dict[int, bytes]:
    keys: dict[int, bytes] = {}
    raw_json = os.environ.get("PENPAL_TOMBSTONE_HMAC_KEYS_JSON", "")
    if raw_json.strip():
        try:
            parsed = json.loads(raw_json)
            for version, value in parsed.items():
                keys[int(version)] = str(value).encode("utf-8")
        except (ValueError, TypeError, AttributeError) as exc:
            raise TombstoneHardBlock(
                "PENPAL_TOMBSTONE_HMAC_KEYS_JSON is not a valid "
                "{version: key} object") from exc
    env_key = os.environ.get("PENPAL_TOMBSTONE_HMAC_KEY", "")
    if env_key:
        version = int(os.environ.get(
            "PENPAL_TOMBSTONE_HMAC_KEY_VERSION", "1"))
        keys[version] = env_key.encode("utf-8")
    if keys:
        return keys
    # Default: a standalone 0600 key file next to (not inside) the
    # DB, same pattern as the Fernet key. Losing it makes existing
    # tombstones unverifiable -> hard block on recovery, by design.
    path = Path(settings.DATA_DIR) / HMAC_KEY_FILENAME
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and path.read_bytes().strip():
        return {1: path.read_bytes().strip()}
    import secrets as _secrets
    key = _secrets.token_hex(32).encode("ascii")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, key)
    finally:
        os.close(fd)
    os.chmod(path, 0o600)
    return {1: key}


def _current_key_version(keys: dict[int, bytes]) -> int:
    return max(keys)


def _sign(record: dict, keys: dict[int, bytes]) -> dict:
    version = int(record["key_version"])
    key = keys.get(version)
    if key is None:
        raise TombstoneHardBlock(
            f"no HMAC key for key_version {version}; tombstones "
            "cannot be verified (manual recovery)")
    canonical = json.dumps(
        {f: record.get(f) for f in _RECORD_FIELDS},
        ensure_ascii=False, sort_keys=True,
        separators=(",", ":")).encode("utf-8")
    record = dict(record)
    record["hmac"] = hmac.new(key, canonical, hashlib.sha256).hexdigest()
    return record


def _verify(record: dict, keys: dict[int, bytes]) -> bool:
    version = record.get("key_version")
    if not isinstance(version, int) or version not in keys:
        raise TombstoneHardBlock(
            f"tombstone sequence {record.get('sequence_no')} has "
            f"key_version {version!r} with no available key; "
            "cannot verify (manual recovery)")
    expected = _sign(
        {f: record.get(f) for f in _RECORD_FIELDS}, keys)["hmac"]
    return hmac.compare_digest(str(record.get("hmac") or ""), expected)


# ---- durable file helpers ----

def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _atomic_write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp-{uuid.uuid4().hex}")
    data = json.dumps(payload, ensure_ascii=False,
                      sort_keys=True).encode("utf-8")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(fd, data)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, path)
    _fsync_dir(path.parent)


def _read_json_file(path: Path) -> dict | None:
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return None
    try:
        value = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise TombstoneHardBlock(
            f"{path.name} is corrupt (not JSON); manual recovery"
        ) from exc
    if not isinstance(value, dict):
        raise TombstoneHardBlock(f"{path.name} is corrupt; manual recovery")
    return value


def _append_record(path: Path, record: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    line = (json.dumps(record, ensure_ascii=False, sort_keys=True)
            + "\n").encode("utf-8")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.write(fd, line)
        os.fsync(fd)
    finally:
        os.close(fd)
    _fsync_dir(path.parent)


class _FileLock:
    """Cross-process lock (single-host deployment). Held for the
    whole allocate->commit sequence so sequence numbers are never
    allocated concurrently."""

    def __init__(self):
        self._fd = None

    def __enter__(self):
        directory = local_dir()
        directory.mkdir(parents=True, exist_ok=True)
        self._fd = os.open(directory / LOCK_FILENAME,
                           os.O_WRONLY | os.O_CREAT, 0o600)
        fcntl.flock(self._fd, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        if self._fd is not None:
            fcntl.flock(self._fd, fcntl.LOCK_UN)
            os.close(self._fd)
            self._fd = None
        return False


# ---- independent store: local directory or S3-compatible objects ----

class LocalIndependentStore:
    """Independent-directory store. Manifest publish is an atomic
    rename; tombstone/high-water writes fsync before it. See the
    module docstring for the honest fault-model limit."""

    remote = False

    def __init__(self, directory: Path | None = None):
        self.dir = directory or independent_dir()

    def read_highwater(self) -> int:
        payload = _read_json_file(self.dir / HIGHWATER_NAME)
        return int(payload.get("high_water") or 0) if payload else 0

    def write_highwater(self, high_water: int) -> None:
        if high_water > self.read_highwater():
            _atomic_write_json(self.dir / HIGHWATER_NAME,
                               {"high_water": int(high_water),
                                "updated_at": _now_iso()})

    def read_records(self) -> tuple[list[dict], dict | None]:
        records, partial = _parse_jsonl(self.dir / TOMBSTONES_NAME)
        return records, partial

    def append_record(self, record: dict) -> None:
        existing, _ = self.read_records()
        if any(r["sequence_no"] == record["sequence_no"]
               for r in existing):
            return
        _append_record(self.dir / TOMBSTONES_NAME, record)

    def truncate_partial(self, good_bytes: int) -> None:
        _truncate_file(self.dir / TOMBSTONES_NAME, good_bytes)

    def read_manifest(self) -> dict | None:
        return _read_json_file(self.dir / MANIFEST_NAME)

    def publish_manifest(self, manifest: dict) -> None:
        _atomic_write_json(self.dir / MANIFEST_NAME, manifest)


class ObjectIndependentStore:
    """S3-compatible object store (stdlib SigV4, no new dependency).

    Layout under ``<prefix>/``: ``highwater.json``,
    ``tombstones/<seq>.json`` (one immutable object per record,
    persisted BEFORE the manifest), and ``commit-manifest.json``
    whose single-object PUT is the atomic commit point."""

    remote = True

    def __init__(self, config: dict):
        self.cfg = config

    def _key(self, name: str) -> str:
        prefix = self.cfg["prefix"]
        return f"{prefix}/{name}" if prefix else name

    @staticmethod
    def _canonical_query(query) -> str:
        """SigV4 canonical query string: parameters sorted by
        name (then value), each name/value URI-encoded with
        quote(safe='') — space is %20, never the '+' that
        urlencode/quote_plus would produce, and '/' inside a
        prefix/token is %2F. The exact same string goes on the
        wire and into the canonical request."""
        if not query:
            return ""
        pairs = (list(query.items()) if isinstance(query, dict)
                 else urllib.parse.parse_qsl(
                     query, keep_blank_values=True))
        encoded = sorted(
            (urllib.parse.quote(str(k), safe=""),
             urllib.parse.quote(str(v), safe=""))
            for k, v in pairs)
        return "&".join(f"{k}={v}" for k, v in encoded)

    def _request(self, method: str, key: str,
                 body: bytes | None = None,
                 query="") -> tuple[int, bytes]:
        cfg = self.cfg
        query = self._canonical_query(query)
        host = urllib.parse.urlparse(cfg["endpoint"]).netloc
        path = "/" + cfg["bucket"] + "/" + urllib.parse.quote(key)
        url = cfg["endpoint"] + path + (("?" + query) if query else "")
        payload = body or b""
        payload_hash = hashlib.sha256(payload).hexdigest()
        now = datetime.now(timezone.utc)
        amz_date = now.strftime("%Y%m%dT%H%M%SZ")
        date_stamp = now.strftime("%Y%m%d")
        headers = {
            "host": host,
            "x-amz-content-sha256": payload_hash,
            "x-amz-date": amz_date,
        }
        signed = ";".join(sorted(headers))
        canonical_headers = "".join(
            f"{k}:{headers[k]}\n" for k in sorted(headers))
        canonical = "\n".join([
            method, path, query, canonical_headers, signed,
            payload_hash])
        scope = f"{date_stamp}/{cfg['region']}/s3/aws4_request"
        to_sign = "\n".join([
            "AWS4-HMAC-SHA256", amz_date, scope,
            hashlib.sha256(canonical.encode()).hexdigest()])

        def _hmac(key: bytes, msg: str) -> bytes:
            return hmac.new(key, msg.encode(), hashlib.sha256).digest()

        k_date = _hmac(("AWS4" + cfg["secret_key"]).encode(), date_stamp)
        k_region = _hmac(k_date, cfg["region"])
        k_service = _hmac(k_region, "s3")
        k_signing = _hmac(k_service, "aws4_request")
        signature = hmac.new(k_signing, to_sign.encode(),
                             hashlib.sha256).hexdigest()
        headers["Authorization"] = (
            f"AWS4-HMAC-SHA256 Credential={cfg['access_key']}/{scope}, "
            f"SignedHeaders={signed}, Signature={signature}")
        if body is not None:
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(
            url, data=body, method=method, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=15) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read()
        except (urllib.error.URLError, OSError) as exc:
            raise DeletionNotCommitted(
                f"independent object store unreachable "
                f"({type(exc).__name__}); deletion not committed"
            ) from exc

    def _get_json(self, name: str) -> dict | None:
        status, body = self._request("GET", self._key(name))
        if status == 404:
            return None
        if status != 200:
            raise DeletionNotCommitted(
                f"independent object store GET {name} -> {status}; "
                "deletion not committed")
        try:
            value = json.loads(body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise TombstoneHardBlock(
                f"independent object {name} is corrupt; manual "
                "recovery") from exc
        if not isinstance(value, dict):
            # A list/scalar where a record/manifest/high-water
            # object belongs is corruption, not absence: treating
            # it as None would mask a lost committed tombstone.
            raise TombstoneHardBlock(
                f"independent object {name} is not a JSON object; "
                "manual recovery")
        return value

    def _put_json(self, name: str, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False,
                          sort_keys=True).encode("utf-8")
        status, _ = self._request("PUT", self._key(name), body)
        if status not in (200, 201, 204):
            raise DeletionNotCommitted(
                f"independent object store PUT {name} -> {status}; "
                "deletion not committed")

    def read_highwater(self) -> int:
        payload = self._get_json(HIGHWATER_NAME)
        return int(payload.get("high_water") or 0) if payload else 0

    def write_highwater(self, high_water: int) -> None:
        if high_water > self.read_highwater():
            self._put_json(HIGHWATER_NAME,
                           {"high_water": int(high_water),
                            "updated_at": _now_iso()})

    def read_records(self) -> tuple[list[dict], dict | None]:
        # List tombstone objects (ListObjectsV2, following
        # IsTruncated/NextContinuationToken pagination — a
        # truncated first page must never hide committed
        # tombstones), then GET each. A record object is
        # immutable once PUT; there is no EOF-partial state, so
        # the partial slot is always None here.
        prefix = self._key("tombstones/")
        keys: list[str] = []
        continuation = None
        while True:
            query = {"list-type": "2", "prefix": prefix}
            if continuation:
                query["continuation-token"] = continuation
            # ListObjectsV2 is a bucket-level GET: key is empty.
            status, body = self._list_bucket(query)
            if status == 404:
                return [], None
            if status != 200:
                raise DeletionNotCommitted(
                    f"independent object store LIST -> {status}; "
                    "deletion not committed")
            try:
                root = ET.fromstring(body)
            except ET.ParseError as exc:
                raise TombstoneHardBlock(
                    "independent object store LIST response is not "
                    "valid XML; manual recovery") from exc
            truncated = False
            next_token = None
            for elem in root.iter():
                tag = elem.tag.rsplit("}", 1)[-1]
                if tag == "Key" and elem.text:
                    keys.append(elem.text)
                elif tag == "IsTruncated":
                    truncated = (elem.text or "").strip().lower() \
                        == "true"
                elif tag == "NextContinuationToken":
                    next_token = elem.text
            if not truncated:
                break
            if not next_token or next_token == continuation:
                raise TombstoneHardBlock(
                    "independent object store LIST is truncated "
                    "without a usable NextContinuationToken; "
                    "manual recovery")
            continuation = next_token
        records = []
        for key in sorted(set(keys)):
            name = key[len(self._key("")):] \
                if key.startswith(self._key("")) else key
            payload = self._get_json(name)
            if payload is not None:
                records.append(payload)
        return records, None

    def _list_bucket(self, query: str) -> tuple[int, bytes]:
        # Reuse _request with an empty key: path becomes
        # /<bucket>/ which S3 accepts for ListObjectsV2.
        return self._request("GET", "", query=query)

    def append_record(self, record: dict) -> None:
        name = f"tombstones/{int(record['sequence_no']):012d}.json"
        existing = self._get_json(name)
        if existing is not None:
            if existing.get("deletion_id") != record.get("deletion_id"):
                raise TombstoneHardBlock(
                    f"independent tombstone object for sequence "
                    f"{record['sequence_no']} already exists with a "
                    "different deletion_id; manual recovery")
            return
        self._put_json(name, record)

    def truncate_partial(self, good_bytes: int) -> None:
        # Object records have no partial-EOF state.
        return None

    def read_manifest(self) -> dict | None:
        return self._get_json(MANIFEST_NAME)

    def publish_manifest(self, manifest: dict) -> None:
        self._put_json(MANIFEST_NAME, manifest)


def independent_store():
    config = _object_config()
    if config is not None:
        return ObjectIndependentStore(config)
    return LocalIndependentStore()


# ---- jsonl parsing with EOF-partial detection ----

_SEQ_RE = re.compile(r'"sequence_no"\s*:\s*(\d+)')


def _parse_jsonl(path: Path) -> tuple[list[dict], dict | None]:
    """Return (complete records, partial-tail info or None).

    A partial tail is a final line that is not a complete record
    (truncated JSON, or JSON missing required fields/HMAC). Its
    sequence is extracted when possible so recovery can apply the
    ``seq > independent_checkpoint`` truncation rule; an
    unextractable sequence is reported as None (hard block: it
    cannot be proven uncommitted). A corrupt line anywhere else is
    a hard block immediately."""
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return [], None
    if not raw:
        return [], None
    lines = raw.split(b"\n")
    records: list[dict] = []
    offset = 0
    for index, line in enumerate(lines):
        is_last = index == len(lines) - 1
        if not line.strip():
            offset += len(line) + 1
            continue
        try:
            value = json.loads(line.decode("utf-8"))
            complete = isinstance(value, dict) and all(
                field in value for field in (*_RECORD_FIELDS, "hmac"))
        except (ValueError, UnicodeDecodeError):
            value, complete = None, False
        if not complete:
            if is_last or all(not rest.strip()
                              for rest in lines[index + 1:]):
                match = _SEQ_RE.search(line.decode("utf-8", "replace"))
                return records, {
                    "sequence_no": int(match.group(1)) if match else None,
                    "good_bytes": offset,
                    "path": str(path),
                }
            raise TombstoneHardBlock(
                f"{path.name} has a corrupt record before EOF; "
                "manual recovery")
        records.append(value)
        offset += len(line) + 1
    return records, None


def _truncate_file(path: Path, good_bytes: int) -> None:
    fd = os.open(path, os.O_WRONLY)
    try:
        os.ftruncate(fd, good_bytes)
        os.fsync(fd)
    finally:
        os.close(fd)
    _fsync_dir(path.parent)


# ---- state loading / validation ----

def _local_highwater() -> int:
    payload = _read_json_file(local_dir() / LOCAL_HIGHWATER)
    return int(payload.get("high_water") or 0) if payload else 0


def _local_checkpoint() -> int:
    payload = _read_json_file(local_dir() / LOCAL_CHECKPOINT)
    return int(payload.get("checkpoint") or 0) if payload else 0


def _write_local_highwater(value: int) -> None:
    if value > _local_highwater():
        _atomic_write_json(local_dir() / LOCAL_HIGHWATER,
                           {"high_water": int(value),
                            "updated_at": _now_iso()})


def _write_local_checkpoint(value: int) -> None:
    _atomic_write_json(local_dir() / LOCAL_CHECKPOINT,
                       {"checkpoint": int(value),
                        "updated_at": _now_iso()})


def _merge_records(local: list[dict], independent: list[dict],
                   keys: dict[int, bytes]) -> dict[int, dict]:
    merged: dict[int, dict] = {}
    for record in [*independent, *local]:
        seq = record.get("sequence_no")
        if not isinstance(seq, int) or seq <= 0:
            raise TombstoneHardBlock(
                "tombstone with invalid sequence_no; manual recovery")
        if not _verify(record, keys):
            raise TombstoneHardBlock(
                f"tombstone sequence {seq} HMAC verification "
                "failed; manual recovery")
        prior = merged.get(seq)
        if prior is not None and (
                prior.get("deletion_id") != record.get("deletion_id")
                or prior.get("kind") != record.get("kind")):
            raise TombstoneHardBlock(
                f"conflicting tombstones for sequence {seq}; "
                "manual recovery")
        merged[seq] = record
    return merged


def _load_state(store) -> dict:
    """Load + validate both sides. Raises TombstoneHardBlock for
    branch 2/3 conditions that need no writes to diagnose; EOF
    partials are returned for the caller to truncate under the
    seq > independent_checkpoint rule."""
    keys = _hmac_keys()
    manifest = store.read_manifest()
    checkpoint = int((manifest or {}).get("checkpoint") or 0)
    independent_highwater = store.read_highwater()
    independent_records, independent_partial = store.read_records()
    local_records, local_partial = _parse_jsonl(
        local_dir() / LOCAL_TOMBSTONES)
    merged = _merge_records(local_records, independent_records, keys)
    local_mirror = _local_checkpoint()
    if local_mirror > checkpoint:
        raise TombstoneHardBlock(
            f"local checkpoint mirror ({local_mirror}) is ahead of "
            f"the independent checkpoint ({checkpoint}): the local "
            "mirror must never lead; manual recovery")
    for seq in range(1, checkpoint + 1):
        if seq not in merged:
            raise TombstoneHardBlock(
                f"committed tombstone sequence {seq} is missing "
                f"(independent checkpoint {checkpoint}); manual "
                "recovery")
    # Verify the independent domain ON ITS OWN (dual-review):
    # a committed sequence present only locally means the
    # independent copy was lost and the local file was masking
    # it. That is repairable from the HMAC-valid local record
    # (re-append + manifest republish in _fill_waste_and_
    # continue); it is never silently accepted as-is. The
    # mirror-image local loss is repaired the same way.
    independent_seqs = {r["sequence_no"]
                        for r in independent_records}
    local_seqs = {r["sequence_no"] for r in local_records}
    independent_missing_committed = [
        seq for seq in range(1, checkpoint + 1)
        if seq not in independent_seqs]
    local_missing_committed = [
        seq for seq in range(1, checkpoint + 1)
        if seq not in local_seqs]
    return {
        "keys": keys,
        "manifest": manifest,
        "checkpoint": checkpoint,
        "independent_highwater": independent_highwater,
        "local_highwater": _local_highwater(),
        "local_mirror": local_mirror,
        "records": merged,
        "local_records": local_records,
        "independent_records": independent_records,
        "local_partial": local_partial,
        "independent_partial": independent_partial,
        "independent_missing_committed":
            independent_missing_committed,
        "local_missing_committed": local_missing_committed,
    }


def _handle_partials(state: dict, store) -> None:
    """Branch 4: truncate an EOF-partial record only when its
    sequence is provably uncommitted (seq > independent
    checkpoint). Anything else is a hard block."""
    checkpoint = state["checkpoint"]
    for label, partial in (("local", state["local_partial"]),
                           ("independent",
                            state["independent_partial"])):
        if not partial:
            continue
        seq = partial.get("sequence_no")
        if seq is None or seq <= checkpoint:
            raise TombstoneHardBlock(
                f"{label} tombstone file has an incomplete EOF "
                f"record (sequence {seq!r}) that cannot be proven "
                f"uncommitted against independent checkpoint "
                f"{checkpoint}; manual recovery")
        if label == "local":
            _truncate_file(local_dir() / LOCAL_TOMBSTONES,
                           partial["good_bytes"])
        else:
            store.truncate_partial(partial["good_bytes"])


def _manifest_payload(checkpoint: int, high_water: int,
                      records: dict[int, dict]) -> dict:
    return {
        "manifest_version": 1,
        "checkpoint": int(checkpoint),
        "high_water": int(high_water),
        "tombstone_sequences": sorted(
            seq for seq in records if seq <= checkpoint),
        "updated_at": _now_iso(),
    }


def _abort_record(seq: int, keys: dict[int, bytes]) -> dict:
    return _sign({
        "deletion_id": f"abort-{seq}-{uuid.uuid4().hex}",
        "target_type": None, "target_id": None, "memory_id": None,
        "device_id": None, "character_id": None,
        "sequence_no": int(seq), "deleted_at": _now_iso(),
        "kind": "abort",
        "key_version": _current_key_version(keys),
    }, keys)


def _fill_waste_and_continue(state: dict, store, erase,
                             fault_hook=None, isolate=None) -> dict:
    """Abort-fill waste numbers, continue uncommitted intents to a
    commit, publish the manifest, mirror the checkpoint, and erase
    every committed target. Shared by recovery (branch 1/3-waste)
    and by delete() after its own intent is written.

    ``erase(record)`` must be idempotent. Returns the new state
    summary. Raises DeletionNotCommitted when the independent
    domain cannot confirm (intents stay pending).

    Erase runs only for records the manifest already covers
    (committed, irreversible). EVERY committed delete record is
    attempted: one record's erase failure must not skip later
    committed records (e.g. an account tombstone behind a failing
    memory record). Each record whose erase fails is isolated via
    ``isolate(record)`` before the failure propagates — a
    committed deletion must never leave its target usable until
    the next recovery — and the tombstone stays for retry /
    startup replay. If isolation itself fails, that is NOT
    swallowed: the fail-closed latch is set and
    TombstoneIsolationFailed propagates, so the service refuses
    normal traffic until a replay confirms every committed
    record erased or isolated."""
    def _erase_all_committed(records_in: list[dict]) -> None:
        # Per-record erase -> immediate isolate on failure, THEN
        # continue to the next record. Never batch all erases
        # first: a record whose erase just failed must not stay
        # usable (token live / memory injectable) while later
        # records are still being processed (dual-review P1
        # race). One failure never skips later committed
        # records either — every record is attempted.
        erase_failures: list[tuple[dict, Exception]] = []
        isolation_failures: list[tuple[dict, Exception]] = []
        for record in records_in:
            try:
                erase(record)
            except Exception as exc:
                if isolate is None:
                    no_isolate = TombstoneError(
                        "no isolate callback")
                    isolation_failures.append((record, no_isolate))
                    # Latch NOW, not after the loop: while later
                    # records are still being erased, this target
                    # is neither erased nor isolated, so normal
                    # traffic must already be refused (same race
                    # as delayed isolate, dual-review P1).
                    _set_fail_closed(
                        "committed tombstone erase+isolate "
                        f"failed: seq={record.get('sequence_no')} "
                        f"type={record.get('target_type')}: "
                        f"{no_isolate!r}")
                    continue
                try:
                    isolate(record)  # immediate, before next
                except Exception as isolate_exc:
                    isolation_failures.append(
                        (record, isolate_exc))
                    # Latch NOW (see above); the post-loop
                    # summary overwrites with full detail.
                    _set_fail_closed(
                        "committed tombstone erase+isolate "
                        f"failed: seq={record.get('sequence_no')} "
                        f"type={record.get('target_type')}: "
                        f"{isolate_exc!r}")
                else:
                    erase_failures.append((record, exc))
        if not erase_failures and not isolation_failures:
            _clear_fail_closed()
            return
        if isolation_failures:
            detail = "; ".join(
                f"seq={r.get('sequence_no')} "
                f"type={r.get('target_type')}: {e!r}"
                for r, e in isolation_failures)
            _set_fail_closed(
                "committed tombstone erase+isolate failed: "
                + detail)
            raise TombstoneIsolationFailed(
                "committed deletion could not be erased or "
                f"isolated ({detail}); fail-closed until "
                "recovery confirms") from isolation_failures[0][1]
        # All failed targets isolated; surface as a typed error
        # so callers never report success (and a new deletion
        # can still commit its own tombstone behind a stuck
        # earlier record instead of being blocked forever).
        raise TombstoneEraseFailed(
            f"{len(erase_failures)} committed tombstone(s) "
            "could not be erased; targets isolated, deletion "
            "pending retry/recovery") from erase_failures[0][1]
    keys = state["keys"]
    records = dict(state["records"])
    checkpoint = state["checkpoint"]
    high_water = max(state["independent_highwater"],
                     state["local_highwater"], checkpoint,
                     max(records, default=0))
    # Repair a one-sided loss of committed records before
    # anything else: re-append the HMAC-valid surviving copy to
    # the side that lost it. Failure here (independent domain
    # unreachable) is DeletionNotCommitted — the caller isolates
    # and does not report success.
    repaired = False
    for seq in state.get("independent_missing_committed") or []:
        store.append_record(records[seq])
        repaired = True
    for seq in state.get("local_missing_committed") or []:
        _append_record(local_dir() / LOCAL_TOMBSTONES, records[seq])
        repaired = True
    if state["independent_highwater"] < high_water:
        store.write_highwater(high_water)
        repaired = True
    # Waste numbers: reserved (<= high-water) with no record. Fill
    # with signed aborts BEFORE the checkpoint may pass them.
    waste = [seq for seq in range(checkpoint + 1, high_water + 1)
             if seq not in records]
    new_records: list[dict] = []
    for seq in waste:
        record = _abort_record(seq, keys)
        records[seq] = record
        new_records.append(record)
    # Highest contiguous sequence from checkpoint+1: intents and
    # aborts alike become committed once the manifest covers them.
    target = checkpoint
    while target + 1 in records:
        target += 1
    if target == checkpoint and not new_records:
        if repaired and checkpoint:
            # Republish the manifest over the repaired records
            # so the independent domain is self-consistent again.
            store.publish_manifest(
                _manifest_payload(checkpoint, high_water, records))
        # Nothing to commit; still replay committed erasures
        # (idempotent) and refresh the mirror.
        _erase_all_committed([
            records[seq] for seq in range(1, checkpoint + 1)
            if records[seq].get("kind") == "delete"])
        if state["local_mirror"] < checkpoint:
            _write_local_checkpoint(checkpoint)
        return {"checkpoint": checkpoint, "high_water": high_water,
                "committed": [], "aborted": []}
    # Persist every record the manifest will cover in the
    # independent domain FIRST (tombstone + high-water), then
    # atomically publish the manifest = commit point.
    independent_seqs = {r["sequence_no"]
                        for r in state["independent_records"]}
    local_seqs = {r["sequence_no"] for r in state["local_records"]}
    for seq in range(checkpoint + 1, target + 1):
        record = records[seq]
        if seq not in local_seqs:
            _append_record(local_dir() / LOCAL_TOMBSTONES, record)
        if seq not in independent_seqs:
            store.append_record(record)
    store.write_highwater(high_water)
    _write_local_highwater(high_water)
    if fault_hook:
        fault_hook("before_manifest")
    store.publish_manifest(
        _manifest_payload(target, high_water, records))
    if fault_hook:
        fault_hook("after_manifest")
    # Mirror only ever follows the independent checkpoint.
    _write_local_checkpoint(target)
    if fault_hook:
        fault_hook("after_local_checkpoint")
    committed = [records[seq]
                 for seq in range(checkpoint + 1, target + 1)
                 if records[seq].get("kind") == "delete"]
    _erase_all_committed([
        records[seq] for seq in range(1, target + 1)
        if records[seq].get("kind") == "delete"])
    return {"checkpoint": target, "high_water": high_water,
            "committed": committed,
            "aborted": [r["sequence_no"] for r in new_records]}


def recover(erase, isolate=None, fault_hook=None) -> dict:
    """Startup recovery: validate, truncate provably-uncommitted
    EOF partials, abort-fill waste numbers, continue intents,
    replay committed deletions. Must complete before serving.

    ``erase(record)`` idempotently erases the target from the main
    DB. ``isolate(record)`` (optional) quarantines a pending
    intent's target (disable, never inject) when the independent
    domain is unreachable; recovery then raises
    DeletionNotCommitted so the caller can decide to block."""
    with _lock, _FileLock():
        store = independent_store()
        try:
            state = _load_state(store)
            _handle_partials(state, store)
            if state["local_partial"] or state["independent_partial"]:
                state = _load_state(store)
            return _fill_waste_and_continue(
                state, store, erase, fault_hook=fault_hook,
                isolate=isolate)
        except DeletionNotCommitted:
            if isolate is not None:
                try:
                    local_records, _ = _parse_jsonl(
                        local_dir() / LOCAL_TOMBSTONES)
                    mirror = _local_checkpoint()
                    for record in local_records:
                        if record.get("kind") == "delete" and \
                                int(record["sequence_no"]) > mirror:
                            isolate(record)
                except Exception as exc:
                    _set_fail_closed(
                        "recovery could not isolate pending "
                        f"tombstone targets: {exc!r}")
                    raise TombstoneIsolationFailed(
                        "recovery isolation failed; fail-closed "
                        "until recovery confirms") from exc
            raise


def _delete_target_inner(*, target_type: str, target_id: int,
                  device_id: str, character_id: str | None,
                  erase, isolate=None, fault_hook=None) -> dict:
    """Run the full deletion protocol for one target and return the
    committed tombstone record. Success is returned only after:
    high-water dual confirmation -> local intent fsync ->
    independent tombstone persist -> manifest publish (commit) ->
    local mirror -> main-DB erase.

    Raises DeletionNotCommitted when the independent domain cannot
    confirm (target isolated via ``isolate`` when provided, never
    reported as deleted)."""
    with _lock, _FileLock():
        store = independent_store()
        # Settle any prior intents/waste first so contiguity holds.
        state = _load_state(store)
        _handle_partials(state, store)
        if state["local_partial"] or state["independent_partial"]:
            state = _load_state(store)
        try:
            _fill_waste_and_continue(state, store, erase,
                                      isolate=isolate)
        except TombstoneEraseFailed:
            # An earlier committed record is stuck (target
            # isolated). That must not block this deletion from
            # committing its own tombstone; the final replay
            # below re-attempts every committed record,
            # including this one, and isolates on failure.
            logger.warning(
                "settling prior tombstones: erase failed, "
                "targets isolated; continuing with %s deletion",
                target_type)
        state = _load_state(store)
        keys = state["keys"]
        seq = max(state["independent_highwater"],
                  state["local_highwater"], state["checkpoint"],
                  max(state["records"], default=0)) + 1
        # Formal allocation: independent high-water first (failure
        # here allocates nothing), then local confirmation.
        try:
            store.write_highwater(seq)
        except DeletionNotCommitted:
            raise
        _write_local_highwater(seq)
        if fault_hook:
            fault_hook("after_highwater")
        record = _sign({
            "deletion_id": uuid.uuid4().hex,
            "target_type": target_type,
            "target_id": int(target_id),
            "memory_id": int(target_id)
            if target_type == "memory" else None,
            "device_id": device_id,
            "character_id": character_id,
            "sequence_no": seq,
            "deleted_at": _now_iso(),
            "kind": "delete",
            "key_version": _current_key_version(keys),
        }, keys)
        _append_record(local_dir() / LOCAL_TOMBSTONES, record)
        if fault_hook:
            fault_hook("after_local_intent")
        try:
            store.append_record(record)
            if fault_hook:
                fault_hook("after_independent_tombstone")
            state = _load_state(store)
            result = _fill_waste_and_continue(
                state, store, erase, fault_hook=fault_hook,
                isolate=isolate)
        except DeletionNotCommitted:
            if isolate is not None:
                isolate(record)
            raise
        if seq > result["checkpoint"]:
            if isolate is not None:
                isolate(record)
            raise DeletionNotCommitted(
                f"deletion sequence {seq} was not covered by the "
                f"independent checkpoint {result['checkpoint']}")
        return record


def delete_target(*, target_type: str, target_id: int,
                  device_id: str, character_id: str | None,
                  erase, isolate=None, fault_hook=None) -> dict:
    """Public deletion entry: any DeletionNotCommitted — including
    the independent domain being unreachable before an intent
    could even be written — isolates the target (pending,
    disabled) and never reports success."""
    try:
        return _delete_target_inner(
            target_type=target_type, target_id=target_id,
            device_id=device_id, character_id=character_id,
            erase=erase, isolate=isolate, fault_hook=fault_hook)
    except DeletionNotCommitted:
        if isolate is not None:
            isolate({
                "target_type": target_type,
                "target_id": int(target_id),
                "memory_id": int(target_id)
                if target_type == "memory" else None,
                "device_id": device_id,
                "character_id": character_id,
                "kind": "delete",
            })
        raise


def status() -> dict:
    """Operator view: mode + water levels, no record contents."""
    store = independent_store()
    state = _load_state(store)
    return {
        "independent_remote": bool(getattr(store, "remote", False)),
        "checkpoint": state["checkpoint"],
        "local_mirror": state["local_mirror"],
        "independent_highwater": state["independent_highwater"],
        "local_highwater": state["local_highwater"],
        "records": len(state["records"]),
    }
