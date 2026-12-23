#!/usr/bin/env bash
# STAN aktualisieren: neuesten Code holen, in die Programmumgebung kopieren, Dienste neu starten.
# Konfiguration, Daten und WhatsApp-Kopplung bleiben unberührt.
set -euo pipefail
REPO="$(cd "$(dirname "$0")/.." && pwd)"
PREFIX="$HOME/.local/share/stan"
CFG="$HOME/.config/stan"

echo "== Code holen"
git -C "$REPO" pull --ff-only

echo "== Programm aktualisieren"
"$PREFIX/venv/bin/pip" install -q --force-reinstall --no-deps "$REPO"

echo "== Texterkennung"
bash "$REPO/deploy/ocr.sh" || echo "   OCR nicht eingerichtet (siehe Meldung oben) – STAN läuft trotzdem"

if command -v node >/dev/null && [ -d "$PREFIX/sidecar/whatsapp" ]; then
  echo "== WhatsApp-Sidecar"
  echo "STAN_NODE=$(command -v node)" > "$CFG/node.env"
  # nur Code erneuern, node_modules bleiben
  cp "$REPO"/sidecar/whatsapp/*.mjs "$REPO"/sidecar/whatsapp/package*.json "$PREFIX/sidecar/whatsapp/"
  (cd "$PREFIX/sidecar/whatsapp" && npm ci --omit=dev --no-audit --no-fund --silent)
fi

echo "== Dienstdateien"
cp "$REPO"/deploy/systemd/*.service "$HOME/.config/systemd/user/"
systemctl --user daemon-reload

echo "== Neustart"
for u in stan stan-whatsapp; do
  systemctl --user is-enabled --quiet "$u" 2>/dev/null && systemctl --user restart "$u" && echo "   $u neu gestartet"
done
# stan-llm bleibt absichtlich unberührt (Neuladen des Modells dauert); nur bei geänderter Dienstdatei von Hand neu starten
echo "Version: $("$PREFIX/venv/bin/python" -c 'import stan; print(stan.__version__)') · Stand: $(git -C "$REPO" log -1 --format=%h)"
