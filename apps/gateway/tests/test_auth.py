import pytest

from gateway import auth
from gateway.store import Store

from conftest import PASSWORD, chat, signup


def test_password_hash_round_trip():
    stored = auth.hash_password("a long password")
    assert stored.startswith("scrypt$") and "a long password" not in stored
    assert auth.verify_password("a long password", stored)
    assert not auth.verify_password("another password", stored)
    assert not auth.verify_password("anything", None)  # password-less user can't log in
    assert not auth.verify_password("anything", "garbage")


def test_signup_open_issues_a_token(client):
    r = client.post("/v1/auth/signup", json={"email": " Ana@Example.com ", "password": PASSWORD, "device": "laptop"})
    assert r.status_code == 201
    body = r.json()
    assert body["token"].startswith("jcg_") and body["user"]["email"] == "ana@example.com"
    assert client.get("/v1/me", headers={"Authorization": f"Bearer {body['token']}"}).status_code == 200


@pytest.mark.parametrize("payload, code", [
    ({"email": "not-an-email", "password": PASSWORD}, "invalid_email"),
    ({"email": "a@b.co", "password": "short"}, "weak_password"),
])
def test_signup_validation(client, payload, code):
    r = client.post("/v1/auth/signup", json=payload)
    assert r.status_code == 400 and r.json()["error"]["code"] == code


def test_signup_duplicate_email(client):
    signup(client)
    r = client.post("/v1/auth/signup", json={"email": "ANA@example.com", "password": PASSWORD})
    assert r.status_code == 409 and r.json()["error"]["code"] == "email_taken"


def test_signup_closed(make):
    client, _ = make(signup="closed")
    r = client.post("/v1/auth/signup", json={"email": "a@b.co", "password": PASSWORD})
    assert r.status_code == 403 and r.json()["error"]["code"] == "signup_closed"


def test_signup_invite_codes_are_one_use(make):
    client, store = make(signup="invite")
    code = store.create_invites(1)[0]
    assert client.post("/v1/auth/signup", json={"email": "a@b.co", "password": PASSWORD}).json()["error"]["code"] == "invite_required"
    bad = client.post("/v1/auth/signup", json={"email": "a@b.co", "password": PASSWORD, "invite": "nope"})
    assert bad.status_code == 403 and bad.json()["error"]["code"] == "invalid_invite"
    assert client.post("/v1/auth/signup", json={"email": "a@b.co", "password": PASSWORD, "invite": code.upper()}).status_code == 201
    again = client.post("/v1/auth/signup", json={"email": "c@d.co", "password": PASSWORD, "invite": code})
    assert again.json()["error"]["code"] == "invalid_invite"
    assert store.user_by_email("c@d.co") is None  # the failed sign-up left nothing behind


def test_login_new_token_per_device_and_logout(client):
    first = signup(client)
    r = client.post("/v1/auth/login", json={"email": "ana@example.com", "password": PASSWORD, "device": "desktop"})
    assert r.status_code == 200
    second = r.json()["token"]
    assert second != first
    assert client.post("/v1/auth/logout", headers={"Authorization": f"Bearer {second}"}).json() == {"ok": True}
    assert client.get("/v1/me", headers={"Authorization": f"Bearer {second}"}).status_code == 401
    assert client.get("/v1/me", headers={"Authorization": f"Bearer {first}"}).status_code == 200  # other devices stay in


@pytest.mark.parametrize("email, password", [("ana@example.com", "wrong password!"), ("nobody@example.com", PASSWORD), ("", "")])
def test_login_failures_look_the_same(client, email, password):
    signup(client)
    r = client.post("/v1/auth/login", json={"email": email, "password": password})
    assert r.status_code == 401 and r.json()["error"]["code"] == "invalid_credentials"


def test_auth_attempts_are_rate_limited(make):
    client, _ = make(auth_per_minute=3)
    for _ in range(3):
        assert client.post("/v1/auth/login", json={"email": "x@y.co", "password": "wrong password"}).status_code == 401
    r = client.post("/v1/auth/login", json={"email": "x@y.co", "password": "wrong password"})
    assert r.status_code == 429 and int(r.headers["retry-after"]) >= 1


def test_tokens_and_disabled_users(make):
    client, store = make()
    token = signup(client)
    for header in ({}, {"Authorization": "Bearer jcg_unknown"}, {"Authorization": "Basic abc"}):
        r = client.post("/v1/chat/completions", json={"messages": [{"role": "user", "content": "x"}]}, headers=header)
        assert r.status_code == 401 and r.headers["www-authenticate"] == "Bearer"
    user, _ = store.user_by_email("ana@example.com")
    store.set_disabled(user.id, True)
    assert chat(client, token).status_code == 401  # disabling revoked the token
    r = client.post("/v1/auth/login", json={"email": "ana@example.com", "password": PASSWORD})
    assert r.status_code == 403 and r.json()["error"]["code"] == "account_disabled"


def test_store_keeps_only_hashes(tmp_path):
    store = Store(tmp_path / "g.db")
    user = store.create_user("a@b.co", auth.hash_password(PASSWORD))
    token = store.issue_token(user.id)
    code = store.create_invites(1)[0]
    store.close()
    raw = (tmp_path / "g.db").read_bytes() + (tmp_path / "g.db-wal").read_bytes() if (tmp_path / "g.db-wal").exists() else (tmp_path / "g.db").read_bytes()
    assert token.encode() not in raw and code.encode() not in raw and PASSWORD.encode() not in raw
    reopened = Store(tmp_path / "g.db")  # migrations are not re-run
    assert reopened.user_for_token(token).email == "a@b.co"


def test_store_refuses_a_newer_schema(tmp_path):
    import sqlite3
    db = sqlite3.connect(tmp_path / "g.db")
    db.execute("PRAGMA user_version = 99")
    db.close()
    with pytest.raises(RuntimeError, match="newer"):
        Store(tmp_path / "g.db")
