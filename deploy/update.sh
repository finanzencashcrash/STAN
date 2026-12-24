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
# Erst neue Pakete, dann den neuen Code probeweise laden und erst danach übernehmen: Ist etwas kaputt, bleibt der bisherige STAN unberührt
mapfile -t pakete < <("$PREFIX/venv/bin/python" -c 'import sys, tomllib; print("\n".join(tomllib.load(open(sys.argv[1], "rb"))["project"]["dependencies"]))' "$REPO/pyproject.toml")
"$PREFIX/venv/bin/pip" install -q --disable-pip-version-check "${pakete[@]}" || echo "   neue Pakete nicht geladen (Internet?), weiter mit den vorhandenen"
(cd / && PYTHONPATH="$REPO" "$PREFIX/venv/bin/python" -c 'import stan.cli, stan.web.server, stan.services.worker') || { echo "Die neue Version startet nicht. Es wurde nichts übernommen, STAN läuft mit der alten weiter. Bitte die Meldung oben weitergeben."; exit 1; }
"$PREFIX/venv/bin/pip" install -q --disable-pip-version-check --force-reinstall --no-deps "$REPO"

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
llm_neu=0
cmp -s "$REPO/deploy/systemd/stan-llm.service" "$HOME/.config/systemd/user/stan-llm.service" || llm_neu=1
cp "$REPO"/deploy/systemd/*.service "$HOME/.config/systemd/user/"
systemctl --user daemon-reload

echo "== Neustart"
for u in stan stan-whatsapp; do
  systemctl --user is-enabled --quiet "$u" 2>/dev/null && systemctl --user restart "$u" && echo "   $u neu gestartet"
done
# stan-llm bleibt absichtlich unberührt (Neuladen des Modells dauert)
if [ "$llm_neu" = 1 ]; then echo "   Die Dienstdatei des Modells ist neu. Sie gilt ab dem nächsten Neustart des PCs."; fi
if systemctl --user is-enabled --quiet stan 2>/dev/null; then
  ok=0
  for _ in $(seq 30); do
    if systemctl --user is-active --quiet stan && curl -s -o /dev/null http://127.0.0.1:8770/login; then ok=1; break; fi
    sleep 1
  done
  if [ "$ok" = 1 ]; then echo "   STAN läuft"; else echo "   STAN antwortet noch nicht. Letzte Meldungen:"; journalctl --user -u stan -n 15 --no-pager || true; fi
fi
echo "Version: $("$PREFIX/venv/bin/python" -c 'import stan; print(stan.__version__)') · Stand: $(git -C "$REPO" log -1 --format=%h)"
