#!/usr/bin/env python3
"""Lesson HTML into the R2 bucket c51-review-lessons, pointers in GitHub (t4521). Python 3.9+, standard library only.
Run inside a working clone of j0j02025/c51-feedback.

The bucket is read publicly at https://lessons.alfa01.org; an object is lessons/sha256/<sha256 of the HTML>, written
once, never changed. The review worker (review.ooii.top, lesson-r2.js) serves a lesson from there when its file in the
repo is a pointer (git-LFS text format, ~130 bytes), and from GitHub at the commit named in v3/r2-src.json when the
bucket fails. A lesson that is still a full file is served from GitHub Pages as before.

Who uploads (Cyra 01-b9): the live-swap ticket on the Mac Air, inside the ticket. No standing uploader. The write key
stays in the lingyi-01 .env on the Air; the commands that write read it from that file (--env) and never print it.
Order: upload first, pointer after, so a page never points at a missing file.

  swap --env E <new.html> v3/lessons/<id>.html
        One lesson swap: copy the file in, commit it full (that commit is the GitHub fallback), upload it by sha256
        (R2 checks the sha256 on write), read it back over the public address and hash it, then replace it with its
        pointer + v3/r2-src.json row and commit. Then the ticket updates lessons.json if needed and pushes once.
  upload --env E [--src-commit C] [--expect-list F] [--selftest] <path>...
        Upload files (working files, or their bytes at commit C) and read each back. F: lines "<path> <sha256>" the
        bytes must match. --selftest: to selftest/sha256/ instead of lessons/ (throw-away proofs).
  remove-selftest --env E <oid>...
        Delete throw-away objects; only ever under selftest/sha256/. Checks they are gone (signed HEAD 404, public 404).
  pointerize <path>... [--src-commit C]
        No key: turn full files into pointers once the bucket has their bytes (read back and hashed first). Without
        --src-commit the bytes are the working files and their source commit is HEAD (commit them first).
  check [<path>...]
        No key: pointers (default all under v3/lessons/) whose object is missing or the wrong size. Exit 1 if any.
"""

import argparse
import base64
import datetime
import hashlib
import hmac
import http.client
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

PUBLIC = os.environ.get("C51_R2_PUBLIC", "https://lessons.alfa01.org").rstrip("/")
LESSONS = "lessons/sha256"
SELFTEST = "selftest/sha256"
POINTER = re.compile(rb"version https://git-lfs\.github\.com/spec/v1\noid sha256:([a-f0-9]{64})\nsize (\d+)\n?")
LESSON_PATH = re.compile(r"v3/lessons/[A-Za-z0-9._-]+\.html")
SRC_JSON = "v3/r2-src.json"
KEYS = ("C51_R2_ENDPOINT", "C51_R2_BUCKET", "C51_R2_ACCESS_KEY_ID", "C51_R2_SECRET_ACCESS_KEY")
CHUNK = 1 << 20


def log(*parts):
    print(" ".join(str(p) for p in parts), flush=True)


def pointer_text(oid, size):
    return f"version https://git-lfs.github.com/spec/v1\noid sha256:{oid}\nsize {size}\n"


def parse_pointer(data):
    if len(data) >= 400:
        return None
    m = POINTER.fullmatch(data)
    return (m.group(1).decode(), int(m.group(2))) if m else None


def is_pointer_file(path):
    return os.path.getsize(path) < 400 and parse_pointer(Path(path).read_bytes()) is not None


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(CHUNK), b""):
            h.update(chunk)
    return h.hexdigest()


def git(*args, binary=False):
    out = subprocess.run(["git", *args], capture_output=True)
    if out.returncode:
        raise SystemExit(f"git {' '.join(args[:3])}: {out.stderr.decode(errors='replace').strip()[:300]}")
    return out.stdout if binary else out.stdout.decode().strip()


def lesson_paths(names):
    bad = [n for n in names if not LESSON_PATH.fullmatch(n)]
    if bad:
        raise SystemExit("not a lesson path (v3/lessons/<name>.html): " + " ".join(bad))
    return names


# ---- public read (no key) --------------------------------------------------------------------------------------------

def public_url(prefix, oid, fresh=False):
    # a query of its own gets past any edge copy of an earlier answer (a 404 before the upload, a deleted object)
    return f"{PUBLIC}/{prefix}/{oid}" + (f"?r2sync={time.time_ns()}" if fresh else "")


