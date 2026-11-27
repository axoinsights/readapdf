# SPDX-License-Identifier: AGPL-3.0-or-later
"""TTS worker: bind guard and error hygiene (no model needed)."""

from __future__ import annotations

import numpy as np
import pytest

import tts_worker


@pytest.mark.parametrize("host", ["127.0.0.1", "::1", "localhost"])
def test_check_bind_allows_loopback_without_token(host):
    assert tts_worker.check_bind(host, "", "") is None


def test_check_bind_refuses_open_bind_without_token():
    message = tts_worker.check_bind("0.0.0.0", "", "")
    assert message and "TTS_WORKER_TOKEN" in message


def test_check_bind_allows_open_bind_with_token_or_explicit_opt_out():
    assert tts_worker.check_bind("0.0.0.0", "s3cret", "") is None
    assert tts_worker.check_bind("0.0.0.0", "", "1") is None
    assert tts_worker.check_bind("0.0.0.0", "", "0") is not None


class _Boom:
    def synthesize_with_timings(self, text, voice, lang):
        raise RuntimeError("secret path /srv/models/x leaked")


class _Fine:
    def synthesize_with_timings(self, text, voice, lang):
        return np.zeros(240, dtype=np.int16), 24000, [("hi", 0.0, 0.1)]


def test_500_reply_hides_exception_message(monkeypatch):
    monkeypatch.setattr(tts_worker, "TOKEN", "")
    monkeypatch.setattr(tts_worker, "_get", lambda: _Boom())
    reply = tts_worker.app.test_client().post("/synthesize", json={"text": "hello"})
    assert reply.status_code == 500
    body = reply.get_json()
    assert body == {"error": "synthesis failed", "type": "RuntimeError"}
    assert "secret" not in reply.get_data(as_text=True)


def test_token_is_enforced_and_health_stays_open(monkeypatch):
    monkeypatch.setattr(tts_worker, "TOKEN", "s3cret")
    monkeypatch.setattr(tts_worker, "_get", lambda: _Fine())
    client = tts_worker.app.test_client()
    assert client.get("/health").status_code == 200
    assert client.post("/synthesize", json={"text": "hello"}).status_code == 401
    ok = client.post("/synthesize", json={"text": "hello"}, headers={"X-TTS-Token": "s3cret"})
    assert ok.status_code == 200 and ok.get_json()["sample_rate"] == 24000
