# SPDX-License-Identifier: AGPL-3.0-or-later
"""Bearer-token / session auth (``PDF2AUDIO_API_TOKEN``)."""

from __future__ import annotations

import pytest


TOKEN = "s3cret-token"
BEARER = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture()
def secured(env, monkeypatch):
    import auth

    monkeypatch.setattr(env["config"], "PDF2AUDIO_API_TOKEN", TOKEN, raising=False)
    auth._failures.clear()
    bid = env["store"].create_book("Locked", "x.pdf", "en", "af_heart")
    env["store"].finish_book(bid, 1.0)
    (env["config"].book_audio_dir(bid) / "full.mp3").write_bytes(b"ID3" + b"\0" * 64)
    return bid


def test_auth_off_by_default(env, client):
    assert env["config"].PDF2AUDIO_API_TOKEN == ""
    assert client.get("/").status_code == 200
    assert client.get("/api/v1/books").status_code == 200
    assert any("auth OFF" in line for line in env["app"].self_check())


def test_api_requires_bearer_when_token_set(secured, client):
    r = client.get("/api/v1/books")
    assert r.status_code == 401
    assert r.get_json()["error"]["code"] == "unauthorized"
    assert r.headers["WWW-Authenticate"] == "Bearer"
    assert client.get("/api/books").status_code == 401
    page = client.get("/")
    assert page.status_code == 302 and page.headers["Location"].startswith("/login?next=")


def test_bearer_token_grants_access(secured, client):
    assert client.get("/api/v1/books", headers=BEARER).status_code == 200
    assert client.get("/", headers=BEARER).status_code == 200
    assert client.get(f"/audio/{secured}/full.mp3", headers=BEARER).status_code == 200
    # a bearer request needs no Origin header match: it carries no ambient credentials
    r = client.post("/api/position", json={"book_id": secured, "chapter_idx": 0, "position_s": 1},
                    headers={**BEARER, "Origin": "http://other.example"})
    assert r.status_code == 200


def test_wrong_token_is_401(secured, client):
    for header in ({"Authorization": "Bearer nope"}, {"Authorization": "Basic abc"}, {"Authorization": "Bearer "}):
        assert client.get("/api/v1/books", headers=header).status_code == 401
    assert client.get("/api/v1/books", headers={"Authorization": "Bearer nope"}).get_json()["error"]["code"] == "unauthorized"


def test_audio_requires_auth(secured, client):
    assert client.get(f"/audio/{secured}/full.mp3").status_code == 401
    assert client.get(f"/download/{secured}").status_code == 401
    assert client.post("/book/1/reprocess").status_code == 401


def test_login_sets_cookie_and_cookie_grants_audio(secured, client):
    bad = client.post("/login", data={"token": "wrong"})
    assert bad.status_code == 401
    ok = client.post("/login", data={"token": TOKEN, "next": f"/book/{secured}"})
    assert ok.status_code == 302 and ok.headers["Location"] == f"/book/{secured}"
    cookie = ok.headers["Set-Cookie"]
    assert cookie.startswith("p2a=") and "HttpOnly" in cookie and "SameSite=Lax" in cookie
    assert "Secure" not in cookie  # plain http in the test
    assert "Max-Age" in cookie or "Expires" in cookie
    assert client.get(f"/audio/{secured}/full.mp3").status_code == 200
    assert client.get("/api/v1/books").status_code == 200
    # an open redirect target is neutralised
    other = client.application.test_client()
    other.post("/login", data={"token": TOKEN, "next": "//evil.example/x"})
    assert other.post("/login", data={"token": TOKEN, "next": "https://evil.example"}).headers["Location"] == "/"


def test_cookie_is_invalidated_by_token_rotation(secured, client, env, monkeypatch):
    client.post("/login", data={"token": TOKEN})
    assert client.get("/api/v1/books").status_code == 200
    monkeypatch.setattr(env["config"], "PDF2AUDIO_API_TOKEN", "rotated", raising=False)
    assert client.get("/api/v1/books").status_code == 401


def test_health_is_public(secured, client):
    r = client.get("/api/v1/health")
    assert r.status_code == 200 and r.get_json()["ok"] is True
    assert client.get("/static/css/app.css").status_code == 200
    assert client.get("/manifest.webmanifest").status_code == 200
    assert client.get("/sw.js").status_code == 200
    assert client.get("/login").status_code == 200


def test_token_in_query_string_is_ignored(secured, client):
    for query in (f"?token={TOKEN}", f"?access_token={TOKEN}", f"?api_key={TOKEN}"):
        assert client.get("/api/v1/books" + query).status_code == 401


def test_login_rate_limited(secured, client):
    for _ in range(10):
        assert client.post("/login", data={"token": "wrong"}).status_code == 401
    assert client.post("/login", data={"token": "wrong"}).status_code == 429
    assert client.post("/login", data={"token": TOKEN}).status_code == 429  # even the right one waits
