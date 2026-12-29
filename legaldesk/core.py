"""Database, encrypted storage, security helpers and HTML sanitiser."""
import base64
import hashlib
import hmac
import html
import os
import secrets
import sqlite3
import struct
import time
from functools import wraps
from html.parser import HTMLParser
from pathlib import Path

from cryptography.fernet import Fernet
from flask import abort, current_app, g, redirect, request, session, url_for

from . import pg

IntegrityError = (sqlite3.IntegrityError, pg.IntegrityError)

SCHEMA = """
CREATE TABLE IF NOT EXISTS firms(id INTEGER PRIMARY KEY, name TEXT NOT NULL,
  suspended INTEGER NOT NULL DEFAULT 0, paid_until REAL NOT NULL DEFAULT 0,
  ai_enabled INTEGER NOT NULL DEFAULT 0, created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, firm_id INTEGER NOT NULL REFERENCES firms(id),
  name TEXT NOT NULL, email TEXT NOT NULL UNIQUE COLLATE NOCASE, pw TEXT NOT NULL,
  role TEXT NOT NULL CHECK(role IN ('owner','member')), disabled INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS invites(token_hash TEXT PRIMARY KEY, firm_id INTEGER NOT NULL REFERENCES firms(id),
  email TEXT NOT NULL, expires REAL NOT NULL);
CREATE TABLE IF NOT EXISTS matters(id INTEGER PRIMARY KEY, firm_id INTEGER NOT NULL REFERENCES firms(id),
  name TEXT NOT NULL, reference TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS documents(id INTEGER PRIMARY KEY, firm_id INTEGER NOT NULL REFERENCES firms(id),
  matter_id INTEGER REFERENCES matters(id), title TEXT NOT NULL,
  kind TEXT NOT NULL CHECK(kind IN ('pdf','opinion')), updated REAL NOT NULL, deleted INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS ix_docs ON documents(firm_id, deleted, updated);
CREATE TABLE IF NOT EXISTS versions(id INTEGER PRIMARY KEY, document_id INTEGER NOT NULL REFERENCES documents(id),
  n INTEGER NOT NULL, blob TEXT NOT NULL, note TEXT NOT NULL, user_name TEXT NOT NULL, created REAL NOT NULL,
  UNIQUE(document_id, n));
CREATE TABLE IF NOT EXISTS payments(id INTEGER PRIMARY KEY, firm_id INTEGER NOT NULL REFERENCES firms(id),
  reference TEXT NOT NULL UNIQUE, amount INTEGER NOT NULL, currency TEXT NOT NULL, days INTEGER NOT NULL,
  status TEXT NOT NULL, method TEXT NOT NULL, created REAL NOT NULL, paid_at REAL);
CREATE TABLE IF NOT EXISTS admins(id INTEGER PRIMARY KEY, email TEXT NOT NULL UNIQUE COLLATE NOCASE,
  pw TEXT NOT NULL, totp TEXT NOT NULL, last_step INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS audit(id INTEGER PRIMARY KEY, firm_id INTEGER, actor TEXT NOT NULL,
  action TEXT NOT NULL, detail TEXT NOT NULL, ip TEXT NOT NULL, at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS attempts(key TEXT NOT NULL, at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS blobs(key TEXT PRIMARY KEY, data BLOB NOT NULL);
INSERT OR IGNORE INTO settings VALUES('price_minor','500'),('currency','USD'),('period_days','30');
"""


def _persisted(path: Path, make) -> bytes:
    if not path.exists():
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(make())
    return path.read_bytes()


def _postgres_schema() -> str:
    sql = (SCHEMA.replace("INTEGER PRIMARY KEY", "BIGSERIAL PRIMARY KEY").replace(" REAL ", " DOUBLE PRECISION ")
           .replace(" COLLATE NOCASE", "").replace(" BLOB ", " BYTEA ")
           .replace("INSERT OR IGNORE INTO settings VALUES('price_minor','500'),('currency','USD'),('period_days','30');",
                    "INSERT INTO settings VALUES('price_minor','500'),('currency','USD'),('period_days','30')"
                    " ON CONFLICT DO NOTHING;"))
    return "SELECT pg_advisory_xact_lock(727274);" + sql  # safe when several instances start at once


def _file_key(value: str) -> bytes:
    """Accept a Fernet key, or derive one from any long random string."""
    try:
        Fernet(value.encode())
        return value.encode()
    except ValueError:
        return base64.urlsafe_b64encode(hashlib.sha256(value.encode()).digest())


def init_storage(app):
    url = app.config.get("DATABASE_URL")
    if url:  # serverless hosting: nothing may depend on the local disk
        secret, key = os.environ.get("SECRET_KEY", ""), os.environ.get("FILE_KEY", "")
        if len(secret) < 32 or len(key) < 32:
            raise RuntimeError("Set SECRET_KEY and FILE_KEY to random strings of at least 32 characters.")
        app.config["SECRET_KEY"], app.config["FERNET"] = secret, Fernet(_file_key(key))
        con = pg.Connection(url)
        try:
            con.executescript(_postgres_schema())
        finally:
            con.close()
        return
    data = Path(app.config["DATA_DIR"])
    (data / "blobs").mkdir(parents=True, exist_ok=True)
    app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY") or _persisted(
        data / "session.key", lambda: secrets.token_bytes(32))
    key = os.environ.get("FILE_KEY", "")
    key = _file_key(key) if key else _persisted(data / "file.key", Fernet.generate_key)
    app.config["FERNET"] = Fernet(key)
    con = sqlite3.connect(data / "app.db")
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript(SCHEMA)
    con.close()


