#!/usr/bin/env bash
# STAN-Installation als Benutzerdienst (kein root nötig, außer für apt-Pakete).
set -euo pipefail
REPO="$(cd "$(dirname "$0")/.." && pwd)"
PREFIX="$HOME/.local/share/stan"
CFG="$HOME/.config/stan"

# Python >= 3.11 nötig. Ubuntu 22.04 bringt 3.10 mit: PYTHON=python3.11 deploy/install.sh
PY="${PYTHON:-python3}"
if ! "$PY" -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>/dev/null; then
  echo "Python >= 3.11 nötig, gefunden: $("$PY" --version 2>&1)."
  echo "Ubuntu 22.04: sudo add-apt-repository ppa:deadsnakes/ppa && sudo apt install python3.11 python3.11-venv"
  echo "Dann: PYTHON=python3.11 deploy/install.sh"
  exit 1
fi
echo "== Python-Umgebung ($("$PY" --version))"
# Eine Umgebung mit anderem Python (z. B. von einem abgebrochenen Erstlauf) wird neu angelegt
if [ -x "$PREFIX/venv/bin/python" ] && ! "$PREFIX/venv/bin/python" -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>/dev/null; then
  echo "   alte Umgebung mit zu altem Python wird neu angelegt"
  rm -rf "$PREFIX/venv"
fi
"$PY" -m venv "$PREFIX/venv"
"$PREFIX/venv/bin/pip" install -q --upgrade pip
"$PREFIX/venv/bin/pip" install -q "$REPO[ocr,dev]"
mkdir -p "$HOME/.local/bin"
bash "$REPO/deploy/ocr.sh" || echo "OCR nicht eingerichtet"
ln -sf "$PREFIX/venv/bin/stan" "$HOME/.local/bin/stan"

echo "== WhatsApp-Sidecar"
if command -v node >/dev/null; then
  mkdir -p "$CFG"
  echo "STAN_NODE=$(command -v node)" > "$CFG/node.env"   # systemd kennt den nvm-Pfad nicht
  echo "   Node: $(command -v node) ($(node --version))"
  mkdir -p "$PREFIX/sidecar"
  rm -rf "$PREFIX/sidecar/whatsapp"
  cp -r "$REPO/sidecar/whatsapp" "$PREFIX/sidecar/whatsapp"
  (cd "$PREFIX/sidecar/whatsapp" && npm ci --omit=dev --no-audit --no-fund)
else
  echo "   node fehlt (>= 20) – WhatsApp-Sidecar übersprungen"
fi

echo "== Konfiguration"
"$PREFIX/venv/bin/stan" init
[ -f "$CFG/llama.env" ] || install -m 600 "$REPO/deploy/llama.env.example" "$CFG/llama.env"

echo "== systemd-Benutzerdienste"
mkdir -p "$HOME/.config/systemd/user"
cp "$REPO"/deploy/systemd/*.service "$HOME/.config/systemd/user/"
systemctl --user daemon-reload

cat <<MSG

Fertig. Nächste Schritte:
  1. llama.cpp bauen und Modell laden, Pfade in $CFG/llama.env eintragen (siehe docs/BETRIEB.md)
  2. stan passwd                        # Web-Passwort
  3. $CFG/stan.yaml anpassen            # owner_numbers, whatsapp.enabled …
  4. systemctl --user enable --now stan-llm stan
  5. optional: systemctl --user enable --now stan-whatsapp stan-embed
  6. loginctl enable-linger \$USER       # Dienste laufen auch ohne Login
  7. stan doctor
MSG
