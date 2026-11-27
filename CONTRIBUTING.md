# Contributing

Thanks for helping. readapdf is a small self-hosted app; small, focused changes are easiest to review.

## Setup

```bash
python3.12 -m venv venv
venv/bin/pip install -r requirements-dev.txt
pre-commit install            # optional: runs ruff, gitleaks and file checks before each commit
```

## Checks before a pull request

```bash
venv/bin/python -m pytest -q tests      # uses the dummy TTS backend; Kokoro is never imported
venv/bin/ruff check .
bash tests/smoke.sh                     # real app on a real port (set PDF2AUDIO_PORT if 5062 is busy)
for f in static/js/*.js; do node --check "$f"; done
```

## Guidelines

- Use conventional commit messages (`feat:`, `fix:`, `docs:`, `chore:` ...).
- Keep pull requests small and focused on one change.
- Do not add a runtime dependency without discussing it in an issue first. Dependencies are pinned with `==`.
- Every number in the documentation needs a measurement: say how you took it.
- Do not add `noqa`, skipped tests or similar to make a check pass; fix the cause.
- Never include tokens, `.env` files or private data in an issue or pull request.
- A DCO sign-off is not required.

By contributing you agree that your contribution is licensed under AGPL-3.0-or-later, like the rest of the project.
