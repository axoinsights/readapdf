# readapdf — CPU-only image (Kokoro TTS).
#
# Two deliberate choices:
#   * python 3.12: kokoro -> spacy -> thinc has no 3.14 wheels yet.
#   * torch from the CPU index: the default wheel drags in ~3GB of CUDA that a
#     GPU-less host can never use.
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PDF2AUDIO_DATA=/data \
    PDF2AUDIO_HOST=0.0.0.0 \
    PDF2AUDIO_PORT=5062 \
    HF_HOME=/data/hf

# ffmpeg: optional M4B export and duration probe (run as a separate process).
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# WITH_KOKORO=0 (default here; docker-compose.yml passes 1): app-only image. Synthesis then happens
# elsewhere (PDF2AUDIO_TTS=remote or openai), so no torch/kokoro in the image.
# WITH_KOKORO=1 builds the self-contained CPU image. Sizes are in docs/PERFORMANCE.md.
ARG WITH_KOKORO=0

COPY requirements.txt ./
COPY requirements-gpu.txt ./
RUN pip install -r requirements.txt

# torch from the CPU-only index (the big layer), then the pinned kokoro stack
# (requirements-gpu.txt also carries the spaCy model misaki would otherwise
# download at runtime: that calls `pip`, which the slim image lacks, and the
# first render fails with SystemExit: 2).
RUN if [ "$WITH_KOKORO" = "1" ]; then \
      pip install --index-url https://download.pytorch.org/whl/cpu torch==2.8.0 \
   && pip install -r requirements-gpu.txt; \
    fi

COPY . .

LABEL org.opencontainers.image.source="https://github.com/axoinsights/readapdf" \
      org.opencontainers.image.licenses="AGPL-3.0-or-later"

VOLUME ["/data"]
EXPOSE 5062

HEALTHCHECK --interval=30s --timeout=5s --start-period=40s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:5062/api/v1/health', timeout=4).status==200 else 1)"

CMD ["python", "app.py"]
