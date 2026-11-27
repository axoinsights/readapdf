# Roadmap

Ideas, not promises. Nothing here is scheduled.

## Input

- **OCR for scanned PDFs.** The extractor class is the seam for it: a subclass returns the same per-page text
  blocks, backed by a local OCR service or Tesseract. Per page, cached, with a visible "OCR took N seconds" note.
- **DOCX input.** Needs a new dependency (`python-docx`) and the extraction dispatch in `extract.py` is where it
  would plug in.

## Playback

- **Exact word timings for Spanish.** Kokoro only attaches word timestamps on its English path, so Spanish uses a
  proportional estimate today. Options: derive per-word durations from the model's phoneme durations, or run a forced
  alignment pass after synthesis. This is a research question.

## Rendering

- **On-device synthesis (phone GPU/NPU).** Today the audio is rendered by the server (CPU Kokoro or the GPU
  worker). The next architecture step is rendering in the browser with [kokoro-js](https://github.com/hexgrad/kokoro-js)
  (Kokoro-82M via Transformers.js/WebGPU) when the client supports it, with the server path kept as the fallback —
  the phone's own silicon does the work and no audio or text leaves the device. This is an investigation item, not a
  promise: word-timing alignment, memory on mid-range phones and the Spanish path all need work. Note the landscape:
  fully-offline on-device TTS apps exist (for example "Local TTS", which also uses Kokoro-82M); the part none of them
  do is this app's exact, per-word read-along highlighting, which is what makes it worth building.
- **A native Android build.** A Trusted Web Activity around the PWA is the cheap path (it needs a public HTTPS
  endpoint, which single-user self-hosting does not ship by default). A fully offline native app is a larger project:
  sherpa-onnx/kokoro-onnx via JNI plus a non-Python extraction stack.

## Accounts

- **Multi-user.** Today there is one shared token and one library. Accounts, per-user libraries and sharing are not
  planned.

## Licence

- **A permissive licence.** The project is AGPL-3.0-or-later because PyMuPDF (AGPL-3.0) is imported in-process.
  Moving to MIT or Apache would mean replacing PyMuPDF with a permissive PDF library (for example pypdf or
  pdfminer.six, which detect headings less well and do not read EPUB) and dropping the phonemizer fallback that
  pulls in GPL-3.0 code. That is out of scope for 0.1.0.
