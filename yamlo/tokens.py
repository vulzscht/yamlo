"""Agent tokens: how a program (an agent, a script) uses the API without a
browser session.

A token has a name, a scope (`read`: GET only; `write`: the API's writes
too) and is stored as its sha256 only: the token itself is shown once, when
it is made. Tokens are made, listed and revoked only by a person, from a
signed-in session; a token can never manage tokens. No scope can delete: a
delete runs only from a person's session.

Who did what: a request with a token is `token:<name>` in every task and
event it creates.
"""

import hashlib
import secrets

from . import db, tasks

PREFIX = "yamlo_"
SCOPES = ("read", "write")


def digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def create(conn, name: str, scope: str, who: str = "") -> str:
    """A new token; the only time it is returned."""
    name = (name or "").strip()
    if not name or len(name) > 60 or not all(c.isalnum() or c in "-_." for c in name):
        raise ValueError("a name of 1-60 letters, digits, '-', '_' or '.'")
    if scope not in SCOPES:
        raise ValueError(f"scope is one of {', '.join(SCOPES)}")
    if conn.execute("SELECT 1 FROM tokens WHERE name = ? AND revoked IS NULL", (name,)).fetchone():
        raise ValueError(f"a token named {name} exists; revoke it first")
    token = PREFIX + secrets.token_urlsafe(32)
    conn.execute(
        "INSERT INTO tokens (name, sha256, scope, created, who) VALUES (?, ?, ?, ?, ?)",
        (name, digest(token), scope, db.now(), who),
    )
    tasks.event(conn, "token created", who, name=name, scope=scope)
    return token


def check(conn, token: str):
    """The token's row when it is valid (not revoked); None otherwise. Its
    last use is recorded."""
    if not token.startswith(PREFIX):
        return None
    row = conn.execute("SELECT * FROM tokens WHERE sha256 = ? AND revoked IS NULL", (digest(token),)).fetchone()
    if row is not None:
        conn.execute("UPDATE tokens SET last_used = ? WHERE id = ?", (db.now(), row["id"]))
    return row


def revoke(conn, name: str, who: str = "") -> bool:
    cur = conn.execute("UPDATE tokens SET revoked = ? WHERE name = ? AND revoked IS NULL", (db.now(), name))
    if cur.rowcount:
        tasks.event(conn, "token revoked", who, name=name)
    return bool(cur.rowcount)


def listing(conn) -> list[dict]:
    """Every token, without its hash."""
    return [
        {k: r[k] for k in ("name", "scope", "created", "who", "last_used", "revoked")}
        for r in conn.execute("SELECT * FROM tokens ORDER BY revoked IS NOT NULL, name, id")
    ]
