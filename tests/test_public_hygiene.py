# SPDX-License-Identifier: AGPL-3.0-or-later
"""Regression guard: no private hostnames, addresses, paths or integrations in tracked files."""

import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

PATTERNS = [
    r"\b100\.(6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}\b",  # CGNAT / tailnet
    r"\b10\.11\.\d{1,3}\.\d{1,3}\b",
    r"/home/[a-z]",
    r"\blouink\b",
    r"gmail\.com",
    r"openclaw|molty|telegram",
    r"fedora-laptop|miniserver|clstr\d|hormiguero|webhost",
    r"tail[0-9a-f]{6}\.ts\.net",
    r"cuentosaxo",
    r"(?<!tesla )\bp40\b",
]
COMPILED = [re.compile(p, re.IGNORECASE) for p in PATTERNS]

SKIP_NAMES = {"tests/test_public_hygiene.py", "LICENSE", "THIRD_PARTY_NOTICES.md"}
SKIP_SUFFIXES = {".png", ".woff2", ".ico", ".jpg", ".gif"}


def _tracked_files() -> list[str]:
    try:
        out = subprocess.run(
            ["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, check=True, timeout=30
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    return [line for line in out.splitlines() if line]


def test_tracked_files_have_no_private_references():
    files = _tracked_files()
    if not files:
        pytest.skip("not a git checkout")
    offenders = []
    for name in files:
        if name in SKIP_NAMES or Path(name).suffix.lower() in SKIP_SUFFIXES:
            continue
        path = ROOT / name
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        for lineno, line in enumerate(text.splitlines(), 1):
            for rx in COMPILED:
                m = rx.search(line)
                if m:
                    offenders.append(f"{name}:{lineno}: {m.group(0)[:40]}")
    assert offenders == [], "private references found:\n" + "\n".join(offenders)
