# Third-party notices

readapdf is licensed under the GNU Affero General Public License v3.0 or later (see LICENSE).
It depends on the following third-party software. None of it is modified. Versions are the pins in
requirements*.txt at the time of release.

## Python dependencies (installed by pip, not vendored)
| Package | Licence | Used for |
|---|---|---|
| PyMuPDF | AGPL-3.0 | PDF/EPUB/TXT text extraction (this is why readapdf is AGPL) |
| Flask, Werkzeug, Jinja2, itsdangerous | BSD-3-Clause | web app |
| waitress | ZPL-2.1 | production WSGI server |
| numpy | BSD-3-Clause | audio buffers |
| lameenc (LAME) | LGPL-3.0-or-later | MP3 encoding |
| kokoro, misaki | Apache-2.0 | text-to-speech (optional, WITH_KOKORO=1 / GPU worker) |
| phonemizer-fork | GPL-3.0-or-later | misaki phonemizer fallback (optional) |
| espeakng-loader (bundles libespeak-ng) | GPL-3.0-or-later | misaki phonemizer fallback (optional) |
| num2words | LGPL-2.1 | number normalisation in misaki (optional) |
| torch | BSD-3-Clause | Kokoro inference (optional) |
| spaCy, en_core_web_sm | MIT | misaki English G2P (optional) |
| soundfile | BSD-3-Clause | Kokoro (optional) |
| huggingface_hub | Apache-2.0 | downloads the model weights (optional) |

## Model weights (downloaded at first use, not distributed with this repository)
- Kokoro-82M by hexgrad, Apache-2.0: https://huggingface.co/hexgrad/Kokoro-82M

## System programs used by the Docker image (installed from Debian, not distributed by this project)
- ffmpeg / ffprobe (GPL-2.0-or-later as built by Debian): run as a separate process for the optional M4B export.
The Docker image installs only ffmpeg from Debian. The espeak-ng library used by Kokoro's phonemizer fallback
comes from the pip package espeakng-loader (see above), not from apt.
If you redistribute a built image, you take on the source-offer obligations of these packages
(Debian sources: https://sources.debian.org/).

## Fonts (distributed in static/fonts/)
- Atkinson Hyperlegible, Copyright 2020 Braille Institute of America, Inc. SIL Open Font License 1.1 (static/fonts/OFL.txt).
- Inter, Copyright 2016 The Inter Project Authors (https://github.com/rsms/inter). SIL Open Font License 1.1 (static/fonts/OFL.txt; the same license text applies).

## Trademarks
"Kokoro" refers to the open-weights model by hexgrad. "OpenAI" is a trademark of OpenAI.
readapdf is an independent project, not affiliated with or endorsed by either.
