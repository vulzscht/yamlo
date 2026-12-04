"""Agent tokens: made by a person, kept as a hash, scoped, revocable, never
beside a person's header, never managing tokens; and with require_identity,
every request says who makes it."""

from dataclasses import replace

from fastapi.testclient import TestClient

from yamlo import db, tasks, tokens
from yamlo.web import create_app

ME = {"x-authentik-username": "alice"}


def make(client, name="agent", scope="write"):
    r = client.post("/api/v1/tokens", json={"name": name, "scope": scope}, headers=ME)
    assert r.status_code == 200, r.text
    return r.json()["token"]


def test_a_token_is_kept_as_its_hash_only(settings):
    client = TestClient(create_app(settings))
    tok = make(client)
    conn = db.connect(settings.app_db)
    row = conn.execute("SELECT * FROM tokens").fetchone()
    assert row["sha256"] == tokens.digest(tok) and tok not in str(dict(row))
    listed = client.get("/api/v1/tokens", headers=ME).json()
    assert listed[0]["name"] == "agent" and "sha256" not in listed[0] and "token" not in listed[0]
    assert client.post("/api/v1/tokens", json={"name": "agent"}, headers=ME).json()["rule"] == "bad-token-request"


def test_scopes_and_who(settings):
    client = TestClient(create_app(settings))
    write, read = make(client, "w", "write"), make(client, "r", "read")
    assert client.get("/api/v1/queue", headers={"authorization": f"Bearer {read}"}).status_code == 200
    r = client.post("/api/v1/scan", json={}, headers={"authorization": f"Bearer {read}"})
    assert (r.status_code, r.json()["rule"]) == (403, "read-only-token")
    r = client.post("/api/v1/scan", json={}, headers={"authorization": f"Bearer {write}"})
    assert r.status_code == 200
    conn = db.connect(settings.app_db)
    assert tasks.get(conn, r.json()["task"])["who"] == "token:w"
    assert conn.execute("SELECT last_used FROM tokens WHERE name = 'w'").fetchone()[0]


def test_a_token_never_manages_tokens_nor_reaches_the_pages(settings):
    client = TestClient(create_app(settings))
    tok = make(client)
    h = {"authorization": f"Bearer {tok}"}
    assert client.get("/api/v1/tokens", headers=h).json()["rule"] == "token-not-here"
    assert client.post("/api/v1/tokens", json={"name": "x"}, headers=h).status_code == 403
    assert client.delete("/api/v1/tokens/agent", headers={**h, "content-type": "application/json"}).status_code == 403
    assert client.get("/queue", headers=h).status_code == 403


def test_a_token_beside_a_persons_header_is_refused(settings):
    client = TestClient(create_app(settings))
    tok = make(client)
    r = client.get("/api/v1/queue", headers={"authorization": f"Bearer {tok}", **ME})
    assert (r.status_code, r.json()["rule"]) == (403, "token-with-sso")


def test_revoked_and_unknown_tokens_are_refused(settings):
    client = TestClient(create_app(settings))
    tok = make(client)
    r = client.delete("/api/v1/tokens/agent", headers={**ME, "content-type": "application/json"})
    assert r.json() == {"revoked": "agent"}
    for t in (tok, "yamlo_nope", "nope"):
        r = client.get("/api/v1/queue", headers={"authorization": f"Bearer {t}"})
        assert (r.status_code, r.json()["rule"]) == (401, "bad-token")


def test_require_identity(settings):
    client = TestClient(create_app(replace(settings, require_identity=True)))
    assert client.get("/healthz").text == "ok"
    r = client.get("/api/v1/queue")
    assert (r.status_code, r.json()["rule"]) == (401, "no-identity")
    assert client.get("/review").status_code == 401
    assert client.get("/api/v1/queue", headers=ME).status_code == 200
    tok = make(client)
    assert client.get("/api/v1/queue", headers={"authorization": f"Bearer {tok}"}).status_code == 200
