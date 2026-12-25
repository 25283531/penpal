#!/usr/bin/env python3
"""Daily encrypted backup to Cloudflare R2 + 30-day rotation.

Flow: backup.sh packs data/.env/compose (600) -> openssl AES-256-CBC
(PBKDF2 600k, salt) encrypt with the backup encryption key file
(600, never uploaded) -> SigV4 PUT to the R2 backup bucket ->
DELETE the local plaintext pack and the local .enc (the uploaded
object is the copy; a plaintext pack must not linger on disk) ->
prune local leftovers and remote objects older than the
retention window (bucket lifecycle rule expire-30d is the
backstop).

No secrets live in this file. Server-side files (all chmod 600,
created by the operator, never committed):
  $SLOWFRIEND_BASE/.r2-credentials        R2_ACCESS_KEY_ID /
                                          R2_SECRET_ACCESS_KEY /
                                          R2_ENDPOINT lines; token
                                          scoped to the backup +
                                          tombstone buckets only
  $SLOWFRIEND_BASE/.backup-encryption-key openssl passphrase;
                                          back it up separately/
                                          offline — without it the
                                          .enc objects are useless

Env overrides (placeholders only):
  SLOWFRIEND_BASE=/opt/slowfriend
  SLOWFRIEND_BACKUP_BUCKET=slowfriend-backups
  SLOWFRIEND_BACKUP_RETENTION_DAYS=30
  SLOWFRIEND_R2_CREDENTIALS=$SLOWFRIEND_BASE/.r2-credentials
  SLOWFRIEND_BACKUP_KEY_FILE=$SLOWFRIEND_BASE/.backup-encryption-key

Usage: backup-r2.py
Decrypt a downloaded object with:
  openssl enc -d -aes-256-cbc -pbkdf2 -iter 600000 \
      -in <pack>.tar.gz.enc -out <pack>.tar.gz \
      -pass file:/path/to/.backup-encryption-key
then verify against the sibling .sha256 object and restore.sh.
"""
import hashlib
import hmac
import os
import subprocess
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

BASE = os.environ.get("SLOWFRIEND_BASE", "/opt/slowfriend")
BUCKET = os.environ.get("SLOWFRIEND_BACKUP_BUCKET", "slowfriend-backups")
RETENTION_DAYS = int(os.environ.get("SLOWFRIEND_BACKUP_RETENTION_DAYS", "30"))
CREDENTIALS_FILE = os.environ.get(
    "SLOWFRIEND_R2_CREDENTIALS", f"{BASE}/.r2-credentials")
KEY_FILE = os.environ.get(
    "SLOWFRIEND_BACKUP_KEY_FILE", f"{BASE}/.backup-encryption-key")

_creds = None


def load_creds():
    global _creds
    if _creds is None:
        creds = {}
        with open(CREDENTIALS_FILE) as f:
            for line in f:
                if "=" in line:
                    k, v = line.strip().split("=", 1)
                    creds[k.strip()] = v.strip()
        _creds = (creds["R2_ACCESS_KEY_ID"],
                  creds["R2_SECRET_ACCESS_KEY"],
                  creds["R2_ENDPOINT"].rstrip("/"))
    return _creds


def sigv4(method, url, body=b"", query=""):
    ak, sk, endpoint = load_creds()
    host = endpoint.split("://", 1)[1]
    now = datetime.now(timezone.utc)
    amzdate = now.strftime("%Y%m%dT%H%M%SZ")
    datestamp = now.strftime("%Y%m%d")
    payload_hash = hashlib.sha256(body).hexdigest()
    path = url[len(endpoint):] or "/"
    headers = {"host": host, "x-amz-content-sha256": payload_hash,
               "x-amz-date": amzdate}
    signed = ";".join(sorted(headers))
    canon = "\n".join([
        method, path, query,
        "".join(f"{k}:{headers[k]}\n" for k in sorted(headers)),
        signed, payload_hash])
    scope = f"{datestamp}/auto/s3/aws4_request"
    sts = "\n".join(["AWS4-HMAC-SHA256", amzdate, scope,
                     hashlib.sha256(canon.encode()).hexdigest()])

    def _h(key, msg):
        return hmac.new(key, msg.encode(), hashlib.sha256).digest()

    k = _h(_h(_h(_h(("AWS4" + sk).encode(), datestamp), "auto"),
              "s3"), "aws4_request")
    sig = hmac.new(k, sts.encode(), hashlib.sha256).hexdigest()
    headers["Authorization"] = (
        f"AWS4-HMAC-SHA256 Credential={ak}/{scope}, "
        f"SignedHeaders={signed}, Signature={sig}")
    req = urllib.request.Request(
        url + (("?" + query) if query else ""),
        data=body if method in ("PUT", "POST") else None,
        method=method, headers=headers)
    with urllib.request.urlopen(req, timeout=120) as r:
        return r.status, r.read()


