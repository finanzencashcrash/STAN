#!/usr/bin/env bash
# Texterkennung ohne apt: tesserocr (enthält Tesseract) + deutsche/englische Sprachdaten, dazu iPhone-Fotos (HEIC). Mehrfach ausführbar.
set -euo pipefail
PREFIX="$HOME/.local/share/stan"
"$PREFIX/venv/bin/python" -c 'import tesserocr, PIL' 2>/dev/null || "$PREFIX/venv/bin/pip" install -q tesserocr pillow
"$PREFIX/venv/bin/python" -c 'import pillow_heif' 2>/dev/null || "$PREFIX/venv/bin/pip" install -q pillow-heif || echo "   iPhone-Fotos (HEIC) gehen noch nicht"
mkdir -p "$PREFIX/tessdata"
for l in deu eng; do
  f="$PREFIX/tessdata/$l.traineddata"
  [ -s "$f" ] || { curl -sSfL -o "$f.tmp" "https://raw.githubusercontent.com/tesseract-ocr/tessdata_fast/main/$l.traineddata" && mv "$f.tmp" "$f"; }
done
echo "   OCR bereit"
