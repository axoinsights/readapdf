# Performance

Measured 2026-11-12. Results vary with CPU, GPU and text, so treat them as orders of magnitude, not promises.

## Method

- **RTF** (real-time factor) is render time divided by audio length. RTF 0.5 means a one-hour book takes half an hour.
- "End to end" times run from the upload to the last chapter being done, and include loading the model.
- Kokoro-82M is the model in every row. Audio is 24 kHz.

## Speech synthesis

| Hardware | Measurement |
|---|---|
| NVIDIA Tesla P40 (Pascal, 24 GB) | Kokoro RTF **0.035**. End to end: 710 s of audio in 41 s including model load (RTF 0.057). A 2.4 h book takes about 8 min. Chapter 1 is playable about 25 s after the upload. |
| CPU, 6 threads, small home server (model not recorded) | RTF **0.26** |
| CPU, 12-core laptop | RTF **0.42** on a real 206-chunk paper: 143.9 min of audio in about 62 min. About 920% CPU and about 3.1 GB RSS. Rule of thumb: render time is about 0.42 x audio length. |
| CPU, Intel Core i7-8700K (12 threads), Docker image with Kokoro | 78.5 s of audio (the 3-chapter sample used for the screenshots) rendered in 32.7 s wall time including model load from a warm cache, about RTF 0.42 |

The Tesla P40 needs `torch==2.8.0` from the `cu126` index: it is the last build that still ships Pascal kernels.

## Docker images

Measured with Podman on the i7-8700K above (12 threads), `--format docker`.

| Image | Build | Size |
|---|---|---|
| `WITH_KOKORO=0` (app only, for a remote worker) | 1 min 05 s (base image already cached) | 723 MB |
| `WITH_KOKORO=1` (self-contained CPU, `--no-cache`) | 2 min 52 s | 2.08 GB |

The Kokoro weights (about 320 MB) are downloaded on the first render into the data volume, not into the image.
Build times depend heavily on your network and on what is already cached.

Commands used:

```bash
time podman build --format docker --build-arg WITH_KOKORO=0 -t p2a:slim .
time podman build --format docker --build-arg WITH_KOKORO=1 --no-cache -t p2a:kokoro .
podman image ls
```

The image does not install `espeak-ng` from apt: with and without it, the phonemizer fallback and Spanish and
English synthesis gave the same result, because the pip package `espeakng-loader` bundles the library.