def _open(url, headers=None):
    req = urllib.request.Request(url, headers={"User-Agent": "c51-r2-sync", "Accept-Encoding": "identity", **(headers or {})})
    try:
        return urllib.request.urlopen(req, timeout=120)
    except urllib.error.HTTPError as err:
        return err


def public_size(prefix, oid, fresh=False):
    """Size of the object through the public address, None when it is not there."""
    with _open(public_url(prefix, oid, fresh), {"Range": "bytes=0-0"}) as res:
        if res.status != 206:
            return None
        m = re.fullmatch(r"bytes 0-0/(\d+)", res.headers.get("Content-Range", ""))
        return int(m.group(1)) if m else None


def public_sha(prefix, oid, fresh=True):
    """sha256 and length of the whole object read back through the public address, (None, 0) when not there."""
    with _open(public_url(prefix, oid, fresh)) as res:
        if res.status != 200:
            return None, 0
        h, n = hashlib.sha256(), 0
        for chunk in iter(lambda: res.read(CHUNK), b""):
            h.update(chunk)
            n += len(chunk)
        return h.hexdigest(), n


# ---- signed S3 calls (write key) -------------------------------------------------------------------------------------

def sigv4_headers(method, url, headers, payload_hash, key_id, secret, region="auto", service="s3", now=None):
    """AWS Signature Version 4 for one S3 request; returns the headers to send (Authorization added)."""
    u = urllib.parse.urlsplit(url)
    now = now or datetime.datetime.now(datetime.timezone.utc)
    amz_date, day = now.strftime("%Y%m%dT%H%M%SZ"), now.strftime("%Y%m%d")
    out = {k.lower(): str(v).strip() for k, v in headers.items()}
    out["host"] = u.netloc
    out["x-amz-date"] = amz_date
    out["x-amz-content-sha256"] = payload_hash
    names = sorted(out)
    canonical_uri = urllib.parse.quote(urllib.parse.unquote(u.path) or "/", safe="/~")
    query = sorted(urllib.parse.parse_qsl(u.query, keep_blank_values=True))
    canonical_query = "&".join(f"{urllib.parse.quote(k, safe='~')}={urllib.parse.quote(v, safe='~')}" for k, v in query)
    canonical = "\n".join([method, canonical_uri, canonical_query, "".join(f"{n}:{out[n]}\n" for n in names),
                           ";".join(names), payload_hash])
    scope = f"{day}/{region}/{service}/aws4_request"
    to_sign = "\n".join(["AWS4-HMAC-SHA256", amz_date, scope, hashlib.sha256(canonical.encode()).hexdigest()])
    key = ("AWS4" + secret).encode()
    for part in (day, region, service, "aws4_request"):
        key = hmac.new(key, part.encode(), hashlib.sha256).digest()
    signature = hmac.new(key, to_sign.encode(), hashlib.sha256).hexdigest()
    out["authorization"] = (f"AWS4-HMAC-SHA256 Credential={key_id}/{scope}, SignedHeaders={';'.join(names)}, "
                            f"Signature={signature}")
    return out


def read_env(path):
    """The four C51_R2_* values from a .env file (KEY=value, optional export / quotes). Never printed."""
    text = Path(path).read_text(encoding="utf-8")
    cfg = {}
    for name in KEYS:
        m = re.search(r"^(?:export\s+)?" + name + r"=(.*)$", text, re.M)
        if m:
            cfg[name] = m.group(1).strip().strip('"').strip("'")
    missing = [n for n in KEYS if not cfg.get(n)]
    if missing:
        raise SystemExit(f"{path}: missing " + ", ".join(missing))
    if cfg["C51_R2_BUCKET"] != "c51-review-lessons":
        raise SystemExit(f"{path}: C51_R2_BUCKET is not c51-review-lessons")
    return cfg