def db():
    if "db" not in g:
        if current_app.config.get("DATABASE_URL"):
            g.db = pg.Connection(current_app.config["DATABASE_URL"])
        else:
            g.db = sqlite3.connect(Path(current_app.config["DATA_DIR"]) / "app.db", timeout=15,
                                   isolation_level=None)
            g.db.row_factory = sqlite3.Row
            g.db.execute("PRAGMA foreign_keys=ON")
    return g.db


def one(sql, *args):
    return db().execute(sql, args).fetchone()


def all_(sql, *args):
    return db().execute(sql, args).fetchall()


def run(sql, *args):
    return db().execute(sql, args)


def setting(key):
    return one("SELECT value FROM settings WHERE key=?", key)["value"]


def put_blob(data: bytes) -> str:
    key = secrets.token_hex(20)
    sealed = current_app.config["FERNET"].encrypt(data)
    if current_app.config.get("DATABASE_URL"):
        run("INSERT INTO blobs(key,data) VALUES(?,?)", key, sealed)
    else:
        (Path(current_app.config["DATA_DIR"]) / "blobs" / key).write_bytes(sealed)
    return key


def get_blob(key: str) -> bytes:
    if current_app.config.get("DATABASE_URL"):
        raw = one("SELECT data FROM blobs WHERE key=?", key)["data"]
    else:
        raw = (Path(current_app.config["DATA_DIR"]) / "blobs" / key).read_bytes()
    return current_app.config["FERNET"].decrypt(raw)


def audit(action, detail="", firm_id=None, actor=None):
    if firm_id is None and g.get("user"):
        firm_id = g.user["firm_id"]
    if actor is None:
        actor = g.user["email"] if g.get("user") else "system"
    run("INSERT INTO audit(firm_id,actor,action,detail,ip,at) VALUES(?,?,?,?,?,?)",
        firm_id, actor, action, str(detail)[:300], request.remote_addr or "", time.time())


# ---------- security ----------
def csrf_token():
    if "csrf" not in session:
        session["csrf"] = secrets.token_urlsafe(24)
    return session["csrf"]


def check_csrf():
    if request.method in ("POST", "PUT", "DELETE") and request.endpoint != "site.webhook":
        sent = request.headers.get("X-CSRF") or request.form.get("csrf", "")
        if not hmac.compare_digest(sent.encode(), session.get("csrf", "-").encode()):
            abort(400, "Your session expired. Reload the page and try again.")


def throttle(key, limit=8, window=900):
    now = time.time()
    run("DELETE FROM attempts WHERE at < ?", now - 3600)
    if one("SELECT COUNT(*) c FROM attempts WHERE key=? AND at>?", key, now - window)["c"] >= limit:
        abort(429, "Too many attempts. Wait 15 minutes and try again.")
    run("INSERT INTO attempts VALUES(?,?)", key, now)


def totp_at(secret: str, step: int) -> str:
    mac = hmac.new(base64.b32decode(secret), struct.pack(">Q", step), hashlib.sha1).digest()
    off = mac[-1] & 15
    return f"{(struct.unpack('>I', mac[off:off + 4])[0] & 0x7fffffff) % 1_000_000:06d}"


def totp_step(secret: str, code: str, last_step: int):
    """Return the matching time step (never one already used), else None."""
    now = int(time.time() // 30)
    for step in (now - 1, now, now + 1):
        if step > last_step and hmac.compare_digest(totp_at(secret, step).encode(), code.strip().encode()):
            return step
    return None


def is_active(firm) -> bool:
    return not firm["suspended"] and firm["paid_until"] > time.time()


def login_required(paid=True):
    def deco(fn):
        @wraps(fn)
        def wrapper(*a, **kw):
            if not g.user:
                return redirect(url_for("site.login"))
            if g.firm["suspended"]:
                abort(403, "This account is suspended. Contact support.")
            if paid and not is_active(g.firm):
                return redirect(url_for("site.billing"))
            return fn(*a, **kw)
        return wrapper
    return deco


# ---------- HTML sanitiser for opinion text ----------
ALLOWED = {"h1", "h2", "h3", "p", "br", "strong", "b", "em", "i", "u", "s", "sup", "sub",
           "ul", "ol", "li", "table", "tbody", "thead", "tr", "td", "th", "blockquote", "div"}
DROP_CONTENT = {"script", "style", "iframe", "object", "template", "title"}


class _Cleaner(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out, self.stack, self.skip = [], [], 0

    def handle_starttag(self, tag, attrs):
        if tag in DROP_CONTENT:
            self.skip += 1
        if self.skip or tag not in ALLOWED:
            return
        if tag == "br":
            self.out.append("<br>")
            return
        tag = "p" if tag == "div" else tag
        style = (dict(attrs).get("style") or "").replace(" ", "").lower()
        align = next((a for a in ("center", "right", "justify") if f"text-align:{a}" in style), "")
        self.out.append(f'<{tag} style="text-align:{align}">' if align else f"<{tag}>")
        self.stack.append(tag)

    def handle_endtag(self, tag):
        if tag in DROP_CONTENT:
            self.skip = max(0, self.skip - 1)
            return
        tag = "p" if tag == "div" else tag
        if self.skip or tag not in self.stack:
            return
        while self.stack:
            top = self.stack.pop()
            self.out.append(f"</{top}>")
            if top == tag:
                break

    def handle_data(self, data):
        if not self.skip:
            self.out.append(html.escape(data, quote=False))


def sanitize(markup: str) -> str:
    p = _Cleaner()
    p.feed(markup or "")
    p.close()
    return "".join(p.out) + "".join(f"</{t}>" for t in reversed(p.stack))
