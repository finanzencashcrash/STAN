#!/usr/bin/env bash
# STAN aktualisieren: neuesten Code holen, in die Programmumgebung kopieren, Dienste neu starten.
# Konfiguration, Daten und WhatsApp-Kopplung bleiben unberührt.
set -euo pipefail
REPO="$(cd "$(dirname "$0")/.." && pwd)"
PREFIX="$HOME/.local/share/stan"
CFG="$HOME/.config/stan"

eigen=0
if [ "${1:-}" != "--nur-einbauen" ]; then  # sonst: nur übernehmen, was STAN hier selbst geändert hat
echo "== Code holen"
# Hat STAN oder jemand anderes hier selbst etwas geändert, darf das kein Update verhindern und nicht verloren gehen
if [ -n "$(git -C "$REPO" status --porcelain --untracked-files=no)" ]; then
  git -C "$REPO" -c user.name=stan -c user.email=stan@localhost stash push -q -m "vor dem Update $(date '+%d.%m.%Y %H:%M')" && eigen=1
fi
git -C "$REPO" pull --ff-only || { if [ "$eigen" = 1 ]; then git -C "$REPO" stash pop -q; fi; exit 1; }
if [ "$eigen" = 1 ]; then
  if git -C "$REPO" stash apply -q 2>/dev/null; then
    git -C "$REPO" stash drop -q
    echo "   Eigene Änderungen am Programm wurden übernommen: $(git -C "$REPO" diff --name-only | tr '\n' ' ')"
  else
    git -C "$REPO" reset -q --hard HEAD
    echo "   Eigene Änderungen am Programm passen nicht zur neuen Version. Sie liegen noch da: git -C $REPO stash show -p"
  fi
fi
fi

echo "== Programm aktualisieren"
# Erst neue Pakete, dann den neuen Code probeweise laden und erst danach übernehmen: Ist etwas kaputt, bleibt der bisherige STAN unberührt
mapfile -t pakete < <("$PREFIX/venv/bin/python" -c 'import sys, tomllib; p = tomllib.load(open(sys.argv[1], "rb"))["project"]; print("\n".join(p["dependencies"] + p["optional-dependencies"]["dev"]))' "$REPO/pyproject.toml")
"$PREFIX/venv/bin/pip" install -q --disable-pip-version-check "${pakete[@]}" || echo "   neue Pakete nicht geladen (Internet?), weiter mit den vorhandenen"
pruefen() { "$PREFIX/venv/bin/python" -I "$REPO/stan/wache.py" pruefen "$REPO"; }
if ! grund="$(pruefen)" && [ "$eigen" = 1 ] && [ -n "$(git -C "$REPO" status --porcelain --untracked-files=no)" ]; then
  # Liegt es an den eigenen Änderungen, dürfen sie das Update nicht aufhalten
  git -C "$REPO" -c user.name=stan -c user.email=stan@localhost stash push -q -m "kaputt, $(date '+%d.%m.%Y %H:%M')"
  echo "   Eigene Änderungen am Programm sind fehlerhaft und wurden beiseitegelegt: $grund"
  echo "   Sie liegen noch da: git -C $REPO stash show -p"
fi
pruefen || { echo "Die neue Version startet nicht. Es wurde nichts übernommen, STAN läuft mit der alten weiter. Bitte die Meldung oben weitergeben."; exit 1; }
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
