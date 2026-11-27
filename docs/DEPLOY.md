# Deployment

All settings are environment variables; `.env.example` lists every one with its default.

## (a) Docker, CPU (the default)

```bash
git clone https://github.com/axoinsights/readapdf && cd readapdf
docker compose up -d --build
docker compose exec readapdf cat /data/api_token    # the sign-in token
```

Open `http://127.0.0.1:5062` and sign in with the token. Library, database, audio and the downloaded model live in
`./data`. The compose file publishes the port on `127.0.0.1` only. To reach the app from other devices set
`PDF2AUDIO_BIND=0.0.0.0` in `.env` (and read the HTTPS section below for phone install).

The first render downloads the Kokoro model (about 320 MB). Image sizes and build times are in `PERFORMANCE.md`.

## (b) Remote GPU worker

Run the app container without the speech stack and point it at a worker on a machine with a GPU.

On the GPU machine:

```bash
python3.12 -m venv venv-gpu
venv-gpu/bin/pip install --index-url https://download.pytorch.org/whl/cu126 torch==2.8.0   # pick the index for your GPU
venv-gpu/bin/pip install -r requirements-gpu.txt
TTS_WORKER_HOST=0.0.0.0 TTS_WORKER_TOKEN=<long random string> KOKORO_DEVICE=cuda venv-gpu/bin/python tts_worker.py
```

- The worker listens on `127.0.0.1:5064` unless `TTS_WORKER_HOST` says otherwise. On any other address it refuses to
  start without `TTS_WORKER_TOKEN` (or the explicit opt-out `TTS_WORKER_ALLOW_NO_TOKEN=1` on a trusted network).
- `TTS_WORKER_IDLE_S` (default 300) unloads the model after that many idle seconds so the GPU is free for other jobs;
  0 keeps it loaded.
- `deploy/examples/readapdf-tts-worker.service` is an example systemd unit.
- Keep the worker on a trusted network. Anyone who can reach it with the token can run synthesis.

On the app machine, set in `.env`:

```bash
PDF2AUDIO_TTS_URL=http://<worker-host>:5064
PDF2AUDIO_TTS_TOKEN=<the same string as TTS_WORKER_TOKEN>
```

then start with the override file:

```bash
docker compose -f docker-compose.yml -f docker-compose.remote-worker.yml up -d --build
```

## (c) An OpenAI-compatible TTS server

Any server that implements `/v1/audio/speech` (for example Kokoro-FastAPI) works:

```bash
PDF2AUDIO_TTS=openai
PDF2AUDIO_OPENAI_TTS_URL=http://<tts-host>:8880/v1
PDF2AUDIO_OPENAI_TTS_KEY=<key if the server wants one>
```

`PDF2AUDIO_OPENAI_TTS_MODEL`, `PDF2AUDIO_OPENAI_TTS_VOICE` and `PDF2AUDIO_OPENAI_TTS_SR` tune the request. Exact
per-word timings are **not** available with this backend: the read-along highlight uses the proportional estimate.

## (d) Bare metal with systemd

```bash
python3.12 -m venv venv && venv/bin/pip install -r requirements.txt
venv/bin/pip install --index-url https://download.pytorch.org/whl/cpu torch==2.8.0 && venv/bin/pip install -r requirements-gpu.txt
sudo mkdir -p /etc/readapdf    # optional settings file, see .env.example
cp deploy/examples/readapdf.service ~/.config/systemd/user/
# edit WorkingDirectory and ExecStart, then:
systemctl --user daemon-reload && systemctl --user enable --now readapdf.service
```

The app binds to `127.0.0.1` by default. When you bind it to another address a token is generated in
`<data dir>/api_token`. `ffmpeg` on the `PATH` enables the M4B export.

## (e) HTTPS for phone install

Browsers only install a PWA (and run its service worker) in a secure context, so plain HTTP on a LAN address works as a
website but cannot be installed. Put a TLS-terminating proxy in front, for example with Caddy:

```
<host> {
    reverse_proxy 127.0.0.1:5062
}
```

or, on a Tailscale network, `tailscale serve --bg --https=443 http://127.0.0.1:5062`. Replace `<host>` with your own
name. Uploads of large books need a proxy body limit at least as large as `PDF2AUDIO_MAX_UPLOAD_MB`.

## (f) Backups

Stop the app (or wait for the queue to be empty) and copy the `data/` directory: it holds the SQLite database, the
uploaded sources, the rendered audio and the sign-in token file. The downloaded model in `data/hf` can be left out.

## (g) Upgrading from a pre-0.1.0 install

0.1.0 changes defaults on purpose (see `CHANGELOG.md`):

- **Auth is now on by default for any non-loopback bind.** Before upgrading, either set `PDF2AUDIO_API_TOKEN` in your
  `.env`, or set `PDF2AUDIO_AUTH=off` if the app sits on a network you fully trust. Without either, a token is
  generated in `<data dir>/api_token` and every client must send it.
- **The app now binds to `127.0.0.1`** when run directly. Set `PDF2AUDIO_HOST=0.0.0.0` to listen on all interfaces.
  The Docker image still listens on all interfaces inside the container; the published port is controlled by
  `PDF2AUDIO_BIND`.
- **The TTS worker binds to `127.0.0.1`** and refuses an open bind without a token. Set `TTS_WORKER_TOKEN` and
  `PDF2AUDIO_TTS_TOKEN`.
- **`deploy/*.service` moved to `deploy/examples/`**; copy the example and edit its paths.
- **The built-in send-back integration is gone.** The Send button only appears when a `notify` plugin module is
  installed (see `PLUGINS.md`).
