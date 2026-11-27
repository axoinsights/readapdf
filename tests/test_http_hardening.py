# SPDX-License-Identifier: AGPL-3.0-or-later
"""Security headers, path traversal on the audio route, upload handling and the configurable upload cap."""

from __future__ import annotations

from io import BytesIO

import pytest

from test_all import make_pdf

EXPECTED_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
    "X-Frame-Options": "DENY",
}


@pytest.mark.parametrize("path", ["/", "/api/v1/health"])
def test_security_headers_on_every_response(client, path):
    response = client.get(path)
    for name, value in EXPECTED_HEADERS.items():
        assert response.headers.get(name) == value, name
    csp = response.headers["Content-Security-Policy"]
    assert "default-src 'self'" in csp and "frame-ancestors 'none'" in csp
    assert "unsafe-inline" not in csp and "unsafe-eval" not in csp


def test_no_page_needs_inline_script_or_style(client, env):
    """The CSP forbids inline code, so rendered pages must not carry any."""
    import re

    book_id = env["store"].create_book("Pages", "p.pdf", "en", "af_heart")
    env["store"].finish_book(book_id, 1.0)
    for path in ("/", f"/book/{book_id}", "/login"):
        html = client.get(path).get_data(as_text=True)
        for tag in re.findall(r"<script\b[^>]*>", html):
            assert "src=" in tag or "application/json" in tag, f"{path}: inline script {tag}"
        assert "<style" not in html and " style=" not in html, f"{path}: inline style"


@pytest.mark.parametrize(
    "path",
    ["{id}/..%2f..%2fpdf2audio.db", "{id}/../../pdf2audio.db", "{id}/.hidden", "{id}/..%5c..%5cpdf2audio.db"],
)
def test_audio_route_refuses_traversal_and_dotfiles(client, env, path):
    book_id = env["store"].create_book("T", "t.pdf", "en", "af_heart")
    env["store"].finish_book(book_id, 1.0)
    (env["config"].book_audio_dir(book_id) / ".hidden").write_bytes(b"secret")
    assert client.get("/audio/" + path.format(id=book_id)).status_code == 404


def test_upload_filename_cannot_escape_the_upload_dir(client, env, tmp_path):
    pdf = make_pdf(tmp_path / "src.pdf", chapters=1)
    response = client.post(
        "/api/upload",
        data={"file": (BytesIO(pdf.read_bytes()), "../../evil.pdf"), "language": "en"},
        content_type="multipart/form-data",
    )
    assert response.status_code in (200, 201, 202)
    upload_dir = env["config"].UPLOAD_DIR.resolve()
    stored = list(upload_dir.iterdir())
    assert stored and all(p.resolve().parent == upload_dir for p in stored)
    assert not (upload_dir.parent.parent / "evil.pdf").exists()
    assert not any(p.name == "evil.pdf" for p in tmp_path.rglob("evil.pdf") if p != pdf)


def test_upload_limit_is_configurable_and_413_names_it(client, env, monkeypatch):
    monkeypatch.setitem(env["app"].app.config, "MAX_CONTENT_LENGTH", 2 * 1024 * 1024)
    big = b"%PDF-1.4\n" + b"x" * (3 * 1024 * 1024)
    response = client.post(
        "/api/upload", data={"file": (BytesIO(big), "big.pdf")}, content_type="multipart/form-data"
    )
    assert response.status_code == 413
    assert "2 MB" in response.get_json()["error"]


def test_max_upload_mb_setting_feeds_the_limit(tmp_path):
    """A fresh interpreter (own data dir) reads PDF2AUDIO_MAX_UPLOAD_MB into the Flask limit."""
    import os
    import subprocess
    import sys

    from test_all import ROOT

    env = dict(os.environ, PDF2AUDIO_DATA=str(tmp_path / "data"), PDF2AUDIO_TTS="dummy", PDF2AUDIO_MAX_UPLOAD_MB="7")
    out = subprocess.run(
        [sys.executable, "-c", "import app; print(app.app.config['MAX_CONTENT_LENGTH'])"],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=60, check=True,
    ).stdout.strip()
    assert out == str(7 * 1024 * 1024)


def test_footer_shows_version_and_source_link(client, env):
    html = client.get("/").get_data(as_text=True)
    assert f"v{env['config'].VERSION}" in html
    assert "Source</a>" in html and env["config"].PDF2AUDIO_SOURCE_URL in html
