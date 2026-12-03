#!/usr/bin/env python3
"""Publish approved rows from the weekly drafts CSV.

Supported platforms are X, LinkedIn (personal profile), Bluesky, Mastodon and
Discord. A row is published only when all of these hold. It was approved with
the review or approve command, nothing in it has changed since, its time has
come, and the run command was started with --live.

Only the standard library is used, so there is nothing to install.
"""

from __future__ import annotations

import argparse
import base64
import collections
import csv
import datetime as dt
import hashlib
import http.client
import json
import mimetypes
import os
import re
import secrets
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
USER_AGENT = "social-poster/0.1"
REQUIRED_COLUMNS = ("date", "time", "platform", "account", "text")
SUPPORTED = ("x", "linkedin", "bluesky", "mastodon", "discord")
ALIASES = {"twitter": "x", "x.com": "x", "bsky": "bluesky", "linked in": "linkedin"}
TEXT_LIMITS = {"x": 280, "linkedin": 3000, "bluesky": 300, "mastodon": 500, "discord": 2000}
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".gif", ".webp"}
VIDEO_EXT = {".mp4", ".mov", ".m4v", ".webm"}
VIDEO_PLATFORMS = {"linkedin", "mastodon", "discord"}
MEDIA_MAX_BYTES = {
    "x": 5_000_000,
    "bluesky": 1_000_000,
    "mastodon": 16_000_000,
    "discord": 10_000_000,
    "linkedin": 200_000_000,
}
PLACEHOLDER = re.compile(r"\[[^\[\]\n]{1,200}\]")
URL_RE = re.compile(r"https?://[^\s<>\"')\]]+")
BARE_RE = re.compile(
    r"(?<![\w@/.-])((?:[a-z0-9-]+\.)+(?:com|org|net|io|dev|app|social|co)(?![\w-])(?:[/?#][^\s<>\"')\]]*)?)",
    re.IGNORECASE,
)
TAG_RE = re.compile(r"(?<![\w&/])#([A-Za-z][A-Za-z0-9_]{0,63})")

X_API = "https://api.x.com"
X_AUTHORIZE = "https://x.com/i/oauth2/authorize"
X_SCOPES = "tweet.read tweet.write users.read media.write offline.access"
X_DEFAULT_REDIRECT = "http://127.0.0.1:8721/callback"
LINKEDIN_API = "https://api.linkedin.com"


class PosterError(Exception):
    """A problem to show the user without a traceback."""


class NotSetUp(PosterError):
    """An account whose settings have not been filled in yet."""


class ApiError(PosterError):
    def __init__(self, label, status, body=b""):
        snippet = body[:300].decode("utf-8", "replace") if isinstance(body, bytes) else str(body)[:300]
        super().__init__(f"{label} answered {status}. {snippet}".strip())
        self.status = status


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------

def http_request(method, url, headers=None, body=None, timeout=60):
    request = urllib.request.Request(url, data=body, method=method)
    request.add_header("User-Agent", USER_AGENT)
    for name, value in (headers or {}).items():
        request.add_header(name, value)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, dict(response.headers.items()), response.read()
    except urllib.error.HTTPError as error:
        return error.code, dict(error.headers.items()), error.read()


# Tests replace this with a fake so that nothing touches the network.
TRANSPORT = http_request


def call(label, method, url, headers=None, body=None, payload=None):
    """Send one request. The label names the service in errors, so a URL that
    holds a secret (a Discord webhook) never reaches the screen or the log."""
    headers = dict(headers or {})
    if payload is not None:
        body = json.dumps(payload).encode("utf-8")
        headers.setdefault("Content-Type", "application/json")
    try:
        status, response_headers, data = TRANSPORT(method, url, headers, body)
    except (urllib.error.URLError, OSError) as error:
        reason = getattr(error, "reason", error)
        raise PosterError(f"{label} could not be reached. {reason}") from None
    except (ValueError, http.client.HTTPException):
        # The error text can quote the address, and the address may be a secret.
        raise PosterError(f"{label} has an address that can't be used, check its line in the .env file") from None
    if status >= 400:
        raise ApiError(label, status, data)
    return status, response_headers, data


def call_json(label, method, url, headers=None, body=None, payload=None):
    _, _, data = call(label, method, url, headers, body, payload)
    return json.loads(data.decode("utf-8")) if data else {}


def header_value(headers, name):
    for key, value in (headers or {}).items():
        if key.lower() == name.lower():
            return value
    return None


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


def multipart(fields, file_field, file_path):
    boundary = uuid.uuid4().hex
    mime = mimetypes.guess_type(file_path.name)[0] or "application/octet-stream"
    chunks = []
    for name, value in fields.items():
        chunks.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode("utf-8")
        )
    chunks.append(
        (
            f'--{boundary}\r\nContent-Disposition: form-data; name="{file_field}"; '
            f'filename="{file_path.name}"\r\nContent-Type: {mime}\r\n\r\n'
        ).encode("utf-8")
    )
    chunks.append(file_path.read_bytes())
    chunks.append(f"\r\n--{boundary}--\r\n".encode("utf-8"))
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


# ---------------------------------------------------------------------------
# Text helpers
# ---------------------------------------------------------------------------

