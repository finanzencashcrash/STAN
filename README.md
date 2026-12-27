<p align="center"><img src="stan/web/static/icons/logo.svg" width="96" alt="STAN"></p>

# STAN

STAN ist ein persönliches, lokales Assistenzsystem für **eine Person**: WhatsApp, Web-UI und CLI,
Dokumente und Tabellen, Gedächtnis, Planung, Freigaben – auf einem normalen Linux-PC, **CPU-only**.

Das Repository war früher ein OpenClaw-Klon. Davon ist nur die Lizenzdatei übrig (die Git-Historie
liegt weiterhin vor). STAN ist ein neuer, schlanker Kern in Python, plus ein kleiner Node-Sidecar
nur für WhatsApp (Baileys). Die Zielbeschreibung steht in [`docs/STAN_Master_Blueprint.md`](docs/STAN_Master_Blueprint.md),
den Betrieb beschreibt [`docs/BETRIEB.md`](docs/BETRIEB.md).

## Warum neu – und was gegen die alten Probleme hilft

| Problem mit OpenClaw | Was STAN anders macht |
|---|---|
| Minutenlanges „Kontext laden“ vor jeder Antwort | llama.cpp mit **festem Cache-Slot pro Gespräch** und `cache_prompt`. Das Gespräch wächst nur hinten, nichts davor ändert sich je. Pro Nachricht liest das Modell nur, was wirklich neu ist, und seine eigene Antwort schon in der Pause. |
| Riesige Prompts (alle Tools, alle Skills, ganze Dateien) | Eine feste, kurze Werkzeugliste, die immer gleich bleibt und deshalb schon berechnet ist. Das Modell entscheidet selbst, was es braucht; Stichwörter lösen nichts aus. Verlauf und Tool-Ergebnisse haben feste Token-Budgets, ältere Teile werden zusammengefasst. |
| Endlosschleifen und Abbrüche an „dummen Limits“ | Jeder Schritt ist **grammatikbeschränktes JSON** (`response_format: json_schema`) und wird zusätzlich validiert. Wiederholte Tool-Aufrufe werden erkannt. Nach `max_steps` oder dem Zeitbudget wird eine Antwort erzwungen, statt abzubrechen. Thinking ist aus. |
| Excel und Notenübersicht vermischt, Noten nicht gefunden | Jedes Dokument bekommt eine **kurze ID** (D1, D2 …), jede Tabelle eine eigene Datenbanktabelle (T1, T2 …). Ein **Working Set** pro Gespräch legt fest, über welche Dokumente gerade gesprochen wird: zuletzt hochgeladen > ausdrücklich genannt > Name/Alias passt. Tools nehmen nur echte IDs an (Enums im Schema). Zahlen aus Tabellen kommen per SQL, nicht aus dem Gedächtnis des Modells. Neue Versionen ersetzen alte sichtbar (`supersedes`). |
| Modell darf alles | Jede Änderung läuft über den **Executor**: Schema-Prüfung, Rolle, Freigabe, Audit-Kette, Absicht vor der Änderung, Abgleich nach einem Absturz. Mails und Nachrichten an andere brauchen immer eine Freigabe („ja“ oder `ok K7P2Q`), alles andere führt STAN auf deinen Auftrag hin aus. |

## Schnellstart (Ubuntu)

Voraussetzungen:

```bash
sudo apt install -y git python3-venv python3-pip nodejs npm borgbackup build-essential cmake
```

Herunterladen und installieren:

```bash
git clone https://github.com/finanzencashcrash/stan.git ~/stan
```

```bash
cd ~/stan && deploy/install.sh
```

Später aktualisieren:

```bash
cd ~/stan && git pull && deploy/install.sh
```

