"""Accounts, organisations, browser sessions and access tokens.

Passwords are stored as scrypt hashes. Sessions and tokens are long random strings; only their
SHA-256 is stored, so a copy of the database does not let anyone log in.
"""

import base64
import hashlib
import hmac
import re
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone

from .gitio import HangarError
from .local import now

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL UNIQUE COLLATE NOCASE,
    password TEXT NOT NULL,
    admin INTEGER NOT NULL, created TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS sessions (
    hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL, expires TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS tokens (
    id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, name TEXT NOT NULL,
    hash TEXT NOT NULL UNIQUE, created TEXT NOT NULL, last_used TEXT);
CREATE TABLE IF NOT EXISTS orgs (
    id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL UNIQUE COLLATE NOCASE,
    created TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS org_members (
    org_id INTEGER NOT NULL, user_id INTEGER NOT NULL, role TEXT NOT NULL,
    PRIMARY KEY (org_id, user_id));
"""

SESSION_DAYS = 7
MIN_PASSWORD = 10
MAX_PASSWORD = 200
ORG_ROLES = ("owner", "member")
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}")
# One of the settings OWASP lists for scrypt. Each hash records its own, so this can be raised.
_SCRYPT = {"n": 2 ** 14, "r": 8, "p": 5}
_WINDOW = 300  # seconds
_LIMITS = {"name": 5, "address": 30}  # failed logins allowed inside the window


def _hash_password(password, salt=None, cost=None):
    """scrypt$n$r$p$salt$digest"""
    salt = salt or secrets.token_bytes(16)
    cost = cost or _SCRYPT
    digest = hashlib.scrypt(password.encode(), salt=salt, dklen=32, maxmem=2 ** 28, **cost)
    return "$".join(["scrypt", str(cost["n"]), str(cost["r"]), str(cost["p"]),
                     base64.b64encode(salt).decode(), base64.b64encode(digest).decode()])


def _password_matches(password, stored):
    _, n, r, p, salt, _ = stored.split("$")
    cost = {"n": int(n), "r": int(r), "p": int(p)}
    return hmac.compare_digest(_hash_password(password, base64.b64decode(salt), cost), stored)


# Checked when the account does not exist, so that both answers take the same time.
_DUMMY = _hash_password(secrets.token_urlsafe(16))


def _digest(secret):
    return hashlib.sha256(secret.encode()).hexdigest()


def _public(row):
    return {"id": row["id"], "name": row["name"], "admin": bool(row["admin"])}


def check_password(password):
    if not isinstance(password, str) or not MIN_PASSWORD <= len(password) <= MAX_PASSWORD:
        raise HangarError(f"a password needs at least {MIN_PASSWORD} characters "
                          f"and at most {MAX_PASSWORD}")
    return password


def _check_name(db, name):
    """Users and organisations share one set of names, so an owner is never ambiguous."""
    if not isinstance(name, str) or not _NAME.fullmatch(name):
        raise HangarError("a name is 1 to 39 letters, digits or hyphens, "
                          "and does not start with a hyphen")
    if db.execute("SELECT 1 FROM users WHERE name=? UNION SELECT 1 FROM orgs WHERE name=?",
                  (name, name)).fetchone():
        raise HangarError(f"a user or organisation named {name} already exists", 409)


class Auth:
    def __init__(self, forge):
        self.forge = forge
        self._failures = {}  # (kind, value) -> times of recent attempts
        self._lock = threading.Lock()
        with forge._db() as db:
            db.executescript(SCHEMA)

    # Accounts

    def _user(self, db, name):
        row = db.execute("SELECT * FROM users WHERE name=?", (name,)).fetchone()
        if not row:
            raise HangarError(f"no such user: {name}", 404)
        return row

    def add_user(self, name, password, admin=False):
        stored = _hash_password(check_password(password))
        with self.forge._db(write=True) as db:
            _check_name(db, name)
            db.execute("INSERT INTO users (name, password, admin, created) VALUES (?,?,?,?)",
                       (name, stored, int(bool(admin)), now()))

    def has_users(self):
        with self.forge._db() as db:
            return db.execute("SELECT 1 FROM users LIMIT 1").fetchone() is not None

    def list_users(self):
        with self.forge._db() as db:
            rows = db.execute("SELECT * FROM users ORDER BY name").fetchall()
        return [{**_public(r), "created": r["created"]} for r in rows]

    def set_password(self, name, password):
        stored = _hash_password(check_password(password))
        with self.forge._db(write=True) as db:
            user = self._user(db, name)
            db.execute("UPDATE users SET password=? WHERE id=?", (stored, user["id"]))
            db.execute("DELETE FROM sessions WHERE user_id=?", (user["id"],))

    def remove_user(self, name):
        with self.forge._db(write=True) as db:
            user = self._user(db, name)
            # Their repositories lose their owner and become server administrators' only.
            db.execute("UPDATE repos SET owner_user=NULL WHERE owner_user=?", (user["id"],))
            for table in ("sessions", "tokens", "org_members", "collaborators", "stars",
                          "workspaces"):
                db.execute(f"DELETE FROM {table} WHERE user_id=?", (user["id"],))
            db.execute("DELETE FROM users WHERE id=?", (user["id"],))

    # Organisations

    def _org(self, db, name):
        row = db.execute("SELECT * FROM orgs WHERE name=?", (name,)).fetchone()
        if not row:
            raise HangarError(f"no such organisation: {name}", 404)
        return row

    def create_org(self, name, owner):
        with self.forge._db(write=True) as db:
            _check_name(db, name)
            user = self._user(db, owner)
            number = db.execute("INSERT INTO orgs (name, created) VALUES (?,?)",
                                (name, now())).lastrowid
            db.execute("INSERT INTO org_members VALUES (?,?,'owner')", (number, user["id"]))

    def org(self, name):
        with self.forge._db() as db:
            org = self._org(db, name)
            members = [dict(r) for r in db.execute(
                "SELECT u.name AS user, m.role FROM org_members m JOIN users u ON u.id=m.user_id "
                "WHERE m.org_id=? ORDER BY u.name", (org["id"],))]
        return {"name": org["name"], "members": members}

    def list_orgs(self, user=None):
        """All organisations, or the ones `user` belongs to (all of them for an administrator)."""
        with self.forge._db() as db:
            rows = db.execute(
                "SELECT o.name, m.role FROM orgs o LEFT JOIN org_members m "
                "ON m.org_id=o.id AND m.user_id=? ORDER BY o.name", (user["id"] if user else 0,))
            return [dict(r) for r in rows if not user or user["admin"] or r["role"]]

    def org_role(self, name, user_id):
        with self.forge._db() as db:
            row = db.execute("SELECT role FROM org_members WHERE org_id=? AND user_id=?",
                             (self._org(db, name)["id"], user_id)).fetchone()
        return row["role"] if row else None

    def _keep_an_owner(self, db, org, user):
        owners = [r[0] for r in db.execute(
            "SELECT user_id FROM org_members WHERE org_id=? AND role='owner'", (org["id"],))]
        if owners == [user["id"]]:
            raise HangarError(f"{user['name']} is the last owner of {org['name']}")

    def set_member(self, org, name, role):
        if role not in ORG_ROLES:
            raise HangarError("an organisation role is owner or member")
        with self.forge._db(write=True) as db:
            org, user = self._org(db, org), self._user(db, name)
            if role != "owner":
                self._keep_an_owner(db, org, user)
            db.execute("INSERT OR REPLACE INTO org_members VALUES (?,?,?)",
                       (org["id"], user["id"], role))

    def remove_member(self, org, name):
        with self.forge._db(write=True) as db:
            org, user = self._org(db, org), self._user(db, name)
            self._keep_an_owner(db, org, user)
            if not db.execute("DELETE FROM org_members WHERE org_id=? AND user_id=?",
                              (org["id"], user["id"])).rowcount:
                raise HangarError(f"{name} is not a member", 404)

    # Logging in

    def _count(self, keys):
        """Record an attempt, or refuse it if there have been too many."""
        cutoff = time.monotonic() - _WINDOW
        with self._lock:
            if len(self._failures) > 1000:  # forget old names, so that guessing cannot fill memory
                self._failures = {k: v for k, v in self._failures.items() if v and v[-1] > cutoff}
            recent = {key: [t for t in self._failures.get(key, ()) if t > cutoff] for key in keys}
            if any(len(times) >= _LIMITS[key[0]] for key, times in recent.items()):
                raise HangarError("too many attempts; try again in a few minutes", 429)
            for key, times in recent.items():
                self._failures[key] = [*times, time.monotonic()]

    def login(self, name, password, address):
        """Return (user, session secret)."""
        wrong = HangarError("wrong user name or password", 401)
        if not isinstance(name, str) or not isinstance(password, str) or len(password) > MAX_PASSWORD:
            raise wrong
        key = ("name", name.lower()[:40])
        self._count([key, ("address", address)])
        with self.forge._db() as db:
            row = db.execute("SELECT * FROM users WHERE name=?", (name,)).fetchone()
        if not _password_matches(password, row["password"] if row else _DUMMY) or not row:
            raise wrong
        with self._lock:  # a success clears the name, and is not counted against the address
            self._failures.pop(key, None)
            if self._failures.get(("address", address)):
                self._failures[("address", address)].pop()
        session = secrets.token_urlsafe(32)
        expires = datetime.now(timezone.utc) + timedelta(days=SESSION_DAYS)
        with self.forge._db(write=True) as db:
            db.execute("DELETE FROM sessions WHERE expires<=?", (now(),))
            db.execute("INSERT INTO sessions VALUES (?,?,?)",
                       (_digest(session), row["id"], expires.strftime("%Y-%m-%dT%H:%M:%SZ")))
        return _public(row), session

    def logout(self, session):
        with self.forge._db(write=True) as db:
            db.execute("DELETE FROM sessions WHERE hash=?", (_digest(session),))

    def user_for_session(self, session):
        with self.forge._db() as db:
            row = db.execute(
                "SELECT users.* FROM sessions JOIN users ON users.id=sessions.user_id "
                "WHERE sessions.hash=? AND sessions.expires>?", (_digest(session), now())).fetchone()
        return _public(row) if row else None

    # Access tokens, for git and scripts

    def create_token(self, name, label):
        """Return the new token. It is shown once and cannot be read back."""
        if not isinstance(label, str) or not 0 < len(label.strip()) <= 100:
            raise HangarError("give the token a name of up to 100 characters")
        token = "hgr_" + secrets.token_urlsafe(32)
        with self.forge._db(write=True) as db:
            db.execute("INSERT INTO tokens (user_id, name, hash, created) VALUES (?,?,?,?)",
                       (self._user(db, name)["id"], label.strip(), _digest(token), now()))
        return token

    def list_tokens(self, name):
        with self.forge._db() as db:
            rows = db.execute("SELECT id, name, created, last_used FROM tokens WHERE user_id=? "
                              "ORDER BY id", (self._user(db, name)["id"],))
            return [dict(r) for r in rows]

    def revoke_token(self, name, number):
        with self.forge._db(write=True) as db:
            gone = db.execute("DELETE FROM tokens WHERE id=? AND user_id=?",
                              (int(number), self._user(db, name)["id"])).rowcount
        if not gone:
            raise HangarError(f"no such token: {number}", 404)

    def user_for_token(self, token):
        with self.forge._db() as db:
            row = db.execute(
                "SELECT users.*, tokens.id AS token_id, tokens.last_used FROM tokens "
                "JOIN users ON users.id=tokens.user_id WHERE tokens.hash=?",
                (_digest(token),)).fetchone()
        if not row:
            return None
        today = now()[:10]
        if (row["last_used"] or "")[:10] != today:  # once a day is enough, and saves writes
            with self.forge._db(write=True) as db:
                db.execute("UPDATE tokens SET last_used=? WHERE id=?", (now(), row["token_id"]))
        return _public(row)