def find_links(text):
    """Return (start, end, url) for every full URL and every bare domain."""
    spans = []
    for match in URL_RE.finditer(text):
        raw = match.group(0).rstrip(".,!?")
        spans.append((match.start(), match.start() + len(raw), raw))
    for match in BARE_RE.finditer(text):
        raw = match.group(1).rstrip(".,!?")
        start, end = match.start(1), match.start(1) + len(raw)
        if any(start < used_end and used_start < end for used_start, used_end, _ in spans):
            continue
        spans.append((start, end, "https://" + raw))
    return sorted(spans)


def x_weight(chunk):
    units = 0
    for char in chunk:
        code = ord(char)
        light = code <= 4351 or 8192 <= code <= 8205 or 8208 <= code <= 8223 or 8242 <= code <= 8247
        units += 1 if light else 2
    return units


def text_length(platform, text):
    """Length as the platform counts it. X counts every link as 23."""
    text = unicodedata.normalize("NFC", text)
    if platform != "x":
        return len(text)
    total, last = 0, 0
    for start, end, _ in find_links(text):
        total += x_weight(text[last:start]) + 23
        last = end
    return total + x_weight(text[last:])


def bluesky_facets(text):
    """Bluesky needs byte offsets for links and hashtags to be clickable."""
    def offset(index):
        return len(text[:index].encode("utf-8"))

    facets = []
    for start, end, url in find_links(text):
        facets.append({
            "index": {"byteStart": offset(start), "byteEnd": offset(end)},
            "features": [{"$type": "app.bsky.richtext.facet#link", "uri": url}],
        })
    for match in TAG_RE.finditer(text):
        facets.append({
            "index": {"byteStart": offset(match.start()), "byteEnd": offset(match.end())},
            "features": [{"$type": "app.bsky.richtext.facet#tag", "tag": match.group(1)}],
        })
    return sorted(facets, key=lambda facet: facet["index"]["byteStart"])


# ---------------------------------------------------------------------------
# Rows and state
# ---------------------------------------------------------------------------

class Row:
    def __init__(self, source, number, data):
        self.source = source
        self.number = number
        self.date = (data.get("date") or "").strip()
        self.time = (data.get("time") or "").strip()
        platform = (data.get("platform") or "").strip().lower()
        self.platform = ALIASES.get(platform, platform)
        self.account = (data.get("account") or "").strip().lstrip("@")
        self.text = (data.get("text") or "").replace("\r\n", "\n").strip()
        self.media = (data.get("media") or "").strip()
        self.link = (data.get("link") or "").strip()

    @property
    def key(self):
        """Identity of the row. Any edit changes it, which voids the approval."""
        joined = "\x1f".join(
            [self.date, self.time, self.platform, self.account.lower(), self.text, self.media, self.link]
        )
        return hashlib.sha256(joined.encode("utf-8")).hexdigest()

    @property
    def when(self):
        try:
            return dt.datetime.strptime(f"{self.date} {self.time}", "%Y-%m-%d %H:%M")
        except ValueError:
            return None