def _pack_names(backups_dir):
    if not os.path.isdir(backups_dir):
        return set()
    return {f for f in os.listdir(backups_dir)
            if f.startswith("slowfriend-backup-")
            and f.endswith(".tar.gz")}


def _prune_remote(endpoint):
    ns = {"s": "http://s3.amazonaws.com/doc/2006-03-01/"}
    cutoff = datetime.now(timezone.utc) - timedelta(days=RETENTION_DAYS)
    token = None
    while True:
        query = "list-type=2&prefix=daily%2F"
        if token:
            query += "&continuation-token=" + urllib.parse.quote(
                token, safe="")
        _, data = sigv4("GET", f"{endpoint}/{BUCKET}", query=query)
        root = ET.fromstring(data)
        for c in root.findall("s:Contents", ns):
            key = c.findtext("s:Key", namespaces=ns)
            modified = c.findtext("s:LastModified", namespaces=ns)
            when = datetime.fromisoformat(
                modified.replace("Z", "+00:00"))
            if when < cutoff:
                sigv4("DELETE",
                      f"{endpoint}/{BUCKET}/"
                      + urllib.parse.quote(key, safe="/"))
                print(f"pruned remote {key}")
        if root.findtext("s:IsTruncated", namespaces=ns) != "true":
            break
        token = root.findtext("s:NextContinuationToken",
                              namespaces=ns)
        if not token:
            break


def main():
    endpoint = load_creds()[2]
    backups_dir = f"{BASE}/backups"
    # 1. pack (identify the pack this run created, not merely the
    # newest by name — a leftover from a failed run must not be
    # uploaded as if it were today's).
    before = _pack_names(backups_dir)
    subprocess.run([f"{BASE}/backup.sh"], check=True)
    new_packs = _pack_names(backups_dir) - before
    if not new_packs:
        raise SystemExit("backup.sh produced no new pack")
    pack = max(new_packs,
               key=lambda f: os.path.getmtime(f"{backups_dir}/{f}"))
    src = f"{backups_dir}/{pack}"
    enc = src + ".enc"
    # 2. encrypt before upload
    subprocess.run(
        ["openssl", "enc", "-aes-256-cbc", "-salt", "-pbkdf2",
         "-iter", "600000", "-in", src, "-out", enc,
         "-pass", f"file:{KEY_FILE}"], check=True)
    os.chmod(enc, 0o600)
    with open(enc, "rb") as f:
        body = f.read()
    digest = hashlib.sha256(body).hexdigest()
    key = f"daily/{pack}.enc"
    status, _ = sigv4("PUT", f"{endpoint}/{BUCKET}/{key}", body)
    print(f"uploaded {key} {len(body)} bytes "
          f"sha256={digest} status={status}")
    sigv4("PUT", f"{endpoint}/{BUCKET}/{key}.sha256",
          (digest + "\n").encode())
    # 3. Upload confirmed: delete the local PLAINTEXT pack and the
    # local encrypted copy. The pack contains .env and encryption
    # keys; leaving it on disk until a 30-day prune (the old
    # behaviour) kept a full secret-bearing copy lying around.
    # On any failure above this point the pack is kept so the
    # operator can retry/inspect — and must then delete it by
    # hand once the upload succeeds.
    os.remove(src)
    os.remove(enc)
    print(f"deleted local plaintext pack {pack} and its .enc "
          "after successful upload")
    # 4. prune local leftovers > retention (failed-run packs etc.)
    cutoff = datetime.now() - timedelta(days=RETENTION_DAYS)
    for name in os.listdir(backups_dir):
        path = f"{backups_dir}/{name}"
        if (name.startswith("slowfriend-backup-")
                and os.path.isfile(path)
                and datetime.fromtimestamp(os.path.getmtime(path))
                < cutoff):
            os.remove(path)
            print(f"pruned local {name}")
    # 5. prune remote > retention (lifecycle rule is backstop)
    _prune_remote(endpoint)
    print("backup-r2 OK")


if __name__ == "__main__":
    main()
