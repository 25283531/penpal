#!/usr/bin/env python3
"""Daily encrypted backup to Cloudflare R2 + 30-day rotation.

Flow: backup.sh packs data/.env/compose (600) -> openssl AES-256-CBC
(PBKDF2 600k, salt) encrypt with /opt/slowfriend/.backup-encryption-key
(600, never uploaded) -> SigV4 PUT to R2 bucket slowfriend-backups ->
prune local packs and remote objects older than 30 days (bucket
lifecycle rule expire-30d is the backstop).

Credentials: /opt/slowfriend/.r2-credentials (600), R2 token scoped to
slowfriend-backups + slowfriend-tombstones buckets only.
Usage: backup-r2.py [--restore-test]
"""
import hashlib, hmac, os, subprocess, sys, urllib.request, urllib.error
from datetime import datetime, timezone, timedelta
import xml.etree.ElementTree as ET

BASE = "/opt/slowfriend"
BUCKET = "slowfriend-backups"
RETENTION_DAYS = 30

def load_creds():
    creds = {}
    with open(f"{BASE}/.r2-credentials") as f:
        for line in f:
            if "=" in line:
                k, v = line.strip().split("=", 1); creds[k] = v
    return creds["R2_ACCESS_KEY_ID"], creds["R2_SECRET_ACCESS_KEY"], creds["R2_ENDPOINT"].rstrip("/")

def sigv4(method, url, body=b"", query=""):
    ak, sk, endpoint = load_creds()
    host = endpoint.split("://", 1)[1]
    now = datetime.now(timezone.utc)
    amzdate = now.strftime("%Y%m%dT%H%M%SZ"); datestamp = now.strftime("%Y%m%d")
    payload_hash = hashlib.sha256(body).hexdigest()
    path = url[len(endpoint):] or "/"
    headers = {"host": host, "x-amz-content-sha256": payload_hash, "x-amz-date": amzdate}
    signed = ";".join(sorted(headers))
    canon = "\n".join([method, path, query, "".join(f"{k}:{headers[k]}\n" for k in sorted(headers)), signed, payload_hash])
    scope = f"{datestamp}/auto/s3/aws4_request"
    sts = "\n".join(["AWS4-HMAC-SHA256", amzdate, scope, hashlib.sha256(canon.encode()).hexdigest()])
    def H(key, msg): return hmac.new(key, msg.encode(), hashlib.sha256).digest()
    k = H(H(H(H(("AWS4" + sk).encode(), datestamp), "auto"), "s3"), "aws4_request")
    sig = hmac.new(k, sts.encode(), hashlib.sha256).hexdigest()
    headers["Authorization"] = f"AWS4-HMAC-SHA256 Credential={ak}/{scope}, SignedHeaders={signed}, Signature={sig}"
    req = urllib.request.Request(url + (("?" + query) if query else ""), data=body if method in ("PUT", "POST") else None, method=method, headers=headers)
    with urllib.request.urlopen(req, timeout=120) as r:
        return r.status, r.read()

def main():
    endpoint = load_creds()[2]
    # 1. pack
    subprocess.run([f"{BASE}/backup.sh"], check=True)
    packs = sorted([f for f in os.listdir(f"{BASE}/backups") if f.startswith("slowfriend-backup-") and f.endswith(".tar.gz")])
    pack = packs[-1]; src = f"{BASE}/backups/{pack}"; enc = src + ".enc"
    # 2. encrypt before upload
    subprocess.run(["openssl", "enc", "-aes-256-cbc", "-salt", "-pbkdf2", "-iter", "600000",
                    "-in", src, "-out", enc, "-pass", f"file:{BASE}/.backup-encryption-key"], check=True)
    os.chmod(enc, 0o600)
    body = open(enc, "rb").read()
    digest = hashlib.sha256(body).hexdigest()
    key = f"daily/{pack}.enc"
    status, _ = sigv4("PUT", f"{endpoint}/{BUCKET}/{key}", body)
    print(f"uploaded {key} {len(body)} bytes sha256={digest} status={status}")
    sigv4("PUT", f"{endpoint}/{BUCKET}/{key}.sha256", (digest + "\n").encode())
    # 3. prune local >30d (only after successful upload)
    cutoff = datetime.now() - timedelta(days=RETENTION_DAYS)
    for f in os.listdir(f"{BASE}/backups"):
        p = f"{BASE}/backups/{f}"
        if f.startswith("slowfriend-backup-") and os.path.isfile(p) and datetime.fromtimestamp(os.path.getmtime(p)) < cutoff:
            os.remove(p); print(f"pruned local {f}")
    # 4. prune remote >30d (lifecycle rule is backstop)
    _, data = sigv4("GET", f"{endpoint}/{BUCKET}", query="list-type=2&prefix=daily%2F")
    ns = {"s": "http://s3.amazonaws.com/doc/2006-03-01/"}
    root = ET.fromstring(data)
    for c in root.findall("s:Contents", ns):
        k = c.findtext("s:Key", namespaces=ns); lm = c.findtext("s:LastModified", namespaces=ns)
        when = datetime.fromisoformat(lm.replace("Z", "+00:00"))
        if when < datetime.now(timezone.utc) - timedelta(days=RETENTION_DAYS):
            sigv4("DELETE", f"{endpoint}/{BUCKET}/{k}"); print(f"pruned remote {k}")
    print("backup-r2 OK")

if __name__ == "__main__":
    main()