class Bucket:
    def __init__(self, cfg):
        self.endpoint = cfg["C51_R2_ENDPOINT"].rstrip("/")
        self.bucket = cfg["C51_R2_BUCKET"]
        self._id = cfg["C51_R2_ACCESS_KEY_ID"]
        self._secret = cfg["C51_R2_SECRET_ACCESS_KEY"]

    def __repr__(self):
        return f"Bucket({self.bucket})"

    def _call(self, method, key, headers=None, body_path=None, payload_hash=None):
        url = f"{self.endpoint}/{self.bucket}/{key}"
        signed = sigv4_headers(method, url, headers or {}, payload_hash or hashlib.sha256(b"").hexdigest(),
                               self._id, self._secret)
        u = urllib.parse.urlsplit(url)
        conn = (http.client.HTTPSConnection if u.scheme == "https" else http.client.HTTPConnection)(u.netloc, timeout=300)
        try:
            if body_path:
                signed["content-length"] = str(os.path.getsize(body_path))
                with open(body_path, "rb") as body:
                    conn.request(method, u.path, body=body, headers=signed)
                    res = conn.getresponse()
            else:
                conn.request(method, u.path, headers=signed)
                res = conn.getresponse()
            return res.status, res.read()
        finally:
            conn.close()

    def put(self, prefix, oid, path):
        """Upload; R2 refuses it unless the body hashes to oid (x-amz-content-sha256 and x-amz-checksum-sha256)."""
        headers = {"Content-Type": "text/html; charset=utf-8", "Cache-Control": "public, max-age=31536000, immutable",
                   "x-amz-checksum-sha256": base64.b64encode(bytes.fromhex(oid)).decode()}
        return self._call("PUT", f"{prefix}/{oid}", headers, body_path=path, payload_hash=oid)

    def head(self, prefix, oid):
        return self._call("HEAD", f"{prefix}/{oid}")[0]

    def delete(self, prefix, oid):
        if prefix != SELFTEST:
            raise SystemExit(f"refusing to delete outside {SELFTEST}/")
        return self._call("DELETE", f"{prefix}/{oid}")[0]


def upload_file(bucket, path, prefix, label, expect=None):
    """Upload one full file unless the bucket has it whole; then read it back and hash it. -> oid, size"""
    oid, size = sha256_file(path), os.path.getsize(path)
    if expect and expect != oid:
        raise SystemExit(f"{label}: sha256 {oid} is not the expected {expect}")
    if is_pointer_file(path):
        raise SystemExit(f"{label}: is a pointer, not a lesson file")
    if public_size(prefix, oid) == size:
        log(f"present   {label}  {oid}  {size}")
        return oid, size
    for attempt in range(1, 4):
        status, text = bucket.put(prefix, oid, path)
        if status == 200:
            break
        log(f"put {label} attempt {attempt}: HTTP {status} {text[:300].decode('utf-8', 'replace')}")
        if attempt == 3:
            raise SystemExit(f"{label}: upload failed")
        time.sleep(5 * attempt)
    got, n = public_sha(prefix, oid)
    if got != oid or n != size:
        raise SystemExit(f"{label}: read back {got} ({n} B), wanted {oid} ({size} B)")
    log(f"uploaded  {label}  {oid}  {size}  (read back through {PUBLIC}: same sha256)")
    return oid, size


def bytes_at(commit, path):
    """A temporary file with path's bytes at commit (or the working file when commit is None). Caller deletes it."""
    fd, tmp = tempfile.mkstemp(prefix="r2sync-", suffix=".html")
    with os.fdopen(fd, "wb") as out:
        if commit:
            out.write(git("show", f"{commit}:{path}", binary=True))
        else:
            with open(path, "rb") as src:
                shutil.copyfileobj(src, out)
    return tmp


def write_pointers(items, commit):
    """items {path: (oid, size)} whose bytes are at `commit` under the same path: pointers + v3/r2-src.json rows."""
    src = json.loads(Path(SRC_JSON).read_text(encoding="utf-8")) if Path(SRC_JSON).exists() else {}
    for path, (oid, size) in items.items():
        Path(path).write_bytes(pointer_text(oid, size).encode())
        src[oid] = {"commit": commit, "path": path}
        log(f"pointer   {path}  {oid}  {size}  (bytes at {commit[:12]})")
    Path(SRC_JSON).write_text(json.dumps(dict(sorted(src.items())), indent=1) + "\n", encoding="utf-8")


def verified_in_bucket(path, data_path):
    oid, size = sha256_file(data_path), os.path.getsize(data_path)
    got, n = public_sha(LESSONS, oid)
    if got != oid or n != size:
        raise SystemExit(f"{path}: the bucket does not have {oid} ({size} B); upload it first")
    log(f"in bucket {path}  {oid}  {size}  (read back, same sha256)")
    return oid, size


# ---- commands --------------------------------------------------------------------------------------------------------

def cmd_upload(args):
    paths = args.paths if args.selftest else lesson_paths(args.paths)
    expect = {}
    if args.expect_list:
        for line in Path(args.expect_list).read_text(encoding="utf-8").splitlines():
            parts = line.split("#", 1)[0].split()
            if len(parts) == 2:
                expect[parts[0]] = parts[1]
    bucket = Bucket(read_env(args.env))
    commit = git("rev-parse", args.src_commit + "^{commit}") if args.src_commit else None
    prefix = SELFTEST if args.selftest else LESSONS
    for path in paths:
        if args.expect_list and path not in expect:
            raise SystemExit(f"{path}: not in {args.expect_list}")
        tmp = bytes_at(commit, path)
        try:
            upload_file(bucket, tmp, prefix, path + (f"@{commit[:12]}" if commit else ""), expect.get(path))
        finally:
            os.unlink(tmp)


