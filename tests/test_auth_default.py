# SPDX-License-Identifier: AGPL-3.0-or-later
"""Safe-by-default auth: ``auth.ensure_token`` decides the token at startup."""

from __future__ import annotations

import logging
import os
import stat

import pytest


@pytest.fixture()
def cfg(env, monkeypatch):
    import auth

    config = env["config"]
    monkeypatch.setattr(config, "PDF2AUDIO_API_TOKEN", "", raising=False)
    monkeypatch.setattr(config, "PDF2AUDIO_AUTH", "auto", raising=False)
    monkeypatch.setattr(config, "TOKEN_FILE", config.DATA_DIR / "api_token", raising=False)
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    return config, auth


@pytest.mark.parametrize("host", ["127.0.0.1", "::1", "localhost"])
def test_loopback_auto_has_no_token(cfg, host):
    config, auth = cfg
    assert auth.ensure_token(host) == ""
    assert not config.TOKEN_FILE.exists()
    assert not auth.enabled()


def test_open_bind_generates_token_file_mode_600(cfg):
    config, auth = cfg
    value = auth.ensure_token("0.0.0.0")
    assert len(value) >= 32
    assert config.PDF2AUDIO_API_TOKEN == value
    assert auth.enabled() and auth.token_source == "file"
    assert stat.S_IMODE(os.stat(config.TOKEN_FILE).st_mode) == 0o600
    assert config.TOKEN_FILE.read_text(encoding="utf-8").strip() == value


def test_second_call_reuses_the_file(cfg):
    config, auth = cfg
    first = auth.ensure_token("0.0.0.0")
    config.PDF2AUDIO_API_TOKEN = ""
    assert auth.ensure_token("0.0.0.0") == first


def test_env_token_wins_over_file(cfg):
    config, auth = cfg
    config.TOKEN_FILE.write_text("from-the-file\n", encoding="utf-8")
    config.PDF2AUDIO_API_TOKEN = "from-the-env"
    assert auth.ensure_token("0.0.0.0") == "from-the-env"
    assert auth.token_source == "env"


def test_auth_off_gives_no_token_on_open_bind(cfg, caplog):
    config, auth = cfg
    config.PDF2AUDIO_AUTH = "off"
    with caplog.at_level(logging.WARNING, logger="pdf2audio.auth"):
        assert auth.ensure_token("0.0.0.0") == ""
    assert "authentication is OFF" in caplog.text
    assert not config.TOKEN_FILE.exists()


def test_auth_on_forces_token_on_loopback(cfg):
    config, auth = cfg
    config.PDF2AUDIO_AUTH = "on"
    assert len(auth.ensure_token("127.0.0.1")) >= 32


def test_logs_and_self_check_never_contain_the_token(cfg, caplog, env):
    config, auth = cfg
    with caplog.at_level(logging.DEBUG):
        value = auth.ensure_token("0.0.0.0")
        lines = "\n".join(env["app"].self_check())
    assert value not in caplog.text
    assert value not in lines
    assert "auth on" in lines