Danach llama.cpp und ein Modell einrichten (siehe [Betrieb](docs/BETRIEB.md#llm)) und:

```bash
stan passwd
```

```bash
systemctl --user enable --now stan-llm stan
```

```bash
stan doctor
```

Die Web-UI läuft auf http://127.0.0.1:8770. Im Terminal geht es mit `stan chat`.

## Was drin ist

- **Kanäle:** WhatsApp (Baileys-Sidecar, QR-Code in der Web-UI; läuft auch auf deiner eigenen Nummer über den Self-Chat „Nachricht an dich selbst“, STAN antwortet mit „STAN: “), lokale Web-UI (Chat mit Streaming, Dokumente, Freigaben, Status, WhatsApp), CLI.
- **Dokumente:** PDF (inkl. Tabellen, OCR-Fallback), DOCX (auch Kommentare, Fußnoten, Textfelder), PPTX, XLSX (Werte und Formeln), CSV, HTML/Markdown/Text, Bilder (OCR, auch iPhone-Fotos in HEIC und AVIF), Audio (faster-whisper), alte und freie Office-Formate (DOC, XLS, PPT, ODT, ODS, ODP, RTF), OneNote, Mail (EML, Outlook-MSG, Postfächer in MBOX), Kalender (ICS), Kontakte (VCF), E-Books (EPUB, FB2, Kindle), XPS, Datenbanken (SQLite, DBF) und Archive (ZIP, 7z, RAR, TAR, GZ und andere). Aus beschädigten Office-Dateien holt er heraus, was noch lesbar ist. Ablauf: Quarantäne → SHA-256 → unverändertes Original im Archiv → Manifest → Segmente mit Fundstellen (`page:3`, `sheet:Noten!A1:D9`) → Suchindex → Knowledge.
- **Tabellen:** Jedes Sheet wird eine SQLite-Tabelle mit Excel-Zeilennummern. Abfragen sind read-only, auf erlaubte Tabellen beschränkt und haben ein Zeitlimit. Geändert wird zellenweise oder nach Bedingung („lösch alle bezahlten“), Formeln und Diagramme wandern mit. Beim Ändern entstehen Snapshot und neue Version.
- **Suche:** SQLite FTS5 + exakte Zahlensuche + optional Embeddings, zusammengeführt mit RRF. Jederzeit neu aufbaubar.
- **Gedächtnis:** Identität (nur bestätigte Teile kommen in den Prompt), Ontologie, aktiver Kontext, Projekte, Ereignisse, Entscheidungen, Knowledge mit Revisionen, Kontakte.
- **Rechnen:** deterministisch mit Decimal: NPV, IRR, Annuität, Zinseszins, Positionsgröße, gewichteter Schnitt, Prozent, sichere Ausdrücke, Was-wäre-wenn mit Szenarien und Sensitivität.
- **Governance:** Freigaben (Revision, Payload-Hash, 24 h gültig, aus dem Hintergrund 48 h, Kurzcode, nur Owner-Kanäle, einmalig einlösbar), Audit als Hash-Kette (SQLite + JSONL), Leases mit Fencing-Tokens, Outbox, STOP-Schalter, Abgleich nach Neustart.
- **Hintergrund:** Inbox-Ordner, Knowledge-Kompilierung mit Zahlenprüfung, Open-Loop-Briefing, Monatsreflexion, Änderungsradar für neue Dokumentversionen, Ressourcen-Admission (RAM/Last), Backup mit Borg und Restore-Test.
- **Gmail + Google Kalender:** Mails lesen und selbst einordnen, Antwortentwürfe automatisch im Entwürfe-Ordner, Senden nur mit `ok CODE`. Termine lesen, an Termine erinnern, Termine aus Mails erkennen. Anlegen, Ändern und Löschen auf Zuruf, auch ganze Serien und in allen eingeblendeten Kalendern. Einrichtung: [`docs/GOOGLE.md`](docs/GOOGLE.md).
- **Lernkurse:** STAN bringt dir ein Lehrbuch oder Thema (Spanisch) bei: Einheit für Einheit mit Erklärung, Beispiel und dem Wichtigsten, im gewünschten Takt, mehrere Kurse abwechselnd, geplant bis zur Prüfung. Abgefragt wird nur auf Wunsch.
- **Rückgängig:** jede Änderung, die STAN macht, lässt sich mit einem Satz zurückdrehen, auch Wochen später und ohne spätere Änderungen zu verlieren.
- **Programme:** Für viele Einträge auf einmal (Mails, Dokumente, Tabellen) schreibt STAN ein kurzes, abgeschottetes Programm und rechnet genau, statt zu schätzen. Behaltene Programme laufen nach Zeitplan ganz ohne Modell.
- **Aufträge für später:** „heute um 18 Uhr“, „jeden Freitag“. STAN fängt dann von selbst an.
- **Verwaltet sich selbst:** Briefing, Freigaben, Neustart, Backup, Suche, Einstellungen, Tempo, Update – alles, was du an STAN bedienen kannst, kann er auch. Bei dir bleiben Freigaben erteilen, STOP aufheben und Anmeldungen.
- **Selbstkontrolle:** merkt, wenn ein Auftrag nicht vorankommt, steuert selbst um, schreibt sonst einen Fehlerbericht ohne private Inhalte. Update aus dem Chat.
- **Bewerbungen und Verträge:** Bewerbungsstand aus Mails, Abos und feste Kosten aus Kontoauszügen, Erinnerung vor Kündigungsfristen.
- **Lernen:** Lernkarten aus deinen Skripten, jede mit Fundstelle. Antworten mit unbelegten Zahlen werden verworfen. Geführte Abfrage per WhatsApp: STAN fragt, bewertet deine Antwort und zeigt die Musterlösung. Wiederholungen nach festem Plan (wie Karteikarten-Apps), Export als TSV.
- **Online:** Websuche über selbst gehostetes SearXNG (persönliche Begriffe nur auf deinen direkten Auftrag oder mit Freigabe), Webseiten lesen (keine Zugriffe ins lokale Netz), News-Feeds mit Stichwortfilter, Wetter über Open-Meteo (nur Stadtgenauigkeit).
- **Browser:** bedient Webseiten wie ein Mensch (suchen, filtern, Formulare, Hoch- und Herunterladen), mit leerem eigenem Profil. Persönliches schickt er nur nach deinem „ja“ ab.
- **Erweiterungen (MCP):** bindet auf Zuruf fertige Programme an (Notion, Spotify, Home Assistant und tausende mehr), abgeschottet und in fester Fassung.
- **Zuverlässig:** Nachrichten und Antworten liegen auf der Platte, bis sie erledigt sind. Hänger, Abstürze und Ausfälle von Modell, WhatsApp oder Google fängt STAN selbst ab, ohne etwas zu verlieren oder doppelt zu tun.
- **Dateien erstellen:** Briefe, Berichte, Präsentationen, Tabellen und Diagramme als PDF, Word, PowerPoint, Excel, CSV oder Bild, direkt in den Chat oder als Mail-Anhang.
- **Skills lernen:** Anleitungen (`SKILL.md`) aus GitHub übernehmen oder selbst schreiben, nach deinem „ja“ dauerhaft nutzbar. Mitgelieferte Programme führt er dabei nie aus.
- **Assistenz im Chat:** Erinnerungen mit Wiederholung („werktags um 7:30 …“), Wochenplan sonntags und per `/woche`, Suche im gesamten Chatverlauf, Hintergrundrecherche mit Quellenbericht als Dokument, schnelle Folgenachrichten werden zusammengefasst, Zitat-Antworten verstehen den Bezug („ok“ auf eine Freigabe genügt), Zwischenmeldung bei langen Antworten.
- **Sprache und Bilder (optional, lokal):** Sprachnachrichten werden transkribiert und wie Text behandelt, Antwort auf Wunsch als Sprachnachricht (Piper). Fotos beschreibt ein zweiter llama-server mit Vision-Modell.
- **Handy-Push:** ntfy mit neutralem Text auf dem Sperrbildschirm („Freigabe erforderlich“, „Termin in Kürze“). Inhalte gibt es nur in WhatsApp oder der Web-UI.
- **Trading:** nur lesende Statistik aus Journalen (Netto, Profit Factor, Drawdown, Trefferquote). Keine Order-Funktionen.

Ansprache: STAN heißt fest STAN. „Stan, …“ oder „Hey Stan“ am Anfang wird erkannt und entfernt.

## Bewusst nicht drin

GPU-Pfade, Graph-Datenbank (P7), NAS-/Geräte-Sync (E10, es gibt nur den lokalen Inbox-Ordner), Wakeword/Live-Sprachsteuerung, Paketverfolgung und automatischer Trading-Log-Import sind nicht gebaut oder stehen auf `proposed`. Ebenso nicht: Handy-Apps als ferngesteuerte Geräte, eine gemeinsame Zeichenfläche und Anstöße von außen über das Internet (Webhooks). Die meisten OpenClaw-Bausteine (Plugin-Marktplatz, Multi-Agenten, Cloud-Provider) sind entfernt. Sie haben die Prompts aufgebläht und waren die Quelle der Hänger.

## Entwicklung

```bash
python -m venv .venv && .venv/bin/pip install -e '.[dev]'
```

```bash
.venv/bin/pytest -q
```

Die Tests brauchen kein laufendes Modell: Ein skriptbares Fake-LLM prüft Abläufe, Neustarts, Schleifenschutz,
Working Set, Freigaben und Protokoll (Cache-Slot, Thinking aus, JSON-Schema).