def cmd_remove_selftest(args):
    bucket = Bucket(read_env(args.env))
    for oid in args.oids:
        if not re.fullmatch(r"[0-9a-f]{64}", oid):
            raise SystemExit(f"not a sha256: {oid}")
        status = bucket.delete(SELFTEST, oid)
        signed = bucket.head(SELFTEST, oid)
        public = public_size(SELFTEST, oid, fresh=True)
        log(f"removed   {SELFTEST}/{oid}  delete HTTP {status}, signed HEAD {signed}, public {public}")
        if status not in (200, 204) or signed != 404 or public is not None:
            raise SystemExit("selftest object still there")


def cmd_pointerize(args):
    paths = lesson_paths(args.paths)
    commit = git("rev-parse", (args.src_commit or "HEAD") + "^{commit}")
    items = {}
    for path in paths:
        if not args.src_commit and subprocess.run(["git", "diff", "--quiet", "HEAD", "--", path]).returncode != 0:
            raise SystemExit(f"{path}: commit the full file first (its bytes must be in a commit for the fallback)")
        tmp = bytes_at(commit if args.src_commit else None, path)
        try:
            if is_pointer_file(tmp):
                raise SystemExit(f"{path}: already a pointer at {commit[:12]}")
            items[path] = verified_in_bucket(path, tmp)
        finally:
            os.unlink(tmp)
    write_pointers(items, commit)


def cmd_swap(args):
    path = lesson_paths([args.path])[0]
    bucket = Bucket(read_env(args.env))                # fail early when the key cannot be read
    if subprocess.run(["git", "diff", "--quiet", "HEAD", "--", path, SRC_JSON]).returncode != 0:
        raise SystemExit(f"{path} or {SRC_JSON} has uncommitted changes")
    if is_pointer_file(args.new):
        raise SystemExit(f"{args.new} is a pointer, not a lesson file")
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(args.new, path)
    git("add", "--", path)
    git("commit", "-q", "-m", f"{Path(path).stem}: full file (bytes for the R2 fallback)")
    full = git("rev-parse", "HEAD")
    oid, size = upload_file(bucket, path, LESSONS, path)          # upload first ...
    write_pointers({path: (oid, size)}, full)                      # ... pointer after
    git("add", "--", path, SRC_JSON)
    git("commit", "-q", "-m", f"{Path(path).stem}: pointer {oid[:12]} (bytes in R2, read back; fallback {full[:12]})")
    log(f"swapped   {path}  {oid}  {size}  commits {full[:12]} (full) + {git('rev-parse', 'HEAD')[:12]} (pointer); push once")


def cmd_check(args):
    paths = args.paths or sorted(str(p) for p in Path("v3/lessons").glob("*.html") if p.stat().st_size < 400)
    failed = 0
    for path in paths:
        ptr = parse_pointer(Path(path).read_bytes())
        if not ptr:
            continue
        got = public_size(LESSONS, ptr[0])
        if got == ptr[1]:
            log(f"in bucket {path}  {ptr[0]}  {ptr[1]}")
        else:
            failed += 1
            log(f"MISSING   {path}  {ptr[0]}  {ptr[1]} B, bucket has {got}")
    raise SystemExit(1 if failed else 0)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("swap")
    p.add_argument("--env", required=True)
    p.add_argument("new")
    p.add_argument("path")
    p = sub.add_parser("upload")
    p.add_argument("--env", required=True)
    p.add_argument("--src-commit")
    p.add_argument("--expect-list")
    p.add_argument("--selftest", action="store_true")
    p.add_argument("paths", nargs="+")
    p = sub.add_parser("remove-selftest")
    p.add_argument("--env", required=True)
    p.add_argument("oids", nargs="+")
    p = sub.add_parser("pointerize")
    p.add_argument("paths", nargs="+")
    p.add_argument("--src-commit")
    p = sub.add_parser("check")
    p.add_argument("paths", nargs="*")
    args = ap.parse_args()
    {"swap": cmd_swap, "upload": cmd_upload, "remove-selftest": cmd_remove_selftest, "pointerize": cmd_pointerize,
     "check": cmd_check}[args.cmd](args)


if __name__ == "__main__":
    main()