def read_rows(path):
    with open(path, newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        if not reader.fieldnames:
            return []
        names = {name: name.strip().lower() for name in reader.fieldnames if name}
        missing = [column for column in REQUIRED_COLUMNS if column not in names.values()]
        if missing:
            raise PosterError(f"{path.name} is missing the columns {', '.join(missing)}")
        rows = []
        for number, raw in enumerate(reader, start=1):
            data = {names[key]: value for key, value in raw.items() if key in names}
            if any((value or "").strip() for value in data.values()):
                rows.append(Row(path, number, data))
        return rows


def load_env(path):
    """Read KEY=VALUE lines. Values already in the environment win."""
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, value = line.split("=", 1)
        os.environ.setdefault(name.strip(), value.strip().strip('"').strip("'"))


def load_json(path, default):
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def save_json(path, data, private=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    if private and os.name == "posix":
        os.chmod(temp, 0o600)
    os.replace(temp, path)


class Lock:
    """Stops two runs from posting the same row at the same moment."""

    def __init__(self, path, stale_seconds=1800):
        self.path = path
        self.stale_seconds = stale_seconds

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        for _ in range(2):
            try:
                handle = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(handle, str(os.getpid()).encode())
                os.close(handle)
                return self
            except FileExistsError:
                if time.time() - self.path.stat().st_mtime > self.stale_seconds:
                    self.path.unlink(missing_ok=True)
                    continue
                raise PosterError("another run is still in progress") from None
        raise PosterError("the lock file could not be taken")

    def __exit__(self, *exc):
        self.path.unlink(missing_ok=True)


class App:
    def __init__(self, config_path=None, posts_dir=None, state_dir=None, now=None):
        self.config_path = Path(config_path) if config_path else HERE / "poster.config.json"
        self.config = load_json(self.config_path, {})
        chosen = Path(posts_dir or self.config.get("posts_dir", "../posts"))
        self.posts_dir = chosen if chosen.is_absolute() else (self.config_path.parent / chosen).resolve()
        self.state_dir = Path(state_dir) if state_dir else HERE
        self.max_late_hours = float(self.config.get("max_late_hours", 12))
        self._now = now
        self.approvals_path = self.posts_dir / "approvals.json"
        self.ledger_path = self.posts_dir / "posted.json"
        self.log_path = self.posts_dir / "poster.log"
        self.tokens_path = self.state_dir / ".tokens.json"

    def now(self):
        return self._now or dt.datetime.now()

    def log(self, message):
        self.posts_dir.mkdir(parents=True, exist_ok=True)
        stamp = dt.datetime.now().isoformat(timespec="seconds")
        with open(self.log_path, "a", encoding="utf-8") as handle:
            handle.write(f"{stamp}\t{message}\n")

    def csv_files(self):
        return sorted(self.posts_dir.glob("*.csv"))

    def pick_file(self, name=None):
        if name:
            candidate = Path(name)
            for option in (candidate, self.posts_dir / candidate, self.posts_dir / f"{name}.csv"):
                if option.is_file():
                    return option
            raise PosterError(f"no CSV named {name} was found")
        files = self.csv_files()
        if not files:
            raise PosterError(f"there are no CSV files in {self.posts_dir}")
        return files[-1]

    def find_account(self, platform, name):
        wanted = (name or "").strip().lstrip("@").lower()
        for account in self.config.get("accounts", []):
            if account.get("platform") == platform and wanted in [n.lower() for n in account.get("names", [])]:
                return account
        return None

    def media_path(self, row):
        if not row.media:
            return None
        given = Path(row.media)
        for option in (given, self.posts_dir.parent / given, self.posts_dir / given):
            if option.is_file():
                return option
        return None

    def content_problems(self, row):
        """Problems in the row itself. A row with any of these can't be approved."""
        problems = []
        if row.when is None:
            problems.append("the date or time could not be read, use YYYY-MM-DD and 24 hour HH:MM")
        if not row.text:
            problems.append("there is no text")
        if PLACEHOLDER.search(row.text):
            problems.append("the text still has a [placeholder] to fill in")
        limit = TEXT_LIMITS.get(row.platform)
        length = text_length(row.platform, row.text)
        if limit and length > limit:
            problems.append(f"the text counts as {length} characters and the limit is {limit}")
        if row.media:
            path = self.media_path(row)
            suffix = Path(row.media).suffix.lower()
            if suffix not in IMAGE_EXT | VIDEO_EXT:
                problems.append(f"the media value {row.media} is not an image or video file name")
            elif suffix in VIDEO_EXT and row.platform not in VIDEO_PLATFORMS:
                problems.append(f"video upload to {row.platform} is not built yet, post this one by hand")
            elif path is None:
                problems.append(f"the media file {row.media} was not found")
            elif path.stat().st_size > MEDIA_MAX_BYTES.get(row.platform, 0):
                problems.append(f"the media file is too large for {row.platform}")
        return problems

    def setup_problems(self, row, account):
        """Missing credentials. These don't stop an approval, only a send."""
        env = account["env"]
        missing = lambda suffix: not os.environ.get(f"{env}_{suffix}")
        if row.platform == "x":
            if not os.environ.get("X_CLIENT_ID"):
                return ["X_CLIENT_ID is not set"]
            if env not in load_json(self.tokens_path, {}).get("x", {}):
                return [f"X is not authorized for this account yet, run auth x {account['names'][0]}"]
        elif row.platform == "linkedin":
            if missing("TOKEN"):
                return [f"{env}_TOKEN is not set"]
            expires = os.environ.get(f"{env}_TOKEN_EXPIRES", "")
            if expires and expires < self.now().date().isoformat():
                return ["the LinkedIn token has expired, generate a new one"]
        elif row.platform == "bluesky":
            if missing("HANDLE") or missing("APP_PASSWORD"):
                return [f"{env}_HANDLE and {env}_APP_PASSWORD are not both set"]
        elif row.platform == "mastodon":
            if missing("INSTANCE") or missing("TOKEN"):
                return [f"{env}_INSTANCE and {env}_TOKEN are not both set"]
        elif row.platform == "discord":
            if missing("WEBHOOK"):
                return [f"{env}_WEBHOOK is not set"]
        return []

    def assess(self, row, approvals, ledger):
        """Return the state of a row and a short reason."""
        if row.platform not in SUPPORTED:
            return "manual", f"{row.platform or 'this platform'} is not handled here, post it by hand"
        account = self.find_account(row.platform, row.account)
        if not account:
            return "manual", f"no {row.platform} account named {row.account or '(blank)'} is set up, post it by hand"
        entry = ledger.get(row.key)
        if entry:
            if entry.get("state") == "posted":
                return "posted", entry.get("url") or entry.get("id") or ""
            if entry.get("state") == "failed":
                return "failed", entry.get("error", "")
            return "unknown", "a send started and was never confirmed, check the account before retrying"
        problems = self.content_problems(row)
        if problems:
            return "blocked", " and ".join(problems)
        if row.key not in approvals:
            return "unapproved", ""
        setup = self.setup_problems(row, account)
        if setup:
            return "blocked", setup[0]
        if self.now() < row.when:
            return "waiting", ""
        if (self.now() - row.when).total_seconds() > self.max_late_hours * 3600:
            return "missed", f"it was due more than {self.max_late_hours:g} hours ago, post it by hand or change its time"
        return "due", ""


# ---------------------------------------------------------------------------
# X
# ---------------------------------------------------------------------------

def x_token_request(form):
    client_id = os.environ.get("X_CLIENT_ID")
    if not client_id:
        raise NotSetUp("X_CLIENT_ID is not set")
    headers = {"Content-Type": "application/x-www-form-urlencoded"}
    secret = os.environ.get("X_CLIENT_SECRET")
    if secret:
        pair = base64.b64encode(f"{client_id}:{secret}".encode()).decode()
        headers["Authorization"] = f"Basic {pair}"
    body = urllib.parse.urlencode({**form, "client_id": client_id}).encode()
    return call_json("The X token service", "POST", f"{X_API}/2/oauth2/token", headers, body)


def x_store_tokens(app, env, data, username=None):
    tokens = load_json(app.tokens_path, {})
    entry = tokens.setdefault("x", {}).setdefault(env, {})
    entry["access_token"] = data["access_token"]
    # X rotates the refresh token on every use, so the new one must be kept.
    entry["refresh_token"] = data.get("refresh_token", entry.get("refresh_token"))
    entry["expires_at"] = time.time() + int(data.get("expires_in", 7200))
    if username:
        entry["username"] = username
    save_json(app.tokens_path, tokens, private=True)
    return entry


def x_access_token(app, account):
    env = account["env"]
    entry = load_json(app.tokens_path, {}).get("x", {}).get(env)
    if not entry:
        raise NotSetUp(f"X is not authorized for this account yet, run auth x {account['names'][0]}")
    if entry.get("expires_at", 0) - time.time() < 120:
        if not entry.get("refresh_token"):
            raise PosterError(f"the X authorization has expired, run auth x {account['names'][0]}")
        data = x_token_request({"grant_type": "refresh_token", "refresh_token": entry["refresh_token"]})
        entry = x_store_tokens(app, env, data)
    return entry["access_token"]


def publish_x(app, account, row, media):
    token = x_access_token(app, account)
    payload = {"text": row.text}
    if media:
        upload = call_json(
            "X media upload", "POST", f"{X_API}/2/media/upload", bearer(token),
            payload={"media": base64.b64encode(media.read_bytes()).decode(), "media_category": "tweet_image"},
        )
        payload["media"] = {"media_ids": [str(upload["data"]["id"])]}
    data = call_json("X", "POST", f"{X_API}/2/tweets", bearer(token), payload=payload)
    post_id = data["data"]["id"]
    return {"id": post_id, "url": f"https://x.com/i/status/{post_id}"}


def check_x(app, account):
    token = x_access_token(app, account)
    data = call_json("X", "GET", f"{X_API}/2/users/me", bearer(token))
    return "@" + data["data"]["username"]


def auth_x(app, account, timeout=300):
    """One time sign in for one X account, using OAuth 2.0 with PKCE."""
    client_id = os.environ.get("X_CLIENT_ID")
    if not client_id:
        raise PosterError("X_CLIENT_ID is not set")
    redirect = os.environ.get("X_REDIRECT_URI", X_DEFAULT_REDIRECT)
    target = urllib.parse.urlparse(redirect)
    if target.hostname not in ("127.0.0.1", "localhost") or not target.port:
        raise PosterError("X_REDIRECT_URI must point at 127.0.0.1 with a port")
    verifier = base64.urlsafe_b64encode(os.urandom(48)).rstrip(b"=").decode()
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    state = secrets.token_urlsafe(24)
    query = urllib.parse.urlencode({
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect,
        "scope": X_SCOPES,
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }, quote_via=urllib.parse.quote)
    answer = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path != target.path:
                self.send_response(404)
                self.end_headers()
                return
            for name, values in urllib.parse.parse_qs(parsed.query).items():
                answer[name] = values[0]
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"Done. You can close this tab and go back to the terminal.")

        def log_message(self, *args):
            pass

    server = HTTPServer((target.hostname, target.port), Handler)
    server.timeout = 1
    print(f"Open this address in a browser where you are signed in to X as the {account['names'][0]} account.")
    print()
    print(f"{X_AUTHORIZE}?{query}")
    print()
    print("Waiting for you to approve it there.")
    deadline = time.time() + timeout
    try:
        while "code" not in answer and "error" not in answer and time.time() < deadline:
            server.handle_request()
    finally:
        server.server_close()
    if "error" in answer:
        raise PosterError(f"X refused the request with the reason {answer['error']}")
    if "code" not in answer:
        raise PosterError("no answer came back from X in time")
    if answer.get("state") != state:
        raise PosterError("the answer did not match this request, so it was thrown away")
    data = x_token_request({
        "grant_type": "authorization_code",
        "code": answer["code"],
        "redirect_uri": redirect,
        "code_verifier": verifier,
    })
    if not data.get("refresh_token"):
        raise PosterError("X sent no refresh token, check that the app allows the offline.access scope")
    x_store_tokens(app, account["env"], data)
    username = check_x(app, account).lstrip("@")
    x_store_tokens(app, account["env"], data, username=username)
    return username


# ---------------------------------------------------------------------------
# LinkedIn (personal profile, through the Share on LinkedIn product)
# ---------------------------------------------------------------------------

def linkedin_token(account):
    token = os.environ.get(f"{account['env']}_TOKEN")
    if not token:
        raise NotSetUp(f"{account['env']}_TOKEN is not set")
    return token


def linkedin_person(app, account, token):
    env = account["env"]
    fixed = os.environ.get(f"{env}_PERSON_ID")
    if fixed:
        return fixed
    tokens = load_json(app.tokens_path, {})
    cached = tokens.get("linkedin", {}).get(env, {}).get("person_id")
    if cached:
        return cached
    info = call_json("LinkedIn", "GET", f"{LINKEDIN_API}/v2/userinfo", bearer(token))
    tokens.setdefault("linkedin", {})[env] = {"person_id": info["sub"], "name": info.get("name", "")}
    save_json(app.tokens_path, tokens, private=True)
    return info["sub"]


def linkedin_headers(token):
    return {**bearer(token), "X-Restli-Protocol-Version": "2.0.0"}


def publish_linkedin(app, account, row, media):
    token = linkedin_token(account)
    author = f"urn:li:person:{linkedin_person(app, account, token)}"
    content = {"shareCommentary": {"text": row.text}, "shareMediaCategory": "NONE"}
    if media:
        is_video = media.suffix.lower() in VIDEO_EXT
        recipe = "feedshare-video" if is_video else "feedshare-image"
        registered = call_json(
            "LinkedIn media registration", "POST", f"{LINKEDIN_API}/v2/assets?action=registerUpload",
            linkedin_headers(token),
            payload={"registerUploadRequest": {
                "recipes": [f"urn:li:digitalmediaRecipe:{recipe}"],
                "owner": author,
                "serviceRelationships": [
                    {"relationshipType": "OWNER", "identifier": "urn:li:userGeneratedContent"}
                ],
            }},
        )
        value = registered["value"]
        mechanism = value["uploadMechanism"]["com.linkedin.digitalmedia.uploading.MediaUploadHttpRequest"]
        call(
            "LinkedIn media upload", "PUT", mechanism["uploadUrl"],
            {**bearer(token), "Content-Type": "application/octet-stream"}, media.read_bytes(),
        )
        content["shareMediaCategory"] = "VIDEO" if is_video else "IMAGE"
        content["media"] = [{"status": "READY", "media": value["asset"]}]
    _, headers, data = call(
        "LinkedIn", "POST", f"{LINKEDIN_API}/v2/ugcPosts", linkedin_headers(token),
        payload={
            "author": author,
            "lifecycleState": "PUBLISHED",
            "specificContent": {"com.linkedin.ugc.ShareContent": content},
            "visibility": {"com.linkedin.ugc.MemberNetworkVisibility": "PUBLIC"},
        },
    )
    urn = header_value(headers, "x-restli-id")
    if not urn and data:
        urn = json.loads(data.decode("utf-8")).get("id")
    return {"id": urn, "url": f"https://www.linkedin.com/feed/update/{urn}" if urn else None}


def check_linkedin(app, account):
    token = linkedin_token(account)
    info = call_json("LinkedIn", "GET", f"{LINKEDIN_API}/v2/userinfo", bearer(token))
    note = ""
    expires = os.environ.get(f"{account['env']}_TOKEN_EXPIRES", "")
    if expires:
        try:
            days = (dt.date.fromisoformat(expires) - app.now().date()).days
            note = f", token runs out in {days} days"
        except ValueError:
            note = ", the expiry date is not in YYYY-MM-DD form"
    return f"{info.get('name', 'signed in')}{note}"


# ---------------------------------------------------------------------------
# Bluesky
# ---------------------------------------------------------------------------

def bluesky_session(account):
    env = account["env"]
    handle = os.environ.get(f"{env}_HANDLE")
    password = os.environ.get(f"{env}_APP_PASSWORD")
    if not handle or not password:
        raise NotSetUp(f"{env}_HANDLE and {env}_APP_PASSWORD are not both set")
    server = os.environ.get(f"{env}_PDS", "https://bsky.social").rstrip("/")
    session = call_json(
        "Bluesky", "POST", f"{server}/xrpc/com.atproto.server.createSession",
        payload={"identifier": handle.lstrip("@"), "password": password},
    )
    return server, session


def publish_bluesky(app, account, row, media):
    server, session = bluesky_session(account)
    auth = bearer(session["accessJwt"])
    record = {
        "$type": "app.bsky.feed.post",
        "text": row.text,
        "createdAt": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "langs": ["en"],
    }
    facets = bluesky_facets(row.text)
    if facets:
        record["facets"] = facets
    if media:
        mime = mimetypes.guess_type(media.name)[0] or "application/octet-stream"
        uploaded = call_json(
            "Bluesky image upload", "POST", f"{server}/xrpc/com.atproto.repo.uploadBlob",
            {**auth, "Content-Type": mime}, media.read_bytes(),
        )
        record["embed"] = {"$type": "app.bsky.embed.images", "images": [{"alt": "", "image": uploaded["blob"]}]}
    created = call_json(
        "Bluesky", "POST", f"{server}/xrpc/com.atproto.repo.createRecord", auth,
        payload={"repo": session["did"], "collection": "app.bsky.feed.post", "record": record},
    )
    record_key = created["uri"].rsplit("/", 1)[-1]
    return {"id": created["uri"], "url": f"https://bsky.app/profile/{session['handle']}/post/{record_key}"}


def check_bluesky(app, account):
    _, session = bluesky_session(account)
    return "@" + session["handle"]


# ---------------------------------------------------------------------------
# Mastodon
# ---------------------------------------------------------------------------

def mastodon_settings(account):
    env = account["env"]
    instance = os.environ.get(f"{env}_INSTANCE")
    token = os.environ.get(f"{env}_TOKEN")
    if not instance or not token:
        raise NotSetUp(f"{env}_INSTANCE and {env}_TOKEN are not both set")
    if not instance.startswith("http"):
        instance = "https://" + instance
    return instance.rstrip("/"), token


def publish_mastodon(app, account, row, media):
    instance, token = mastodon_settings(account)
    payload = {"status": row.text, "visibility": "public"}
    if media:
        body, content_type = multipart({}, "file", media)
        status, _, data = call(
            "Mastodon media upload", "POST", f"{instance}/api/v2/media",
            {**bearer(token), "Content-Type": content_type}, body,
        )
        attachment = json.loads(data.decode("utf-8"))
        # A 202 means the server is still processing the file.
        waited = 0
        while status == 202 and waited < 90:
            time.sleep(3)
            waited += 3
            status, _, _ = call("Mastodon media", "GET", f"{instance}/api/v1/media/{attachment['id']}", bearer(token))
        if status == 202:
            raise PosterError("Mastodon was still processing the media after 90 seconds")
        payload["media_ids"] = [attachment["id"]]
    # The key makes a repeated request return the first post, not a second one.
    data = call_json(
        "Mastodon", "POST", f"{instance}/api/v1/statuses",
        {**bearer(token), "Idempotency-Key": row.key}, payload=payload,
    )
    return {"id": data.get("id"), "url": data.get("url")}


def check_mastodon(app, account):
    instance, token = mastodon_settings(account)
    data = call_json("Mastodon", "GET", f"{instance}/api/v1/accounts/verify_credentials", bearer(token))
    return "@" + data.get("acct", "signed in")


# ---------------------------------------------------------------------------
# Discord (one webhook per channel)
# ---------------------------------------------------------------------------

def discord_webhook(account):
    url = os.environ.get(f"{account['env']}_WEBHOOK")
    if not url:
        raise NotSetUp(f"{account['env']}_WEBHOOK is not set")
    return url


def publish_discord(app, account, row, media):
    url = discord_webhook(account)
    target = url + ("&" if "?" in url else "?") + "wait=true"
    # An empty parse list stops the text from pinging everyone by accident.
    payload = {"content": row.text, "allowed_mentions": {"parse": []}}
    if media:
        body, content_type = multipart({"payload_json": json.dumps(payload)}, "files[0]", media)
        data = call_json("Discord", "POST", target, {"Content-Type": content_type}, body)
    else:
        data = call_json("Discord", "POST", target, payload=payload)
    return {"id": data.get("id"), "url": None}


def check_discord(app, account):
    data = call_json("Discord", "GET", discord_webhook(account))
    return f"webhook {data.get('name', 'found')}"


PUBLISHERS = {
    "x": publish_x,
    "linkedin": publish_linkedin,
    "bluesky": publish_bluesky,
    "mastodon": publish_mastodon,
    "discord": publish_discord,
}
CHECKERS = {
    "x": check_x,
    "linkedin": check_linkedin,
    "bluesky": check_bluesky,
    "mastodon": check_mastodon,
    "discord": check_discord,
}


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

def one_line(text, width=60):
    flat = " ".join(text.split())
    return flat if len(flat) <= width else flat[: width - 1] + "…"


def show_rows(app, path, rows, approvals, ledger):
    print(path.name)
    print(f"{'#':>3}  {'when':<16}  {'platform':<9}  {'account':<16}  {'state':<10}  {'len':>4}  text")
    notes = []
    for row in rows:
        state, detail = app.assess(row, approvals, ledger)
        when = row.when.strftime("%a %d %b %H:%M") if row.when else "unreadable"
        length = text_length(row.platform, row.text)
        print(
            f"{row.number:>3}  {when:<16}  {row.platform:<9}  {row.account[:16]:<16}  {state:<10}  "
            f"{length:>4}  {one_line(row.text, 50)}"
        )
        if detail and state not in ("posted",):
            notes.append(f"  row {row.number} {state}, {detail}")
        if state == "posted" and detail:
            notes.append(f"  row {row.number} posted at {detail}")
    if notes:
        print()
        print("\n".join(notes))


def cmd_list(app, args):
    approvals, ledger = load_json(app.approvals_path, {}), load_json(app.ledger_path, {})
    files = app.csv_files() if args.all else [app.pick_file(args.file)]
    if not files:
        raise PosterError(f"there are no CSV files in {app.posts_dir}")
    for index, path in enumerate(files):
        if index:
            print()
        show_rows(app, path, read_rows(path), approvals, ledger)
    return 0


def parse_ids(text):
    try:
        return {int(part) for part in text.replace(" ", "").split(",") if part}
    except ValueError:
        raise PosterError("row numbers must be whole numbers separated by commas") from None


def approve_row(app, approvals, path, row):
    approvals[row.key] = {
        "approved_at": dt.datetime.now().isoformat(timespec="seconds"),
        "file": path.name,
        "row": row.number,
        "summary": one_line(row.text, 60),
    }


def cmd_approve(app, args):
    path = app.pick_file(args.file)
    approvals, ledger = load_json(app.approvals_path, {}), load_json(app.ledger_path, {})
    wanted = None if args.all else parse_ids(args.ids or "")
    if wanted is not None and not wanted:
        raise PosterError("give --all or --ids with row numbers")
    done, skipped = 0, []
    for row in read_rows(path):
        if wanted is not None and row.number not in wanted:
            continue
        state, detail = app.assess(row, approvals, ledger)
        if state == "unapproved":
            approve_row(app, approvals, path, row)
            done += 1
        elif wanted is not None or state == "blocked":
            skipped.append(f"  row {row.number} was left as {state}" + (f", {detail}" if detail else ""))
    save_json(app.approvals_path, approvals)
    app.log(f"approved {done} rows in {path.name}")
    print(f"Approved {done} rows in {path.name}.")
    if skipped:
        print("\n".join(skipped))
    return 0


def cmd_unapprove(app, args):
    path = app.pick_file(args.file)
    approvals = load_json(app.approvals_path, {})
    wanted = None if args.all else parse_ids(args.ids or "")
    removed = 0
    for row in read_rows(path):
        if (wanted is None or row.number in wanted) and approvals.pop(row.key, None):
            removed += 1
    save_json(app.approvals_path, approvals)
    print(f"Removed the approval from {removed} rows in {path.name}.")
    return 0


def cmd_review(app, args):
    path = app.pick_file(args.file)
    approvals, ledger = load_json(app.approvals_path, {}), load_json(app.ledger_path, {})
    pending = [row for row in read_rows(path) if app.assess(row, approvals, ledger)[0] == "unapproved"]
    if not pending:
        print(f"Nothing in {path.name} is waiting for approval.")
        return 0
    approve_rest, done = False, 0
    for position, row in enumerate(pending, start=1):
        print()
        print("-" * 72)
        when = row.when.strftime("%A %d %B at %H:%M")
        print(f"Post {position} of {len(pending)}. Row {row.number}, {row.platform} as {row.account}, {when}")
        print(f"Counts as {text_length(row.platform, row.text)} of {TEXT_LIMITS[row.platform]} characters.")
        if row.media:
            print(f"Media file {row.media}")
        if row.link:
            print(f"Link note {row.link}")
        print()
        print(row.text)
        print()
        answer = "y" if approve_rest else input("Approve this post? y for yes, n for no, a for all the rest, q to stop. ").strip().lower()
        if answer == "q":
            break
        if answer == "a":
            approve_rest, answer = True, "y"
        if answer == "y":
            approve_row(app, approvals, path, row)
            done += 1
    save_json(app.approvals_path, approvals)
    app.log(f"approved {done} rows in {path.name} by review")
    print()
    print(f"Approved {done} of {len(pending)} posts.")
    return 0


def cmd_run(app, args):
    counts = collections.Counter()
    failed_now = 0
    with Lock(app.posts_dir / "poster.lock"):
        approvals, ledger = load_json(app.approvals_path, {}), load_json(app.ledger_path, {})
        for path in app.csv_files():
            for row in read_rows(path):
                state, _ = app.assess(row, approvals, ledger)
                counts[state] += 1
                if state != "due":
                    continue
                account = app.find_account(row.platform, row.account)
                label = f"{row.platform} as {row.account}"
                if not args.live:
                    print(f"Would post to {label} from {path.name} row {row.number}.")
                    print("    " + row.text.replace("\n", "\n    "))
                    continue
                base = {
                    "at": dt.datetime.now().isoformat(timespec="seconds"),
                    "platform": row.platform,
                    "account": row.account,
                    "file": path.name,
                    "row": row.number,
                }
                # Written before the send, so a crash can never lead to a second post.
                ledger[row.key] = {"state": "sending", **base}
                save_json(app.ledger_path, ledger)
                try:
                    result = PUBLISHERS[row.platform](app, account, row, app.media_path(row))
                    ledger[row.key] = {"state": "posted", **base, **result}
                    where = result.get("url") or result.get("id") or ""
                    app.log(f"posted {label} {path.name} row {row.number} {where}")
                    print(f"Posted to {label}. {where}".rstrip())
                    if row.platform == "linkedin" and row.link:
                        print(f"    Remember to add {row.link} as the first comment.")
                except Exception as error:
                    message = str(error) if isinstance(error, PosterError) else f"{type(error).__name__} {error}"
                    ledger[row.key] = {"state": "failed", **base, "error": message[:400]}
                    failed_now += 1
                    app.log(f"failed {label} {path.name} row {row.number} {message[:400]}")
                    print(f"Failed to post to {label}. {message}")
                    print("    It will not be tried again on its own. Look at the account first, then use retry or mark-posted.")
                save_json(app.ledger_path, ledger)
    order = ("due", "waiting", "unapproved", "blocked", "missed", "failed", "unknown", "posted", "manual")
    summary = ", ".join(f"{counts[name]} {name}" for name in order if counts[name])
    mode = "Live run" if args.live else "Dry run, nothing was sent"
    print(f"{mode}. Rows before this run were {summary or 'none'}.")
    return 1 if failed_now else 0


def cmd_retry(app, args):
    path = app.pick_file(args.file)
    ledger = load_json(app.ledger_path, {})
    wanted, cleared = parse_ids(args.ids), 0
    for row in read_rows(path):
        entry = ledger.get(row.key)
        if row.number in wanted and entry and entry.get("state") in ("failed", "sending"):
            del ledger[row.key]
            cleared += 1
    save_json(app.ledger_path, ledger)
    print(f"Cleared {cleared} rows in {path.name}. They will be sent on the next live run if still due.")
    return 0


def cmd_mark_posted(app, args):
    path = app.pick_file(args.file)
    ledger = load_json(app.ledger_path, {})
    wanted, marked = parse_ids(args.ids), 0
    for row in read_rows(path):
        if row.number in wanted:
            ledger[row.key] = {
                "state": "posted",
                "at": dt.datetime.now().isoformat(timespec="seconds"),
                "platform": row.platform,
                "account": row.account,
                "file": path.name,
                "row": row.number,
                "id": "marked by hand",
            }
            marked += 1
    save_json(app.ledger_path, ledger)
    print(f"Marked {marked} rows in {path.name} as posted.")
    return 0


def cmd_check(app, args):
    accounts = app.config.get("accounts", [])
    if not accounts:
        raise PosterError("no accounts are listed in poster.config.json")
    bad = 0
    for account in accounts:
        label = f"{account['platform']} {account['names'][0]}"
        try:
            print(f"ok       {label:<28} {CHECKERS[account['platform']](app, account)}")
        except NotSetUp as error:
            print(f"not set  {label:<28} {error}")
        except PosterError as error:
            bad += 1
            print(f"not ok   {label:<28} {error}")
        except (KeyError, ValueError) as error:
            bad += 1
            print(f"not ok   {label:<28} unexpected answer, {type(error).__name__} {error}")
    return 1 if bad else 0


def cmd_auth(app, args):
    if args.platform != "x":
        raise PosterError("only X needs this step, the other platforms use values from the .env file")
    account = app.find_account("x", args.account)
    if not account:
        raise PosterError(f"no X account named {args.account} is listed in poster.config.json")
    username = auth_x(app, account)
    print(f"Authorized. Posts for {account['names'][0]} will go out as @{username}.")
    print("If that is the wrong account, sign in to the right one in the browser and run this again.")
    return 0


def build_parser():
    parser = argparse.ArgumentParser(
        prog="poster",
        description="Publish approved rows from the weekly drafts CSV. Nothing is sent without --live.",
    )
    parser.add_argument("--config", help="path to poster.config.json")
    parser.add_argument("--posts-dir", help="folder that holds the weekly CSV files")
    parser.add_argument("--now", help="pretend it is this local time, as YYYY-MM-DDTHH:MM, for testing")
    commands = parser.add_subparsers(dest="command", required=True)

    def with_file(sub):
        sub.add_argument("file", nargs="?", help="CSV file name, the newest one if left out")
        return sub

    listing = with_file(commands.add_parser("list", help="show every row and its state"))
    listing.add_argument("--all", action="store_true", help="show every CSV file")
    listing.set_defaults(handler=cmd_list)

    with_file(commands.add_parser("review", help="read each waiting post and approve or skip it")).set_defaults(handler=cmd_review)

    approve = with_file(commands.add_parser("approve", help="approve rows without reading them one by one"))
    approve.add_argument("--all", action="store_true", help="approve every row that is ready")
    approve.add_argument("--ids", help="row numbers, separated by commas")
    approve.set_defaults(handler=cmd_approve)

    unapprove = with_file(commands.add_parser("unapprove", help="take approvals back"))
    unapprove.add_argument("--all", action="store_true")
    unapprove.add_argument("--ids", default="")
    unapprove.set_defaults(handler=cmd_unapprove)

    run = commands.add_parser("run", help="send approved rows that are due")
    run.add_argument("--live", action="store_true", help="really publish, without this it is a dry run")
    run.set_defaults(handler=cmd_run)

    retry = with_file(commands.add_parser("retry", help="clear a failed row so it can be sent again"))
    retry.add_argument("--ids", required=True)
    retry.set_defaults(handler=cmd_retry)

    marked = with_file(commands.add_parser("mark-posted", help="record rows you posted by hand"))
    marked.add_argument("--ids", required=True)
    marked.set_defaults(handler=cmd_mark_posted)

    commands.add_parser("check", help="test every account without posting").set_defaults(handler=cmd_check)

    auth = commands.add_parser("auth", help="one time sign in for an X account")
    auth.add_argument("platform", choices=["x"])
    auth.add_argument("account", help="account name from poster.config.json")
    auth.set_defaults(handler=cmd_auth)
    return parser


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    args = build_parser().parse_args(argv)
    load_env(HERE / ".env")
    now = None
    if args.now:
        try:
            now = dt.datetime.fromisoformat(args.now)
        except ValueError:
            print("The --now value could not be read.", file=sys.stderr)
            return 2
    try:
        app = App(config_path=args.config, posts_dir=args.posts_dir, now=now)
        return args.handler(app, args)
    except PosterError as error:
        print(f"Stopped. {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
