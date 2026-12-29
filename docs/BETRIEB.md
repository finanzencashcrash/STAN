# STAN – Betrieb

Ziel-Hardware: Ubuntu, Ryzen 7 9700X (8 Kerne / 16 Threads), 64 GB DDR5-4800, keine GPU fürs LLM.

## Aufbau

```
WhatsApp ⇄ stan-whatsapp (Node/Baileys, 127.0.0.1:8790)
                 │  X-Stan-Token
                 ▼
Browser ⇄ stan serve (FastAPI, 127.0.0.1:8770) ── Worker-Thread (Inbox, Outbox, Kompilierung, Briefing)
                 │
                 ├─ stan-llm   (llama-server, 127.0.0.1:8080, 2 Slots)
                 └─ stan-embed (optional, 127.0.0.1:8081)

Konfiguration:  ~/.config/stan/stan.yaml, secrets.env, llama.env, whatsapp-auth/   (außerhalb von ROOT)
Daten (ROOT):   ~/stan-data/   core/ identity/ memory/ knowledge/ documents/ db/ audit/ sessions/ …
```

Alle Dienste hören nur auf 127.0.0.1. Wer von außen auf die Web-UI will, nimmt einen SSH-Tunnel
oder ein VPN, statt den Port zu öffnen.

## LLM

### llama.cpp bauen (CPU)

```bash
sudo apt install -y build-essential cmake libcurl4-openssl-dev
```

```bash
git clone https://github.com/ggml-org/llama.cpp /opt/llama.cpp && cd /opt/llama.cpp
```

```bash
cmake -B build -DGGML_NATIVE=ON -DLLAMA_CURL=ON && cmake --build build -j 16 --target llama-server
```

`GGML_NATIVE` nutzt AVX-512 auf Zen 5, das bringt spürbar Tempo beim Prompt-Verarbeiten.

### Modellwahl

Auf der CPU entscheidet die Speicherbandbreite (DDR5-4800 Dual-Channel ≈ 70–75 GB/s) das Tempo
der Generierung: Pro Token muss jedes *aktive* Gewicht einmal gelesen werden. Deshalb:

| Modell (GGUF) | RAM | Erwartung auf dem 9700X | Einsatz |
|---|---|---|---|
| **Qwen3-30B-A3B-Instruct-2507 Q4_K_M** (Empfehlung) | ~19 GB | ca. 15–25 Token/s Ausgabe, ca. 100–200 Token/s Prompt | Standard: MoE mit nur ~3B aktiven Parametern, gutes Deutsch, sauberes JSON |
| Qwen3-14B Q4_K_M | ~9 GB | ca. 5–8 Token/s | wenn mehr Sorgfalt wichtiger als Tempo ist |
| Qwen3-4B-Instruct-2507 Q5_K_M | ~3 GB | ca. 20–30 Token/s | Notfall/Test |
| multilingual-e5-small Q8_0 | <0,2 GB | – | Embeddings (optional) |

Die Zahlen sind Richtwerte und kein Messergebnis. `stan bench` misst auf deiner Maschine:
mehrere Läufe, Median und langsamster Lauf, mit Prompt-, Cache- und Ausgabe-Token.

Instruct-Varianten ohne Thinking sind Absicht: Gedankenketten kosten auf der CPU Minuten.
STAN schaltet Thinking zusätzlich per `chat_template_kwargs.enable_thinking=false` aus.

### Warum es schnell bleibt

- `--parallel 2`: zwei Slots, z. B. WhatsApp und Web gleichzeitig. Jedes Gespräch landet per Hash immer im selben Slot (`id_slot`).
- **Das Gespräch wächst nur hinten** (`stan/agent/standing.py`): Was das Modell einmal gelesen hat, bleibt Zeichen für Zeichen stehen. Aufgaben, Dokumente und Gemerktes stehen einmal da,
  danach kommt nur noch, was sich geändert hat. Neuere Modelle (Qwen3.5, Qwen4) können nicht zurückspulen; eine einzige Änderung weiter vorne hieße, alles neu zu lesen. Tests prüfen das.
- **Vorauslesen in der Pause:** Seine eigene Antwort und Meldungen dazwischen liest das Modell, während du nichts schreibst. Bei deiner nächsten Nachricht ist nur sie selbst neu.
- `-c 32768` bei 2 Slots ergibt 16k Token pro Gespräch. Die Budgets in `stan.yaml` (`agent.history_tokens`, `agent.context_tokens`, `agent.tool_result_tokens`) halten jede Anfrage deutlich darunter. `stan doctor` warnt, wenn sie nicht passen.
- Es gibt genau **einen** generierenden Aufruf zur Zeit (Lock). Hintergrundkompilierung läuft nur, wenn RAM und Last es erlauben (`resources.*`), und pausiert bei interaktiver Nutzung.

## Aktualisieren

Aus dem Chat: „Update dich“ oder `/update`. STAN holt die neue Fassung, startet neu und schreibt danach, was neu ist und welche Aufträge weitergehen.
Am PC:

```bash
cd ~/stan && deploy/update.sh
```

Das holt den neuesten Code, kopiert ihn in die Programmumgebung (`~/.local/share/stan/venv`) und startet
`stan` und `stan-whatsapp` neu. Startet die neue Version nicht, bleibt die alte in Betrieb. Ein bloßes `git pull` reicht nicht: Der Dienst läuft aus der Kopie.
Das Modell (`stan-llm`) wird nicht neu geladen. Konfiguration, Daten und die WhatsApp-Kopplung bleiben erhalten.

## Ersteinrichtung

```bash
deploy/install.sh
```

```bash
stan passwd
```

In `~/.config/stan/stan.yaml` mindestens setzen:

```yaml
owner_name: Dein Name
whatsapp:
  enabled: true
  owner_numbers: ["49170…"]   # deine Nummer, nur Ziffern
```

```bash
systemctl --user enable --now stan-llm stan stan-whatsapp
```

```bash
loginctl enable-linger "$USER"
```

```bash
stan doctor
```

```bash
stan identity
```

`stan identity` führt ein kurzes Frage-Antwort-Interview. Erst danach gilt das Profil als bestätigt
und kommt in den Prompt. Unbestätigte Annahmen über dich nutzt STAN nicht.

## WhatsApp koppeln

1. `systemctl --user start stan-whatsapp`
2. Web-UI → Tab **WhatsApp** → QR-Code mit WhatsApp → *Verknüpfte Geräte* scannen.
3. Die Sitzung liegt in `~/.config/stan/whatsapp-auth/`. Wenn du den Ordner löschst, musst du neu koppeln.

### Eigene Nummer: Self-Chat (wie bei OpenClaw)

STAN kann direkt an deiner eigenen WhatsApp-Nummer hängen. Dann ist der Chat **„Nachricht an dich
selbst“** (oben in der Chatliste: dein eigener Name, „Du“) der STAN-Chat:

- Was du dort schreibst, ist eine Eingabe an STAN. Du bist automatisch Owner, auch ohne `owner_numbers`.
- STAN antwortet im selben Chat mit dem Präfix **„STAN: “**. Die eigenen Antworten erkennt der Sidecar an
  gemerkten Nachrichten-IDs und am Präfix, deshalb antwortet STAN nie auf sich selbst.
- Was du vom Handy an andere schreibst, wird **nie** verarbeitet. Gruppen auch nicht, außer freigegeben.
- Lesebestätigungen und „schreibt …“ gibt es im Self-Chat nicht.
- Erinnerungen, Wochenplan und Mail-Hinweise landen ebenfalls im Self-Chat.
- Abschalten: `whatsapp.self_chat: false`. Anderes Präfix: Umgebungsvariable `STAN_WA_SELF_PREFIX`
  in der Sidecar-Unit.

Alternative: eine zweite Nummer (Prepaid-SIM, WhatsApp Business) für STAN koppeln und deine Nummer in
`owner_numbers` eintragen. Dann schreibst du STAN wie einem Kontakt.

Wer sonst mit STAN sprechen darf:

- `owner_numbers` sind Vollzugriff.
- **Andere Personen** legst du im Chat an, siehe nächster Abschnitt. Alte Einträge unter `shared_contacts` übernimmt STAN einmal selbst.
- Gruppen nur, wenn sie in `allow_groups` stehen **und** du selbst schreibst.
- Alle anderen werden ignoriert und protokolliert.

### Andere Personen (shared Kontakte)

„Füg 0151 2345678 als Anna Muster zu meinen shared Kontakten hinzu.“ Mehr ist nicht nötig. Anna bekommt einen eigenen Bereich (`shared/person_anna_muster/`), nie Rechte als
Besitzer: Wer Besitzer ist, steht nur in `owner_numbers`, und diese Zeile ändert STAN auch auf Zuruf nicht. Die Nummer muss von dir kommen, eine vergebene oder deine eigene lehnt er ab.

| Du schreibst | Wirkung |
|---|---|
| „Zeig meine shared Kontakte“ | Name, Nummer, Rechte |
| „Anna darf nur den Lebensplan nutzen“ | Rechte: bewerbungen, lebensplan, lernen, erinnerungen, internet (Dokumente gehen immer) |
| „Der Lebenslauf eben ist der von Anna“ | wandert in ihren Bereich, bei dir ist er ausgeblendet |
| „Mach für Anna eine Bewerbung auf …“, „Mach den Lebensplan für Anna“ | STAN wechselt in ihren Bereich, jede Antwort beginnt mit „Für Anna Muster:“. Zurück mit „fertig mit Anna“, bei einem eigenen Thema oder nach einer Stunde Ruhe |
| „Schick es ihr“ | geht nach deinem Ja nur an ihre eingetragene Nummer, einen anderen Empfänger gibt es dort nicht |
| „Sperr Anna“ | kein Zugang mehr, der Bereich bleibt gespeichert |

- **Getrennt** sind Dokumente, Suche, Verlauf, Merkliste, Lebensplan, Karten und Erinnerungen. Mails, Kalender, Kontakte, PC, Aufträge und deine Bewerbungen gibt es für andere Personen
  nicht als Werkzeug: Fragt jemand nach deiner Bewerbung, kann STAN sie dort nicht finden.
- **Bewerbungen** entstehen nur aus dem Lebenslauf der Person. Steht darin oben der Name von jemand anderem, den STAN kennt, schreibt er keine. Ergebnis: Anschreiben als PDF und der Text
  für die Mail, kein Entwurf in deinem Gmail.
- **Verwechslung:** Zwei Annas unterscheidet er nach vollem Namen, sonst fragt er. Ein „Lebenslauf.pdf“ mit fremdem Namen ersetzt deinen nicht.
- **Ihr Bereich gehört ihr**, sobald sie selbst schreibt: Dann siehst du ihn nicht mehr. Du kannst noch Aufträge geben, das Ergebnis geht nur an sie. Sie kann ihn dir öffnen („Er darf in meinen
  Bereich sehen“). Technisch liegt alles auf deinem PC; wer an die Dateien kommt, kann sie lesen.
- **STAN auf deiner eigenen Nummer:** Deine Bekannten schreiben dort auch dir. STAN reagiert deshalb nur auf Nachrichten, die mit „Stan, …“ beginnen oder ihn zitieren, und liest dann mit, bis
  „Stan, fertig“ kommt oder eine Viertelstunde Ruhe ist. Seine Antworten beginnen mit „STAN:“. Alles andere lädt er nicht und markiert es nicht als gelesen. Dateien also erst nach „Stan, …“ schicken.
- Nicht dabei: Lernkurse im Takt für andere Personen, deren Mail und Kalender, endgültiges Löschen eines Bereichs per Chat.

Antworten über 3500 Zeichen werden geteilt. Eingehende Dateien (PDF, Excel, Bilder) werden wie Uploads
verarbeitet, auch ältere Formate (.doc, .xls, .odt, .rtf …) über das vorhandene LibreOffice. Gelesen wird in einem eigenen Prozess: Hängt oder stürzt eine beschädigte Datei
das Leseprogramm ab, meldet STAN sie nach spätestens vier Minuten als nicht lesbar und läuft selbst weiter. Standort, Kontaktkarte und Umfrage kommen als Text an.

Komfort im Chat:

- **Mehrere schnelle Nachrichten** („Hey“ + „was steht morgen an?“) werden zu einem Auftrag
  zusammengefasst (`whatsapp.debounce_s`, Standard 2 s). Befehle und Freigabecodes nie.
- **Zitieren**: Antwortest du per Wischen auf eine Nachricht, kennt STAN den Bezug. „ok“ auf eine
  Freigabe-Nachricht genügt, „und am Freitag?“ auf eine Terminliste geht an den Kalender.
- **Zwischenmeldung**: Dauert eine Antwort länger als `whatsapp.progress_after_s` (25 s), sagt STAN kurz Bescheid.
- **Sprachnachrichten** werden lokal transkribiert und wie getippter Text behandelt
  (`pip install -e '.[stt]'`). Mit Piper antwortet STAN auf Sprachnachrichten auch per Sprachnachricht, siehe unten.
- **Bilder** beschreibt ein lokales Vision-Modell (optional, siehe unten). Ohne läuft nur OCR.

## Bedienung

Im Chat (WhatsApp, Web, CLI):

| Eingabe | Wirkung |
|---|---|
| `kurz:` / `schnell:` / `detail:` vor der Frage | Antwortlänge und Gründlichkeit |
| `/neu` | neues Gespräch (Working Set leeren) |
| `/docs` | Dokumente mit IDs |
| `/alias D3 Noten` | Dokument benennen |
| `/aufgaben`, `/briefing` | offene Punkte |
| `/freigaben` | offene Freigaben |
| `ok K7P2Q` / `nein K7P2Q` | Freigabe erteilen/ablehnen (nur Owner) |
| `/stop`, `/weiter` | STOP setzen/aufheben |
| `/status` | Cockpit |
| `/mails`, `/senden ENT3` | neue Mails, Entwurf zum Senden freigeben |
| `/termine` | Kalender der nächsten 7 Tage |
| `/lernen`, `/lernen D3`, „frag mich ab“ | Lernabfrage starten. „weiß nicht“ zeigt die Lösung, „doch richtig“ korrigiert die Bewertung, „Karte falsch“ meldet eine Karte, „fertig“ beendet |
| `/karten` | Lernstand je Stapel |
| `/wetter`, `/news` | Wetter, gesammelte Meldungen |
| `/zurück`, `/zurück 12` | die letzten Änderungen mit Nummer, diese Änderung zurückdrehen (mehrere: `/zurück 12 13`) |
| `/erinnerungen` | geplante Erinnerungen (R1, R2 …). „Erinnere mich morgen um 9 an …“, „jeden Montag um 8 …“, „lösche R2“ |
| `/woche` | Wochenplan: Termine, Fristen, Erinnerungen, Mails mit Antwortbedarf, fällige Karten, drei Prioritäten |
| `/recherche THEMA`, „recherchier …“ | Hintergrundrecherche mit Bericht als Dokument |
| „was hab ich dir zu … gesagt?“ | durchsucht den gesamten Chatverlauf, auch ältere Teile |

Ansprechen geht auch natürlich: „Stan, was hab ich morgen?“, „Stan, erstelle Lernkarten aus D3“.

Am zuverlässigsten fragst du mit Dokument-ID oder Namen: „Was ist mein Schnitt laut D2?“ oder
„In der Notenübersicht …“. Ohne Angabe nimmt STAN das zuletzt hochgeladene bzw. besprochene Dokument
und sagt in der Antwort, welches es benutzt hat.

Dateien kommen über WhatsApp, die Web-UI, `stan import datei.xlsx --alias Budget` oder den
Inbox-Ordner `~/stan-data/documents/incoming/` (wird nach Stabilitätsprüfung übernommen) rein.

### CLI

```bash
stan chat
```

```bash
stan ask "kurz: Wie viele ECTS habe ich?"
```

```bash
stan docs
```

```bash
stan sql T2 "SELECT fach, note FROM t2_noten ORDER BY note"
```

```bash
stan search "Kündigungsfrist"
```

```bash
stan status
```

```bash
stan bench --runs 3
```

```bash
stan tune
```

```bash
stan erweiterung
```

## Gmail und Kalender

Einrichtung Schritt für Schritt: [GOOGLE.md](GOOGLE.md).

Trägt STAN einen Termin ein oder verschiebt ihn, sieht er, was zur selben Zeit schon im Kalender steht. „Auf welche meiner Mails hat niemand geantwortet?“ geht auch, und im Wochenplan stehen sie von selbst.

**Gäste** (`calendar_guests`): „Lade Nina zum Termin am Freitag ein“, „lade Tom wieder aus“, „sag für das Treffen am Montag zu“ (oder ab, oder vielleicht). Google verschickt die Einladung per Mail,
deshalb fragt STAN vorher nach. Verschiebt oder löscht er einen Termin mit Gästen, sagt er dir, dass sie davon noch nichts wissen.

**Fremde Kalender** (`calendar_setup`): Kalender, die du nur lesen darfst, gehören jemand anderem. STAN erinnert daraus an nichts und sieht nur hinein, wenn du danach fragst.
„Ignorier den Kalender von Kim“ gilt dauerhaft, „behandle den Uni-Kalender wie meinen eigenen“ schaltet Erinnerungen dafür ein, „welche Kalender beachtest du?“ zeigt alle.

**Weiterleiten**: „Leite die Mail von der Uni an Nina weiter“ nimmt den Text mit seiner Gestaltung und alle Anhänge mit. Davor steht nur, was du dazu sagen willst. Gesendet wird erst nach deinem „ja“.

## Lernkurse (lernkurs)

„Mach mir aus D3 einen Lernkurs, Klausur am 20. Februar“ oder ohne Buch: „Bring mir Spanisch bei, Anfänger, für den Urlaub“.

- **STAN bringt dir den Stoff bei.** Eine Einheit ist Unterricht: worum es geht, der Stoff Schritt für Schritt, jeder Fachbegriff erklärt, ein durchgespieltes Beispiel, das Wichtigste
  zum Schluss. Abgefragt wirst du nur, wenn du es willst („frag mich ab“, „Probeklausur“), und nur über Einheiten, die du schon hattest.
- **Ein Buch** wird an seinen eigenen Überschriften zerlegt, jede Einheit behandelt einen abgeschlossenen Abschnitt. Inhaltsverzeichnis und Kopfzeilen fallen weg. Zahlen, die nicht im
  Buch stehen, werden aus der Erklärung gestrichen. Ohne Buch kommt der Stoff aus dem Wissen des Modells und kann Fehler enthalten.
- **Von selbst:** Zu Beginn alle drei Stunden die nächste Einheit, zwischen 9 und 20 Uhr. „Jeden Morgen um 8 eine“, „alle 30 Minuten“, „nur Mo bis Fr“, „Pause bis Montag“.
  „Frag mich dazwischen auch ab“ mischt Fragen zu schon Gelerntem dazu, „nur noch Einheiten“ stellt das wieder ab.
- **Auf Zuruf:** „Nächste Einheit“, „Einheit 4 noch einmal“, „das mit dem Puffer verstehe ich nicht“, „mach mir ein Skript aus allem bisher“ (PDF).
- **„Bleib bei Einheit 1“** hält den Kurs dort an, bis du „weiter“ sagst. Von selbst kommt dann nichts mehr, auch keine Frage zu Späterem. Bremsen, Pausieren und Abstellen gelten sofort, ohne „ja“.
- **Mehrere Kurse** wechseln sich ab. „Ab jetzt nur Projektmanagement und Spanisch“ pausiert die übrigen, „wieder alles abwechselnd“ holt sie zurück, „Spanisch doppelt so oft“ geht auch.
- Beim Abfragen kommt nicht Gewusstes schneller wieder, vor der Prüfung alles noch einmal. Reicht der Takt nicht bis zur Prüfung, sagt STAN das.
- Kurse aus der Zeit davor (kurze Erklärung und Fragen) beginnen nach der Aktualisierung einmal von vorn als Unterricht. Die alten Karten ruhen, gelöscht wird nichts.

Aufbau: `stan/learning/course.py`, das Zerlegen eines Buchs in `syllabus.py`, Tests `tests/test_course.py`.

## Lernkarten

1. Skript schicken (PDF, Folien, Word).
2. „Stan, erstelle Lernkarten aus D3“. Das läuft im Hintergrund, STAN meldet sich, wenn die Karten fertig sind. Am PC geht es direkt mit `stan cards make D3`.
3. „frag mich ab“ oder `/lernen D3`.

Fällig sind Karten nach einem festen Plan: nicht gewusst → heute nochmal, gewusst → 1 Tag, 3 Tage, dann
immer länger. Mit `learning.daily_reminder: true` erinnert STAN abends per WhatsApp.

Lädst du eine neue Version des Skripts hoch, gelten die alten Karten als veraltet, und in der
Review-Inbox steht ein Hinweis.

Export für andere Programme (Anki o. Ä.):

```bash
stan cards export D3 --file statistik.tsv
```

## Bewerbungen (bewerbungen)

STAN führt eine Liste mit Stand: gefunden, beworben, antwort, gespräch, zusage, absage. Gesendete und eingehende Mails ändern ihn von selbst, auch wenn du direkt aus Gmail
schreibst oder die Absage von einer no-reply-Adresse kommt. Dafür muss die Stelle wörtlich in der Mail stehen. Nach zwei Wochen Stille schlägt er einmal eine Nachfrage vor.
Von Hand: „Trag ein: beworben bei X“, „Zeig meine Bewerbungen“, „Bei X hatte ich gestern das Gespräch“. Bewerbungen über Portale ohne Mail sieht er nicht.
Programm: `stan/services/applications.py`, Tests `tests/test_trackers.py`.

## Verträge und Ausgaben (vertraege)

Kontoauszug schicken (PDF, CSV oder Excel) und „Werte den aus“. STAN liest die Buchungen, prüft Betrag und Tag gegen den Auszug und die Summe gegen die Kontostände, und findet, was
regelmäßig abgeht. Geht die Summe nicht auf, sagt er das. Mehrere Auszüge dürfen sich überschneiden; wird etwas teurer, fällt es auf.
Kündigungsfristen stehen auf keinem Auszug: „Das Fitnessstudio läuft bis 30.6., drei Monate Frist, verlängert sich um ein Jahr“, oder den Vertrag schicken. Erinnert wird drei Wochen und
drei Tage vorher. „Was gebe ich im Monat aus?“ zeigt den Schnitt je Kategorie; auf Wunsch übernimmt er ihn in den Lebensplan.
Programm: `stan/services/contracts.py`, Tests `tests/test_trackers.py`.

## Websuche, News, Wetter

Websuche braucht einen lokalen SearXNG-Server (Docker oder Podman):

```bash
cd ~/stan/deploy/searxng && SEARXNG_SECRET=$(openssl rand -hex 32) docker compose up -d
```

Dann in `stan.yaml`:

```yaml
online:
  searxng_url: http://127.0.0.1:8888
  weather_place: Köln
  news_feeds:
    - https://www.tagesschau.de/xml/rss2
  news_keywords: ["Projektmanagement", "Werkstudent", "DAX"]
```

Sucht STAN von sich aus oder nach fremdem Text mit deinem Namen, Kontakten, Telefonnummern oder Mailadressen, fragt er vorher (bei deinem direkten Auftrag nicht), weil
sie an externe Suchmaschinen gehen. Webseiten im lokalen Netz (Router, llama-server, Sidecar) ruft STAN nie auf.

**Recherche** („recherchier Wärmepumpen-Förderung 2027“) läuft im Hintergrund: bis zu 3 Suchanfragen,
höchstens 5 Quellen gelesen, Bericht mit nummerierten Quellen als Dokument abgelegt (danach normal
befrag- und zitierbar), Kurzfazit per WhatsApp. Themen mit persönlichen Begriffen startet STAN nicht.

**Seiten, die erst per Skript entstehen** (viele Karriereseiten): Liefert eine Seite kaum Text, lädt STAN sie zusätzlich mit einem
unsichtbaren Chrome, Chromium, Edge oder Brave, falls installiert. Firefox reicht dafür nicht. Er benutzt ein leeres Profil ohne deine
Anmeldungen und kommt nur an öffentliche Adressen. Unter Status steht „Skript-Webseiten“, wenn ein passender Browser gefunden wurde.
Seiten, die automatische Besucher aussperren (StepStone, Indeed), bleiben zu; STAN umgeht das nicht.

**Stellensuche** (`job_search`): fragt die Datenbank der Bundesagentur für Arbeit ab und liest dort auch die ganze Anzeige. Die Schnittstelle
ist öffentlich, aber nicht offiziell zugesichert, sie kann sich ändern. Übertragen werden Suchwort, Ort und Filter.

**Job-Alarme per Mail:** Portale, die Programme aussperren, schicken dir neue Stellen selbst, wenn du dort einen Alarm an dein Gmail
einrichtest. STAN liest daraus Titel, Firma, Ort und Link und sucht die ganze Anzeige bei Bedarf woanders.

**Frühere Ergebnisse:** Suchtreffer, gelesene Seiten und Mails bleiben lokal abgelegt (die letzten 300), damit du später
nach den Links fragen kannst, ohne dass STAN neu suchen muss.

**Listen abarbeiten** (`work_list`): „Prüf alle Bewerbungen“, „Schreib zu allen Stellen ein Anschreiben mit Mailentwurf“, „Mach je Kunde eine Rechnung“. Läuft im Hintergrund, bis zu 150 Einträge.
- **Einmal planen, dann abarbeiten.** STAN überlegt einmal, was je Eintrag herauskommen soll und welche Unterlagen er dafür braucht, und liest sie einmal. Danach genügt je Eintrag meist ein Zug des Modells,
  die Datei baut das Programm: Schrift, Ränder, Briefkopf kosten keine Denkzeit.
- **Endkontrolle.** Jedes neue oder geänderte Ergebnis liest er samt Dateiname und Mail noch einmal gegen Auftrag und Unterlagen. Was nicht stimmt, geht zurück, bis zu drei Anläufe, danach auf einem anderen Weg.
  Bleibt etwas falsch, bekommst du es nicht, sondern den Grund. Reste eines misslungenen Anlaufs nimmt er selbst wieder weg.
- **Eine Nachricht am Ende** mit allem, was fertig ist und was nicht. Mehr als sechs PDF kommen als eine Datei mit Inhaltsverzeichnis, einzeln auf Zuruf. Hängt eine alte Fassung an einem Mailentwurf, tauscht er sie dort aus.
- **Unterbrechungen.** Neustart, Stromausfall, kein Internet, Google oder das Modell kurz weg: Es geht an derselben Stelle weiter, nichts entsteht doppelt. Ein Eintrag, an dem es immer wieder hakt, hält die anderen nicht auf.
- Ist ein Link gesperrt, sucht STAN dieselbe Sache auf einer anderen Seite und nennt dir die Quelle. Gesendet oder gelöscht wird nichts. „Halt die Liste an“ stoppt nach dem aktuellen Schritt.

**Aufträge zu Ende bringen** (`keep_working`): Was nicht in eine Antwort passt (viele Seiten sichten, alles bewerten, ein Dokument pflegen),
läuft im Hintergrund in Runden weiter, bis es fertig ist. Dabei behält er im Kopf, was er gelesen und getan hat: über alle
Runden, über einen Neustart und vom Gespräch in den Hintergrund. Erst wenn der Arbeitsspeicher voll ist, schreibt er das Wichtige auf und räumt Älteres weg; die letzten
Schritte bleiben im Wortlaut. Wartet er auf dein „ja“, macht danach derselbe Auftrag weiter. Du bekommst eine Nachricht am Ende, mit Datei und Push, keine
Zwischenankündigungen. STAN startet das selbst, auch wenn eine Antwort an Zeit, Schritten oder Platz scheitert oder er nach echter Arbeit nur noch
ankündigt. Abschalten: `agent.finish_jobs: false`.
- „Wie weit bist du?“, „Bremen bitte nicht“ oder „Halt den Auftrag an“ gehen jederzeit; Ergänzungen gelten ab dem nächsten Schritt.
- Es gibt keine Zeitgrenze. Kommt er mehrmals hintereinander nicht voran, hält er an, behält alles bisher Erreichte und sagt, woran es liegt. „Mach weiter“ setzt genau dort fort, nichts beginnt von vorn.
- Geht es um viele gleichartige Dinge, übergibt er sie an die Listenabarbeitung (oben) und macht mit deren Ergebnis weiter.
- Gespeicherte Abläufe und Anleitungen nutzt er auch dabei: Für jede Stelle läuft zum Beispiel der Bewerbungsablauf mit, so wie du ihn eingerichtet hast. Bei mehreren Stellen gehen alle zusammen in die Liste.
- Am Ende kommen die fertigen Dateien. Rohtexte (md, txt), die nur auf dem Weg dahin entstanden, bleiben in den Dokumenten. Fehlt einem Entwurf der Anhang, den die anderen haben, fällt das vor dem Bericht auf.
  Wird er mittendrin unterbrochen, geht es im selben Schritt weiter.
- Er hat dabei dieselben Werkzeuge wie im Chat. Was deine Freigabe braucht, fragt er mit dem Bericht an und macht nach dem „ja“ weiter (siehe „Freigaben und Sicherheit“). Sobald Mails, Dokumente oder Kalender gelesen wurden, öffnet STAN nur noch
  Links aus Ergebnissen und Seiten von Portalen, die du im Auftrag nennst.

**Dateien erstellen** (`create_file`): Was jemand liest oder bekommt, wird ein PDF, zum Bearbeiten Word, Tabellen als Excel; md nur auf Wunsch.
- „Mach daraus ein PDF“ wandelt ein vorhandenes Dokument um, ohne den Text neu zu schreiben.
- **Briefe sehen aus wie deiner.** Hast du STAN ein eigenes Anschreiben geschickt (PDF oder Word), nimmt er es bei jedem Brief von selbst zum Vorbild: Schrift, Farben, Linien, Absenderkopf,
  Datum, Betreff, Abstände, Blocksatz. Fehlen im Text Absender, Datum oder der Name unter dem Gruß, ergänzt er sie von dort. Was hinter der Unterschrift steht (Prüfvermerke), kommt nicht in
  die Datei. Getrennte oder zusammengeklebte Wörter setzt er zusammen oder auseinander, läuft der Brief knapp über, rückt er auf eine Seite. Ein neueres eigenes Anschreiben löst das alte ab.
- „Nimm D9 als Vorlage“: STAN misst Seitenränder, Schriftart, Größe, Zeilenabstand, Farben und die Anordnung von Absender, Datum und Betreff an einer PDF- oder
  Word-Datei und wendet sie an. Auch die genaue Schrift: Fehlt sie auf dem PC, holt STAN sie einmal von Google Fonts oder nimmt eine maßgleiche; dorthin geht nur der Name der Schrift. Logos, Bilder und mehrere Spalten gehen nicht.
  Steht die Gestaltung nur beschrieben in einem Text, setzt er sie selbst um. Beim späteren Ändern bleibt sie erhalten.
- Gleicher Name und ähnlicher Inhalt heißt neue Fassung. Steht unter demselben Namen etwas ganz anderes („Rechnung.pdf“ von zwei Firmen), bleiben beide
  sichtbar. Hängt die alte Fassung noch an einem Mail-Entwurf, sagt er es und kann den Anhang tauschen. „Nimm wieder die alte“ geht auch.

- **Kaputtes geht nicht raus.** Bevor eine Datei an dich, an einen Mailentwurf oder in einen Bericht geht, prüft STAN das fertige Blatt: Platzhalter, Prüfvermerke, fehlender Text, sichtbare Formatzeichen, doppelte Absätze,
  zwei Schriften, Überlauf. Was hängen bleibt, bessert er nach oder nennt dir den Grund. Ein Muster mit gewollten Lücken geht mit „als Muster“.

**Präsentationen**: „Mach daraus eine Präsentation“ ergibt eine PowerPoint-Datei, die du weiterbearbeiten kannst. Jede Überschrift wird eine Folie, mit Stichpunkten, Tabellen und Bildern; zu volle Folien teilt
STAN auf. „Mit Notizen für mich“ schreibt Sprechernotizen darunter.

**Diagramme** (`diagramm`): „Zeig mir meine Ausgaben je Monat als Diagramm“. Die Zahlen kommen aus einer deiner Tabellen oder aus dem Gespräch. Es gibt Linie, Säulen, Balken, gestapelte Säulen, Anteile, Punkte und
Verteilung; sagst du nichts, sucht er die passende Art aus. Das Bild kommt in den Chat und lässt sich in PDF, Word und Präsentationen einsetzen, genauso wie jedes andere Bild, das du geschickt hast.
Die Zahlen stecken im Bild mit drin, STAN kann sie später noch nachlesen.

**Dokumente ändern** (`edit_document`): Was STAN erstellt hat (md, txt, csv, pdf, docx, xlsx) und jede Textdatei (auch json, html, ics, log …) kann er ergänzen, stellenweise ändern oder
neu schreiben. Es entsteht eine neue Fassung mit neuer Kennung, die alte bleibt im Archiv; die alte Kennung (z. B. D12) führt zur neuen.
In **Word-Dateien von dir** ersetzt und ergänzt er einzelne Stellen, die Gestaltung bleibt. PDF-Dateien von dir bleiben unverändert, davon legt er eine eigene Fassung an.

**Tabellen ändern** (`edit_table`): einzelne Zellen, oder alles, worauf eine Bedingung zutrifft: „Lösch alle bezahlten Rechnungen aus der Liste“, „setz alles aus Kiel auf erledigt“, „häng die drei Neuen unten an“.
Das geht mit Excel und CSV, auch bei tausend Zeilen in einem Schritt. Fallen Zeilen weg oder kommen welche dazu, wandern Formeln, Summen, Diagramme, Farben und Auswahllisten auf allen Blättern mit. Neue Zeilen rechnen
wie die Zeile darüber, LibreOffice rechnet danach alles neu. Bei CSV bleiben Trennzeichen, Kommazahlen und führende Nullen (Postleitzahlen, Telefonnummern), wie sie waren. Zurückdrehen geht immer.

Dateien, die er nicht selbst lesen kann (Video, Programme), wirft er nicht weg: Sie liegen unter `~/Downloads/STAN`, und er arbeitet dort mit Befehlen weiter.

**Empfänger**: Mailadressen und Nummern übernimmt STAN nur, wenn du sie genannt hast, sie in den Kontakten stehen oder er sie wirklich gelesen hat (Mail,
Anzeige, Webseite, Dokument). Eigene Notizen und Vermutungen zählen nicht; dann bleibt der Empfänger leer und er sagt es. Die Freigabefrage nennt den Kontakt
oder weist darauf hin, dass die Nummer zu keinem gehört. Dir selbst schreibt er nie über eine Freigabe, Antworten und Berichte kommen von allein.

**Mail-Entwürfe**: STAN sieht alle Entwürfe in Gmail (`mail_drafts`), auch von dir angefangene, und ändert Text, Empfänger und Anhänge darin, ohne Formatierung,
Verlauf oder deine eigenen Anhänge zu verlieren. `mail_mark` setzt gelesen, Stern, Labels und Archiv.

## Erinnerungen und Wochenplan

- „Erinnere mich in 20 Minuten an die Wäsche“, „morgen um 9 an den Zahnarzt“, „werktags um 7:30 an Vitamin D“.
  Wiederholung: täglich, werktags, wöchentlich, alle zwei Wochen, monatlich (am 31. heißt: am letzten Tag), jährlich, dazu jedes N-te Mal („alle 3 Monate“) und
  ein Ende („bis 30. Juni“). Zustellung per WhatsApp (und Push, falls eingerichtet).
- War der PC aus, kommt die Erinnerung beim Start mit dem Hinweis „verspätet“. Wiederholungen werden
  nicht mehrfach nachgeholt.
- Sonntags ab 18 Uhr schickt STAN den Wochenplan (`whatsapp.weekly_plan`, `weekly_plan_hour`). Jederzeit: `/woche`.

## Sprachnachrichten und Sprachantwort (optional)

Transkription eingehender Sprachnachrichten (lokal, CPU):

```bash
cd ~/stan && .venv/bin/pip install -e '.[stt]'
```

Antwort zusätzlich als Sprachnachricht (Piper, offline):

```bash
sudo apt install ffmpeg
# Piper-Binary von github.com/rhasspy/piper (Release für Linux x86_64) nach /opt/piper entpacken,
# deutsche Stimme (z. B. de_DE-thorsten-high.onnx + .onnx.json) daneben legen.
```

```yaml
voice:
  reply_with_voice: true
  piper_bin: /opt/piper/piper
  piper_model: /opt/piper/de_DE-thorsten-high.onnx
```

Vorgelesen wird eine Kurzfassung ohne Quellenangaben, Links und Freigabecodes. Der volle Text kommt immer mit.

## Bildverständnis (optional)

Ein zweiter llama-server mit Vision-Modell (z. B. Qwen2.5-VL-7B Q4 + mmproj, ca. 6 GB RAM):

1. Modell und mmproj nach `/opt/models`, Pfade in `~/.config/stan/llama.env` (`VISION_MODEL`, `VISION_MMPROJ`).
2. `systemctl --user enable --now stan-vision`
3. `stan.yaml`: `vision: {enabled: true}`

Schickst du Bilder ohne Text, sortiert STAN sie auf dem PC ein und sagt in einem Satz, was drauf ist und wo es liegt. Mehrere
Bilder hintereinander beantwortet er zusammen. Den Ordner wählt das Vision-Modell nach Inhalt, Datum und den Ordnern, die es in
`Bilder` und `Dokumente` schon gibt. Der Dateiname beginnt mit dem Datum: Aufnahmedatum aus der Datei, sonst der Tag, an dem du es
schickst (WhatsApp entfernt das Aufnahmedatum, außer du schickst das Bild als Dokument). Überschrieben wird nichts. Falsch
einsortiert: „leg das nach …“. Abschalten: `vision: {sort: false}`. Mit Text dabei macht STAN, was du schreibst. Mit Frage
(„wann ist die Deadline?“) fließt die Beschreibung in die Antwort ein. Die Beschreibung steht beim Bild selbst und
wird dort gefunden. Willst du später noch etwas wissen, sieht STAN sich das Bild noch einmal an. Ein Foto ohne Schrift
ist kein Fehler und taucht in keinem Briefing auf. Auf CPU dauert ein Bild je nach Modell 20–90 Sekunden.

## Geschwindigkeit

Auf CPU bremst vor allem das Einlesen des Prompts. STAN hält ihn deshalb klein und im Cache:

- **Ein Aufruf statt zwei:** Braucht eine Frage kein Werkzeug, steht die Antwort direkt in der
  Schrittentscheidung (`agent.inline_answer`). Bei `detail:` wird weiterhin separat geschrieben.
- **Vorwärmen und Cache über Neustarts:** Beim Start lädt STAN die gesicherten Slot-Caches oder
  berechnet den Systemprompt vor (`llm.warmup`, `llm.persist_slots`). Gesichert wird alle 30 Minuten,
  wenn das Modell frei ist, und beim Beenden, in `~/.cache/stan/slots`.
- **STANs eigener Code** hält Dokumente und Einstellungen im Speicher und liest nur neu, was sich geändert hat. Auch mit tausend Dokumenten bleibt er unter einer Zehntelsekunde je Nachricht.
- **Bildanalyse und Hintergrundjobs** laufen nicht gleichzeitig.

**Einmal ausmessen lassen:** `stan tune` probiert auf deinem PC aus, mit wie vielen Kernen, welcher Portionsgröße und welchem Vorausraten das Modell am schnellsten ist, und übernimmt das Beste
in `llama.env` (die alte Fassung liegt als `llama.env.vorher` daneben). Am Modell und an seiner Genauigkeit ändert sich nichts. Es dauert 10 bis 20 Minuten, solange antwortet STAN nicht; Nachrichten
beantwortet er danach. Nach einem neuen Modell oder einer neuen llama.cpp-Version lohnt es sich wieder.

```bash
stan tune
```

Selbst einstellen (einmalig, kein Code):

1. **BIOS:** PBO bzw. 105-W-Modus für den 9700X (ab Werk 65 W) und das **EXPO**-Profil für den RAM,
   falls die Riegel mehr als 4800 können. Das Schreibtempo hängt fast direkt am Speichertakt.
2. **CPU-Governor:**
   ```bash
   sudo apt install linux-tools-common linux-tools-$(uname -r)
   sudo cpupower frequency-set -g performance
   ```
3. **llama-server:** In `~/.config/stan/llama.env` ist `LLAMA_EXTRA="-ctk q8_0 -ctv q8_0"`
   (8-Bit-KV-Cache) vorbelegt. Ein Draft-Modell für spekulatives Dekodieren steht dort als Kommentar.

Messen, vorher und nachher:

```bash
stan bench --runs 3
```

Die Tabelle zeigt pro Fall kalt (neues Gespräch) und warm (Folgefrage): Zeit, Modellaufrufe,
Cache-Anteil, Einlese- und Schreibtempo. Richtwerte: Einlesen 100–250 t/s, Schreiben 20–35 t/s,
warm über 80 % Cache. Sprachnachrichten schneller: `voice.whisper_model: base`.

Zum Vergleichen von Fassungen gibt es Messungen, die kein Modell brauchen. Welche das sind und was sie ergeben haben, steht in [MESSEN.md](MESSEN.md).

## Skills: eigene Abläufe

STAN kann sich mehrstufige Abläufe selbst bauen, verbessern und ausführen, z. B. „Bewerbung aus Stellenanzeige
bis zum Mailentwurf“. Ein Skill ist kein Programmcode. Er ist eine geprüfte Kette aus vorhandenen Bausteinen:

- **Schritt** = Anweisung + optional *ein* Werkzeug (`web_open`, `mail_draft`, `calendar_add`, `github_read` …).
- **uses:** welche Daten der Schritt sieht: `eingabe` (z. B. die Stellenanzeige), `schritt2`, Dokumente wie `D3`.
  Lange Vorgaben (Workflow-Datei, Humanizer, Lebenslauf) stehen als Dokument im Skill und werden nicht abgeschrieben.
  Liegt eine neue Version des Lebenslaufs vor, nimmt STAN automatisch die aktuelle.
- **bind:** ein Werkzeug-Argument kommt unverändert aus einem Schritt, z. B. `body = schritt3`. Der Mailtext ist dann
  genau der überarbeitete Text, und das Modell füllt nur Empfänger und Betreff. Anhänge: `attachments = schritt6,D3`.
  Stehen alle Argumente in bind, braucht der Schritt keine Anweisung und kein Modell.
- **fields:** mehrere benannte Angaben in einem Schritt holen (`mail: Adresse, sonst leer`). Später einzeln nutzbar als `schritt1.mail`.
- **revise:** einen früheren Text prüfen (`revise = schritt2`). STAN schreibt nur die Änderungen, der Rest bleibt Buchstabe für Buchstabe stehen.
- **text:** fester Text mit Platzhaltern wie `{schritt1.anrede}`, `{schritt3}`, `{heute}`. Den setzt das Programm ein, ohne Modell. Zeilen ohne Angabe fallen weg.

Passt die Eingabe nicht zum Ablauf (Bewerbung ohne Stellenanzeige), bricht er ab und sagt, was fehlt, bevor ein Entwurf oder Dokument entsteht. Nimmt STAN eine frühere Nachricht als Eingabe,
sagt er, welche.

**Umbauen kann nichts kaputt machen.** Beim Speichern prüft STAN jeden Schritt: Gibt es das Werkzeug, passen die Angaben, fehlt eine nötige? Sonst wird die Änderung abgelehnt. Bleibt eine geänderte Fassung im Einsatz trotzdem
stecken, bevor sie etwas bewirkt hat, läuft sofort die letzte, die nachweislich durchlief, und du liest es im Ergebnis. Ist die Datei eines Ablaufs beschädigt, gilt die letzte lesbare Fassung.

**Ein Ablauf ändert sich nur mit deinem „ja“.** Die Frage zeigt die geänderten Stellen (bisher → neu), nicht den ganzen Text. Ändert sich nichts, wird auch nicht gefragt.
Ein Textschritt, der nur davon redet, eine Datei anzulegen, wird gar nicht erst gespeichert.
Steckt so einer noch in einem alten Ablauf, holt STAN beim Update den heilen Schritt aus der letzten guten Fassung zurück. Die beschädigte bleibt im Verlauf liegen.

So geht es im Chat:

```
Erstelle eine Automatisierung: Ich schicke dir eine Stellenanzeige, du schreibst mit D4 (Workflow),
D5 (Humanizer) und D3 (Lebenslauf) die Bewerbung und legst den Mailentwurf an. Auslöser: Stellenanzeige.
```

- Danach genügt eine Nachricht mit „Stellenanzeige: …“ (Text, Link oder PDF), oder `/skill bewerbung …`.
  Mehrere auf einmal gehen als Liste: „Schreib für alle Stellen aus D87 eine Bewerbung“. Ist ein Link inzwischen tot, nimmt STAN den Text, den er dort zuletzt gelesen hat, und sagt es dazu.
  Der Ablauf läuft im Hintergrund als ein Gespräch: Jedes Dokument wird nur einmal gelesen, bei mehreren Läufen
  hintereinander auch über den Lauf hinaus. Wird es zu lang, beginnt es neu mit den Daten des Schritts. Das Ergebnis kommt per WhatsApp, alle Zwischenschritte liegen als Dokument ab.
- „optimiere/ergänze die fehlenden Schritte“, „nimm den Humanizer auch in Schritt 2“: STAN ändert den Skill direkt.
  Jede Fassung wird unter `ROOT/skills/.history/` gesichert. „Nimm wieder die alte Fassung“ holt sie zurück, auch von gelöschten Skills.
- Ändern heißt nicht neu schreiben: Name, Titel, Zweck, Dokumente und einzelne Textstellen ändert STAN direkt (`skill_edit`), auch in langen Anleitungen.
  Benutzt eine Prüfaufgabe den Skill, zieht sie bei einem neuen Namen mit um. Ein Ablauf hat bis zu 20 Schritte.
- **Fest eingebaute Funktionen** (Lebensplan, Lernkarten, Recherche, Prüfaufgaben …) sind Teil des Programms. „Prüf mal, wie gut der Lebensplan arbeitet“ geht
  trotzdem: STAN sieht sich mit `skill_show` die Beschreibung aus dieser Datei an, liest die Programmdateien und schlägt Verbesserungen vor. Eigene Änderungen
  am Programm behält `deploy/update.sh`. Lädt STAN nach einer Änderung nicht mehr, gilt sie nicht: Der Programmordner ist sofort wieder wie vorher. Ist trotzdem eine kaputte
  Fassung installiert, holt die Wache (`stan/wache.py`) vor dem Start die letzte zurück, die funktioniert hat, und STAN sagt dir das. Passen sie nicht mehr zur neuen Version, legt es sie beiseite und sagt es.
- Ändert STAN sein eigenes Programm, muss es danach nicht nur laden, sondern im Probelauf (`stan/probe.py`) antworten, Dateien erstellen, eine Lerneinheit bringen und vor dem Senden fragen.
  Sonst ist die Änderung sofort zurückgenommen.
- Feste Vorgaben je Schritt gehen auch: „als PDF“, „mit D9 als Vorlage“, „Lebenslauf D5 immer anhängen“.
- `/skills` listet alle Skills, `/skill NAME` zeigt einen, `/skill NAME EINGABE` startet ihn.
- Sicherheit wie überall: Werkzeuge laufen über den Executor (Audit, STOP). Gesendet wird nur nach `ok CODE`.
  Startet STAN mitten in einem Lauf neu, geht es genau dort weiter; kein Schritt wirkt doppelt.

**Skills auf GitHub finden:** „Such auf GitHub passende Skills zum Designen von PDFs und Bewerbungen und für Diagramme und berichte mir den Mehrwert“. STAN durchsucht fünf große Sammlungen
nach Name und Zweck, dazu GitHub selbst, sieht sich die besten an und berichtet: was sie bringen, was er schon kann, was hier fehlt. „Nimm die ersten zwei“ übernimmt genau die angesehene
Fassung. Hat sie sich seitdem geändert oder hat er sie noch nicht gezeigt, fragt er vorher. Ist GitHubs Abfragelimit erreicht (60 je Stunde), liest er auf anderem Weg weiter, nur die Suche
nach Repositories wartet.

**Neue Fähigkeiten von GitHub lernen:** „Lern dir aus anthropics/skills an, wie man interne Mitteilungen schreibt“.
STAN sucht im Repository nach Anleitungen (`SKILL.md`), nennt Zweck, Quelle und was davon hier *nicht* geht (z. B.
Python-Skripte), und übernimmt sie nach deinem „ja“. Danach kennt er sie in jedem Gespräch und lädt sie selbst, wenn
eine Aufgabe dazu passt. Er führt nichts aus dem Repository aus: Eine Anleitung, die im Kern ein Programm braucht,
hilft ihm nur teilweise. Eigene Vorgehensweisen: „Merk dir als Skill, wie ich meine Wochenberichte haben will: …“.
Löschen: „Lösch den Skill NAME“ (Kopie bleibt in `.history`).

**Bewerbung:** Der fertige Ablauf wertet die Anzeige aus und gleicht sie mit dem Lebenslauf ab, schreibt den Brieftext, prüft ihn Satz für Satz
gegen Lebenslauf, Bewerbungsregeln und Humanizer und nennt dabei nur die Änderungen. Briefkopf, Datum, Betreff, Gruß und Begleitmail setzt das
Programm ein. Heraus kommen das Anschreiben als PDF und ein Gmail-Entwurf mit Anschreiben und Lebenslauf im Anhang. Ältere Fassungen erneuert STAN beim
Start selbst; hast du Schritte selbst geändert, bleiben sie. Die vorige Fassung liegt in `.history`. Ist nur ein Link da und die Seite gesperrt, bricht er
ab und bittet um Text oder PDF, statt etwas zu erfinden.

**GitHub als Vorbild:** „Such auf GitHub nach Umsetzungen für Anschreiben-Generatoren und bau das als Skill nach“.
STAN liest öffentliche Repositories nur lesend (README, Dateien) und übernimmt die *Idee* als Skill. Er führt
nichts daraus aus. Optional ein Token mit Leserechten in `secrets.env`: `STAN_GITHUB_TOKEN=…` (sonst 60 Abfragen
pro Stunde). Ausschalten mit `github.enabled: false`.

**Indeed und LinkedIn:** Für Bewerber gibt es keine offizielle Schnittstelle zum Hochladen. Indeed Apply ist nur
für Arbeitgeber und Partner mit Vertrag. LinkedIn verbietet Bots in den Nutzungsbedingungen, das Konto kann
gesperrt werden. STAN lädt dort deshalb nichts hoch. Sinnvoll ist ein zusätzlicher Skill-Schritt
„Bewerbungspaket“: Kurzprofil, Antworten auf typische Screening-Fragen und Anschreiben zum Einfügen.

## Programme für viele Dinge auf einmal (programm)

Einzeln nachsehen heißt: Das Modell liest jedes Ergebnis und schreibt jeden nächsten Aufruf. Bei 300 Mails sind das 300 Runden. Für so etwas schreibt STAN ein kurzes Programm, das seine Werkzeuge selbst
in einer Schleife aufruft (`stan/agent/program.py`). „Wie viel habe ich dieses Jahr laut Mails bei Amazon ausgegeben?“, „Welche meiner 200 Dokumente nennen eine Kündigungsfrist?“

- Gezählt und gerechnet wird genau, nicht geschätzt. Wo ein Urteil nötig ist („Ist das eine Rechnung?“), fragt das Programm je Eintrag das Modell.
- Es hat kein Netz, sieht deine Dateien nur lesend und keine Zugangsdaten. Alles, was etwas bewirkt, geht durch dieselben Prüfungen und Freigaben wie sonst.
- „Behalte das als Werkzeug“ speichert es als Skill. Danach läuft es auf Zuruf oder als Prüfaufgabe.

## Gründlich überlegen (nachdenken)

Normal antwortet STAN sofort. Bei schwierigen Fragen (abwägen, planen, knifflige Logik) nimmt er sich vorher ein bis zwei Minuten zum Nachdenken, wenn das Modell es für nötig hält oder du es sagst
(„überleg dir das gründlich“).

## Ausführen statt Ankündigen

Kleine lokale Modelle antworten gern mit „Ich lege das jetzt an …“, ohne etwas zu tun. Das Modell gibt deshalb zu jeder Antwort an, wie es steht, und der Code
vergleicht das mit dem, was wirklich gelaufen ist. Passt es nicht, arbeitet STAN weiter oder übergibt den Rest an den Hintergrund, statt dir eine Ankündigung
zu schicken. Was ausgeführt wurde und was noch auf dich wartet, steht im Verlauf, den das Modell bei der nächsten Nachricht sieht.

## Handy-Push (ntfy)

WhatsApp meldet am Handy nichts, wenn du im Chat mit dir selbst schreibst. Dafür gibt es Push über die App **ntfy** (Android/iOS):

```bash
~/.local/share/stan/venv/bin/stan push
systemctl --user restart stan
```

Der erste Befehl schaltet Push ein, zeigt den Kanal zum Abonnieren und schickt eine Probenachricht. Der Kanalname ist wie ein
Passwort, nicht weitergeben. Statt `https://ntfy.sh` geht in `stan.yaml` auch ein eigener Server (`notify: ntfy_url`).

Gemeldet werden: Antworten, die länger als 60 Sekunden gebraucht haben (`answers_after_s`, abschalten mit `answers: false`), fertige
Listen, Recherchen und Abläufe, Prüfungen, Erinnerungen, wichtige Mails, nahe Termine und Freigaben. Im Push steht nur, dass etwas
fertig ist, bei Abläufen auch deren Name; der Inhalt bleibt in WhatsApp. Ist WhatsApp gerade getrennt, kommt der Hinweis trotzdem.

## Zugriff auf deinen PC

Wofür es kein eigenes Werkzeug gibt, nutzt STAN deinen Rechner direkt: `pc_shell` (jeder Befehl), `pc_read` (Dateien und Ordner, auch PDF, Word, Excel)
und `pc_write` (Dateien anlegen, ändern, Dokumente aus dem Chat in einen Ordner legen). Damit hängt nichts mehr daran, ob jemand an ein passendes Einzelwerkzeug gedacht hat.

- **Er fragt nicht.** Was du ihm aufträgst, führt er aus, mit denselben Rechten wie du. Programme, die er startet, dürfen weiterlaufen; für lange Befehle
  gibt er sich selbst mehr Zeit (bis zu zwei Stunden).
- **Nachsehen läuft abgeschottet** (bubblewrap, bei Ubuntu-Desktop normalerweise dabei): alles lesbar, nichts beschreibbar, kein Netz.
- **Nach fremdem Text und im Hintergrund** arbeitet er ebenfalls ohne Rückfrage, aber in einem Arbeitsbereich: Schreiben geht nur in deinen sichtbaren
  Ordnern (Dokumente, Downloads, Projekte …), ohne Netz. So kann eine präparierte Mail oder Webseite nichts installieren und nichts verschicken. Dateien in
  diesen Ordnern kann er dabei ändern oder löschen; dagegen hilft das Backup. Fehlt bubblewrap, fragt er in diesem Fall.
- `pc_write` legt die alte Fassung in `~/stan-data/pc-sicherung/`. „Mach das rückgängig“ dreht die Änderung zurück.
- Seine eigenen Einstellungen (`~/.config/stan/stan.yaml`) kann er lesen und auf Wunsch ändern. Eine Fassung, mit der er nicht mehr startet, schreibt er nicht.
- **Unsichtbar bleiben** SSH- und andere Schlüssel, Passwortspeicher, Browser-Profile und STANs eigene Daten und Zugänge. Weitere Ordner: `pc.private`.
- **Nicht möglich** sind Befehle mit `sudo`: Dafür bräuchte er dein Passwort.
- Lieber gefragt werden: `pc: {ask: true}` in `~/.config/stan/stan.yaml`. Ganz abschalten: `pc: {enabled: false}`.

## Webseiten bedienen (browser)

`web_open` liest eine Seite. Mit `browser` bedient STAN sie: suchen, filtern, Knöpfe drücken, Formulare ausfüllen, Dateien hoch- und herunterladen (`stan/connectors/surf.py`).

- **Beim ersten Mal** richtet er sich das Steuerprogramm (Playwright) und, falls kein Chrome da ist, einen eigenen Browser ein, in `~/.cache/stan/browser`. Dafür braucht es Node 20 oder neuer.
- **Eigenes, leeres Profil.** Deine Anmeldungen und Lesezeichen sieht er nicht, er ist nirgends angemeldet.
- **Abschicken nur mit deinem „ja“**, sobald im Formular eine Nachricht, eine Mailadresse, eine Telefonnummer, ein Passwort oder eine Datei steckt. Du siehst vorher, was wohin geht. Suchen und Filter fragen nicht.
- Meldungsfenster klickt er weg und sagt, was drinstand. Heruntergeladenes landet bei deinen Dokumenten.
- Anmeldesperren, Captchas und Verbote der Betreiber umgeht er nicht.

## Fremde Dienste anbinden (erweiterung)

Fehlt ein Werkzeug, bindet STAN ein fertiges an, über MCP, den Standard dafür: Notion, Spotify, Home Assistant, Datenbanken und tausende mehr (`stan/connectors/extensions.py`). „Verbinde dich mit Notion“ genügt:

1. Er sucht im offiziellen MCP-Verzeichnis und bei npm, viel Genutztes zuerst.
2. Er schlägt eins vor. **Fremder Code läuft erst nach deinem „ja“**, danach abgeschottet: Deine Schlüssel, Passwörter und STANs Daten sieht das Programm nicht. Die Fassung bleibt fest, bis du neu verbindest.
3. Braucht der Dienst einen Zugang, nennt er dir den Namen. Den Schlüssel gibst du am PC ein, nie im Chat:

```bash
stan erweiterung schluessel NOTION_TOKEN
```

Viele Dienste beschreiben ihre Schnittstelle selbst (OpenAPI). Die benutzt STAN ganz ohne fremdes Programm (`stan/connectors/openapi.py`): rund 2.600 stehen in einem öffentlichen Verzeichnis (APIs.guru),
jede andere geht über die Adresse ihrer Beschreibung („Verbinde dich mit https://…/openapi.json“). Dein Schlüssel geht dabei nur an diesen einen Dienst. Das Verzeichnis ist nicht überall frisch; antwortet
ein Dienst nicht mehr so wie beschrieben, sagt STAN das. Läuft der Dienst bei dir zu Hause, nenn die Adresse dazu, ins Heimnetz geht er sonst nicht.

Nachsehen macht er danach von selbst, vor jeder Änderung bei einem Dienst fragt er. Soll er das nicht mehr, sag es ihm („bei Home Assistant nicht mehr fragen“). Was verbunden ist, zeigt `stan erweiterung`,
gespeichert ist es in `~/.config/stan/erweiterungen.json`, im selben Format wie bei anderen Programmen; eigene Einträge von Hand gehen auch. Abschalten: `extensions: {enabled: false}` in `stan.yaml`.

## Freigaben und Sicherheit

- **Immer eine Freigabe** brauchen Mails und Nachrichten an andere, ausgefüllte Formulare im Netz, neue fremde Programme, **jedes Anlegen und jede Änderung von Abläufen und wiederkehrenden Aufgaben** (Skill, Prüfaufgabe, wiederkehrende Erinnerung, Lernkurs; auch Löschen und Pausieren; du prüfst, bevor es gilt) und alles von ganzen Absendern auf einmal wegräumen (das können hunderte Mails sein). Aus dem Hintergrund verschickt STAN nie etwas von allein.
- **Ohne Freigabe** geht alles andere, was du beauftragst, auch nachdem STAN dafür eine Mail oder Webseite gelesen hat: Termine, Entwürfe (auch löschen), Dokumente, Tabellen,
  Projekte, Kontakte, Mails markieren oder in den Papierkorb legen. Das gilt auch in Aufträgen, Prüfungen und Abläufen. Alles davon lässt sich [zurückdrehen](#zurückdrehen-rueckgaengig).
- **Einmal nachfragen** muss er nach fremdem Text (Mail, Webseite, Dokument von anderen) nur bei dem, was dauerhaft wirkt oder viel darf: sich etwas merken oder
  vergessen, Lernkarten löschen, ändernde Befehle auf dem PC, Websuche mit persönlichen Angaben.
  Nur so kann eine Anweisung, die jemand in eine Mail schreibt, nicht zu deiner werden. Eigene Dokumente zählen nicht als fremd.
  Termine immer bestätigen: `google: {confirm_events: true}`.
- **Ein Auftrag, eine Frage:** Braucht ein Auftrag vollen Zugriff auf den PC, fragt STAN einmal. Dein „ja“ gilt dann für alle weiteren Schritte dieses Auftrags auf dem PC, das steht so in der
  Frage. Der nächste Auftrag fragt wieder, Mails und Nachrichten an andere fragen immer einzeln. Wer jeden Befehl einzeln sehen will: `pc: {ask: true}`.
- Ein „ja“ gilt für alles, was in derselben Nachricht zur Freigabe stand; einzeln geht es mit dem Code. Danach arbeitet STAN von selbst weiter, auch wenn du in
  der Web-Oberfläche freigibst.
- STAN sieht alle offenen Freigaben und kann sie zurückziehen, wenn sie sich erledigt haben. Fragt er zur selben Sache noch einmal (neue Fassung eines Skills, eines Entwurfs, eines
  Projekts), verfällt die ältere Frage von selbst. Erteilen kann er nie eine.
- Eine Freigabe gilt 24 Stunden (aus Hintergrundläufen 48), ist an den genauen Inhalt gebunden (Hash) und nur einmal einlösbar. Erteilen kannst du sie nur selbst: Web-Sitzung, deine WhatsApp-Nummer oder lokale CLI.
- `stop.set` darf auch das Modell, `stop.clear` nur du.
- Audit: `~/stan-data/audit/` (JSONL) + Hash-Kette in der Datenbank. `stan doctor` prüft die Kette.

## Warum nichts mehr einfach schiefgeht

Fast alle früheren Ausfälle hatten fünf Ursachen. Jede ist an einer Stelle behoben, durch die alles muss, nicht Fehler für Fehler:

| Ursache | Was das hieß | Was jetzt gilt | Programm |
|---|---|---|---|
| **Erzeugtes galt sofort** | Kaputte Briefe gingen raus, ein umgebauter Ablauf oder eine Programmänderung legte STAN lahm | Text vom Modell, gespeicherte Dateien, eigene Programme und Anfragen von außen gelten erst nach bestandener Prüfung | `stan/doors.py`, `stan/services/quality.py`, `stan/wache.py`, `stan/web/body.py` |
| **Der Arbeitsstand lag nur im Speicher** | Abbruch hieß von vorn anfangen, manches kam doppelt | Jeder Schritt steht erst auf der Platte, dann passiert er. Nach einem Absturz geht es genau dort weiter | `stan/ops/work.py`, `stan/ops/journal.py` |
| **Dasselbe auf mehreren Wegen** | Was im Chat geprüft wurde, blieb in der Liste ungeprüft | Ein Weg für alle: Prüfung, Verknüpfung und Lehren gelten für Gespräch, Auftrag, Liste, Ablauf, Prüfaufgabe und Mail | `stan/services/quality.py`, `stan/retrieval/apply.py` |
| **Ein kaputtes Stück riss alles mit** | Eine unlesbare Datei, und STAN antwortete nicht mehr | Jeder Teil steht für sich. Fehlt einer, fehlt nur er, und der Vorfall ist festgehalten | `stan/util.py` (`shaped`, `spared`) |
| **Still gekürzt** | Das Modell hielt einen Auszug für das Ganze | Jede Kürzung sagt, dass sie eine ist, und wie es weitergeht | `stan/util.py` (`clip`) |

Dass niemand daran vorbeiprogrammiert, prüfen Tests: `tests/test_doors.py` schlägt an, sobald irgendwo ungeprüfter Modelltext, eine ungesicherte Datei oder eine ungelesene Anfrage auftaucht.

**Darunter liegt ein Netz,** für das, woran niemand gedacht hat:

1. **Erwarten.** STAN misst jede Arbeit und weiß nach drei Malen, wie lange so etwas dauert. Diese Zeit nennt er dir, und wenn etwas deutlich länger braucht, sagt er es von sich aus.
2. **Vergleichen.** Was die Prüfung beanstandet, was geheilt werden musste, was im Programm schiefging, ist ein Vorfall mit Ort und Ursache.
3. **Handeln.** Passiert dasselbe dreimal in sieben Tagen, bekommt das Modell an genau dieser Stelle einen Hinweis. Ist es ein Fehler im eigenen Programm, stellt STAN ihn nach, schreibt eine Korrektur und
   prüft sie in einem abgeschotteten Probelauf: Der Fehler ist weg, normale Ergebnisse sind gleich geblieben, die Tests laufen. Erst dann baut er sie ein, wenn du gerade nichts von ihm willst.
4. **Nachweisen.** Ein Hinweis, der nachweislich nichts bringt, fliegt wieder raus. Eine Korrektur, nach der der Fehler wiederkommt, wird zurückgenommen. Was STAN nicht selbst schafft, sagt er dir einmal, mit Bericht.
5. **Heilen.** Zu jeder eigenen Datei gibt es die letzte gute Fassung (`stan/ops/keep.py`). Ist eine beschädigt, holt er sie zurück und hält fest, dass es nötig war.

Ansehen: „Welche Vorfälle hattest du?“, „Wie lange dauern Bewerbungen bei dir?“ oder `/bericht`. Reparieren abschalten: `agent: {self_repair: false}`. Programm: `stan/services/control.py`, `stan/services/repair.py`,
`stan/services/heal.py`. Wie gut das alles belegt ist, steht in [MESSEN.md](MESSEN.md).

## Dauerbetrieb

- **Nachrichten gehen nicht verloren.** Jede liegt auf der Platte, bis sie beantwortet ist. Startet STAN mittendrin neu, nimmt er sie danach wieder auf und weiß,
  was schon ausgeführt war. Was du schreibst, während der PC aus ist, holt er nach (bis drei Tage).
- **Antworten auch nicht.** Ist WhatsApp getrennt, wartet alles im Ausgang und kommt in der richtigen Reihenfolge nach (bis vier Tage).
  Berichte, Erinnerungen und Hinweise gehen in den Chat, aus dem du zuletzt geschrieben hast. Hängt etwas im Ausgang, sagt es `/status` mit Grund.
- **Dazwischenreden geht.** Eine Nachricht, während er arbeitet, erreicht die laufende Arbeit beim nächsten Schritt. `/stop` und `/status` wirken sofort.
- **Aufträge, Listen, Prüfungen und Abläufe** halten ihren Stand nach jedem Schritt fest und machen nach einem Neustart dort weiter, ohne etwas doppelt anzulegen. Lief gerade
  ein Zugriff auf Gmail oder den Kalender und der Ausgang ist offen, sieht er erst nach. Mehrere wechseln sich ab.
  Dauert ein Auftrag länger, kommt nach 10 Minuten ein Zwischenstand, danach in wachsendem Abstand. `/status` zeigt jederzeit, woran er sitzt und wann zuletzt etwas passiert ist.
- **Er heilt sich selbst.** Reißt die Verbindung zum Modell ab oder kommt Unsinn zurück, fragt er noch einmal, statt aufzugeben. Antwortet das Modell oder WhatsApp vier Minuten lang nicht, startet er den Dienst neu.
  Steckt STAN selbst fest, beendet er sich, und systemd startet ihn neu. Deine Nachricht wartet solange, sie wird nie mit einer Fehlermeldung abgetan.
- **Nichts doppelt.** Ging eine Antwort von Google verloren, sieht er nach, ob der Termin oder der Entwurf schon da ist, bevor er es noch einmal versucht. Eine doppelt zugestellte Nachricht beantwortet er einmal.
- **Ausfälle meldet er einmal:** Modell oder WhatsApp länger als zehn Minuten weg, Google-Anmeldung abgelaufen, ein Auftrag hängt endgültig, eine Datei im
  Eingangsordner ist nicht lesbar. Volle Platte, knapper Speicher und ein altes Backup stehen im Briefing.
- Alle Dienste starten nach einem Absturz von selbst neu.

## Backup

```yaml
backup:
  enabled: true
  mount: /mnt/stan-backup
  repo: /mnt/stan-backup/borg
  device_uuid: "…"          # blkid
```

```bash
borg init --encryption=repokey /mnt/stan-backup/borg
```

Die Passphrase kommt nach `~/.config/stan/borg.pass` (Rechte 0600). Danach:

```bash
stan backup check
```

```bash
stan backup run
```

```bash
stan backup restore-test /tmp/stan-restore
```

Gesichert wird der ganze Datenordner (auch Chatverlauf, Kairos, Lebenspläne) außer Zwischenständen und dem Suchindex, der sich neu aufbauen lässt. Dazu kommt `~/.config/stan` (Einstellungen, Google-Zugang, WhatsApp-Kopplung), aber nicht die
Passphrase `borg.pass`. Bewahre die Passphrase getrennt auf (Passwortmanager, Zettel), ohne sie ist das Backup unlesbar.

Automatik: Ist `backup.enabled` an, läuft täglich ab `backup.schedule_hour` (Standard 3 Uhr) ein Backup, ein
verpasster Lauf (PC aus) wird am selben Tag nachgeholt. Scheitert es, kommt eine WhatsApp-Meldung; ein neuer
Versuch erfolgt erst am nächsten Tag, oder sofort mit `stan backup run`.

Ohne `apt`: Borg als Einzeldatei von GitHub (`borg-linux-glibc228`) nach `~/.local/bin/borg`, `chmod +x`.

STAN bricht ab, wenn das Medium nicht gemountet ist, die UUID nicht passt oder das Ziel auf derselben
Platte wie ROOT liegt. Datenbanken werden über die SQLite-Backup-API konsistent kopiert. Alte Archive
löscht STAN nie selbst (kein `prune`).

## Störungen

| Symptom | Prüfen |
|---|---|
| „Das Sprachmodell antwortet nicht, auch ein Neustart hat nicht geholfen“ | `systemctl --user status stan-llm`, `journalctl --user -u stan-llm -n 30` |
| Eine Erweiterung startet nicht | `stan erweiterung` zeigt, ob ein Zugang fehlt; den genauen Grund nennt STAN im Chat. Viele brauchen Node 20 oder neuer |
| Erste Antwort langsam, danach schnell | normal: Der Slot-Cache wird beim ersten Mal gefüllt |
| Jede Antwort langsam | `stan zeiten` zeigt je Antwort, wofür die Zeit draufging (warten, lesen, schreiben), nur Zahlen, keine Inhalte. `/status` → `cache_n` niedrig? Dann stimmt etwas mit dem Slot nicht, oder der Kontext ist voll. `stan doctor` |
| Self-Chat reagiert nicht | `stan doctor`; im Sidecar-Log nach „WhatsApp verbunden“ suchen; nur der Chat „Nachricht an dich selbst“ zählt |
| WhatsApp antwortet nicht | `journalctl --user -u stan-whatsapp`, Web-UI → WhatsApp-Status, ggf. neu koppeln |
| Suche findet nichts | `stan reindex` |
| STAN kündigt nur an („Ich lege das an …“), es passiert nichts | `deploy/update.sh`, dann `/neu`; siehe „Ausführen statt Ankündigen“ |
| „… hängt“ | nichts nötig: STAN versucht Bestelltes nach einer Stunde von selbst weiter, vier Tage lang, und meldet sich nur einmal. „Mach weiter“ geht sofort |
| Etwas an STAN klemmt | `/bericht`, die Datei weitergeben |
| Falsches Dokument benutzt | `/neu`, dann mit ID fragen, oder `/alias` setzen |

Den Suchindex, die Knowledge-Projektionen und den Status kann STAN jederzeit aus Originalen und Manifesten
neu aufbauen. Die Originale unter `documents/originals/` werden nie verändert.

## Lebensplan (Lebensfinanzplanung)

Rechnet ein Finanzleben Jahr für Jahr bis 100: Einkommen, Ausgaben, Miete, Konto, Depot, Rente und bis zu fünf
Immobilien (Kauf, Kredit, Vermietung, Bestand). Der Rechenkern (`stan/finance/engine.py`) ist 1:1 aus Life
(`finanzencashcrash/lifee`, `src/engine.ts`) bzw. der Excel „Lebenserwartungsbilder“ übernommen und wird gegen
deren Werte geprüft (`tests/test_finance_engine.py`). `tests/test_finance_flow.py` spielt das ganze Gespräch durch (Fragen, Ergebnis, Nachfragen,
PDF, Grafik), `tests/test_finance_logic.py` ändert Werte einzeln und prüft, ob das Ergebnis logisch bleibt. Das Sprachmodell rechnet nie selbst.

Start: „Stan, rechne meinen Lebensplan“, „Wann kann ich in Rente?“, „Kaufen oder mieten?“ oder `/plan`.
STAN fragt dann eine Sache pro Nachricht (etwa 15 Fragen, bei Immobilien mehr): Alter, Beruf (angestellt, verbeamtet,
selbstständig, Studium, Rente), Netto, berufliche Zukunft (Auswahl mit Beispielbeträgen statt Prozent), Ausgaben,
Wohnen (Miete, Eigentum mit Wert/Restschuld/Rate/Zins, mietfrei), Konto, Depot, was mit übrigem Geld passiert
(ETF, gemischt, Konto), Rentenalter, Renteninformation (sonst Schätzung), Arbeitsbeginn, ob das Ersparte im
Ruhestand erhalten oder ausgegeben werden soll, Immobilienkauf (Jahr, Preis, Bundesland, Nutzung, Eigenkapital).

Nicht gefragt, sondern recherchiert und festgeschrieben (`stan/finance/assumptions.py`, Stand Dezember 2026):
Bauzins 10 J. 4,0 % (Anschluss 4,5 %), Tilgung 2 %, Inflation 2,5 %, Tagesgeld 2,25 %, Renditen real nach Steuern
(ETF 3,5 %, gemischt 2 %), Rentenwert 42,52 €, Durchschnittsentgelt, Beitragsbemessungsgrenzen, Rentenniveau
(48 % bis 2031, 46,4 % bis 2040), Abschläge, Beamtenversorgung, Sozialversicherung, Einkommensteuer 2026,
Besteuerungsanteil der Rente, Grunderwerbsteuer je Bundesland, Notar und Makler. **Jährlich aktualisieren**
(Rentenwert im Juli, Steuer- und SV-Werte im Januar, Zinsen bei Bedarf).

Aufhören und Rente sind zweierlei: Aufhören kann man jederzeit, gezahlt wird die gesetzliche Rente frühestens ab 63 und nur mit 35 Versicherungsjahren
(Schule und Studium ab 17 zählen bis zu acht Jahre), sonst ab 67. Bis dahin lebt man im Plan vom Ersparten und zahlt die Krankenversicherung selbst
(mindestens etwa 280 € im Monat). Die Renteninformation rechnet mit Beiträgen bis 67, wer früher aufhört, bekommt entsprechend weniger.
Was als „möglich“ genannt wird (früheres Aufhören, zusätzliche Ausgaben im Ruhestand), muss in 85 von 100 Börsenverläufen gutgehen. Geld auf dem
Konto schwankt nicht mit der Börse. Kaufpreise gelten in heutigem Geld und steigen bis zum Kauf mit 3 % im Jahr. Eine andere Inflation gilt auch für Ausgaben,
Mieten, Renten und Hauspreise. Brutto statt netto rechnet STAN um und fragt nach. Im Studium fragt er, was du danach ausgeben wirst.

Rente ohne Renteninformation: Netto -> Brutto (Steuerklasse I, vereinfacht), Entgeltpunkte aus Gehalt und Arbeitsjahren,
Rentenniveau beim Rentenbeginn, 0,3 % Abschlag je Monat früher, dann Netto nach Kranken-/Pflegeversicherung und Steuer.
Beamte: 1,79375 % je Dienstjahr (max. 71,75 %), 3,6 % Abschlag je Jahr früher, abzüglich Steuer und PKV.
Ruhestand „ausgeben“: STAN sucht die größte zusätzliche Monatsausgabe, bei der das Geld in mindestens 85 % von
120 Börsenverläufen bis zum Ende reicht. „weiß nicht“ nimmt einen vorsichtigen
Richtwert, der im Ergebnis genannt wird. „zurück“, „pause“/„weiter“ und „abbrechen“ gehen jederzeit. Unplausible
Werte (Ausgaben über Netto, Rente über Netto) fragt er nach. Ein anderes Anliegen mitten in den Fragen
(„erinner mich morgen …“) pausiert den Plan.

Ergebnis: Klartext (inkl. was ab Rentenbeginn woher kommt) plus eine Grafik mit zwei Teilen: Vermögen über das
Leben (Konto, Depot, Immobilie, Ereignisse wie Kauf, schuldenfrei, Depot leer) und „Woher kommt dein Geld?“
(Arbeit, Rente, Mieteinnahmen, Entnahme aus Depot/Konto gegen die Ausgabenlinie). Danach frei fragen, zum Beispiel „mit 63 in Rente?“,
„300 € mehr sparen“, „frühester Rentenbeginn“, „bestes Kaufjahr“, „Börse schlecht“, „Kauf oder Miete“,
„wie viel für 500.000 € mit 50?“. Durchgespieltes wird mit „übernehmen“ zum Plan (alter Stand bleibt als
Variante). Dauerhafte Änderungen („mein Netto ist jetzt 3.200“) rechnet er neu, auch mehrere in einer Nachricht. Alles aus dem Fragebogen lässt sich
später ändern (Beruf, Anlage, Erspartes ausgeben oder erhalten), jede Änderung vorher durchspielen und mit „mach das rückgängig“ zurücknehmen. Wer „neu“
abbricht, behält den bisherigen Plan. Ist der Plan aus dem Vorjahr, sagt STAN das und rechnet mit deinen neuen Ständen ab jetzt weiter. „genauer“ fragt
Details ab (Nebeneinkünfte, Notgroschen, einmalige Ausgaben und Einnahmen).

Befehle: `/plan` (Ergebnis, ohne neue Fragen), `/plan pdf` (eine Seite, ohne Einzeljahre), `/plan grafik`,
`/plan genauer`, `/plan neu`, `/plan varianten`, `/plan löschen ja`.

Datenschutz: Pläne liegen nur in `~/stan-data/finance/plans.sqlite` (Rechte 0600), getrennt je Person (Scope).
Sie stehen nicht im Chatverlauf, nicht im Gedächtnis und nicht in der Suche. Kein anderes Gespräch, auch nicht
deins, kann den Plan einer anderen Person lesen. Für Folgefragen sieht das Sprachmodell nur den Plan der fragenden
Person. Gesichert wird die Datei mit dem verschlüsselten Borg-Backup. `/neu` löscht den Plan nicht.
Für andere Personen (siehe „Andere Personen“) läuft alles genauso, jeweils mit eigenem Plan.

Hinweis: Rechenmodell zur Orientierung, keine Anlage- oder Steuerberatung, keine Produktempfehlungen.

## Kairos (Laptop) über Tailscale

Kairos bleibt die Wahrheit für Aufgaben, Projekte und Routinen. STAN ist der Zugang per WhatsApp und Sprache.
Ist Kairos offen, schickt es alle 5 Minuten einen Stand (heute, Tagesplan heute/morgen, Wochenüberblick, offene
Aufgaben, Fristen) an STAN und holt ab, was du STAN gegeben hast. Das landet in Kairos **nur als Vorschlag im
Eingang**. Ist der Laptop aus, arbeitet STAN mit dem letzten Stand und sagt dazu, von wann er ist.

Einrichtung:
1. Tailscale auf PC und Laptop installieren und mit demselben Konto anmelden (`tailscale ip -4` zeigt die 100.x-Adresse).
2. Auf dem PC: `stan kairos token` – erzeugt das Token in `secrets.env` und zeigt die Adresse für Kairos.
3. `stan.yaml`: `kairos: {enabled: true}`, dann `systemctl --user restart stan`.
4. Kairos → Einstellungen → „STAN“: Adresse (`http://<Rechnername>:8771` oder `http://100.x.y.z:8771`) und Token
   eintragen, „Jetzt abgleichen“.
5. Prüfen: `stan kairos status`.

Im Chat: „Wie sieht mein Tagesplan aus?“, „Was ist überfällig?“, „Worauf warte ich?“, „/kairos fristen“,
„/kairos woche“, „Kairos: Rückruf Meier morgen 14 Uhr“ (in den Eingang), „Plan mir den Umzug im März“ (Schritte
als Vorschlag, erst nach „ja“ in die Warteschlange). Morgen-Briefing und Sonntags-Wochenplan enthalten den
Kairos-Teil. Erinnerungen (ab `kairos.remind_hour`, je Eintrag einmal): Nachfassen fällig, Kündigungsfristen
(30/14/7/3/1/0 Tage), Geburtstage heute/morgen.

Schutz: Der Empfang lauscht nur auf der Tailscale-Adresse (nie 0.0.0.0), nimmt nur Absender aus dem Tailnet an und
verlangt das Token. Kairos selbst sendet nur an Adressen im Tailnet oder an sich selbst. Kairos-Daten liegen in
`~/stan-data/kairos/kairos.sqlite` (0600), nicht im Gedächtnis, nicht in der Suche, nicht im Chatverlauf, nur für
dich (nie für freigegebene Kontakte). Termine schreibt nur Kairos als Zeitblöcke; STAN trägt Termine weiterhin
nur auf deinen ausdrücklichen Wunsch ein.

## Prüfaufgaben (STAN arbeitet selbstständig)

**Einmal zu einer festen Zeit:** „Such mir heute um 18 Uhr die Zugpreise heraus“ oder „Fass mir am 3. Januar die Mails der Feiertage zusammen“. Zur Uhrzeit beginnt ein normaler Auftrag, das Ergebnis kommt von selbst.
War der PC da aus, beginnt er beim nächsten Start.

**Immer wieder:** Wiederkehrende Aufträge, die STAN nach Zeitplan selbst ausführt, zum Beispiel „Prüf jeden Freitag um 16 Uhr, ob
Mails unbeantwortet sind, und leg Entwürfe an“ oder „Schau täglich um 8 nach neuen Werkstudentenstellen in Kiel“.
Zeitpläne: täglich, werktags, wöchentlich (auch mehrere Tage), alle zwei Wochen, monatlich, jedes N-te Mal (alle 3 Tage, alle 6 Monate), Intervall (ab 5 Minuten, nachts Pause). Eine Aufgabe kann auch
ein behaltenes Programm starten. Ein Programm läuft ganz ohne Modell, also in Sekunden; gibt es nichts aus, bleibt STAN still. War der PC aus, werden verpasste Läufe zu einem nachgeholt.

- **Mit einem Ablauf dabei** (zum Beispiel „bewerbung“): Der Auftrag führt, der Ablauf ist sein Werkzeug. STAN sucht zuerst und gibt dann das Gefundene gesammelt an den Ablauf.
- **Neu oder schon bekannt** entscheidet das Programm, nicht das Modell (`stan/services/known.py`): Jeder Suchtreffer wird mit den Dokumenten verglichen, die im Auftrag stehen, mit dem laufenden
  Lauf und mit früheren, zu Ende gebrachten Läufen. Bekanntes ist danach eine Zeile. Hat sich ein Treffer geändert oder änderst du den Auftrag, gilt er wieder als neu.
- **Gelesen wird einmal.** Steht ein Text noch da, wird er nicht wieder geholt; ist es inzwischen weggeräumt, noch genau einmal, danach nur gezielt nach Wörtern. Gelesenes legt das Programm im Wortlaut ab.

Chat: `/checks` (Liste), `/checks jetzt 1`, `/checks pause 1`, `/checks weiter 1`, `/checks löschen 1`, oder einfach
in Worten ändern. Gemeldet wird nur, wenn es etwas Neues gibt („melde dich immer“ geht auch). Ein Lauf kann eine
weitere Prüfung vorschlagen; angelegt wird sie erst mit `/checks ja`.

Eine Prüfung arbeitet mit denselben Werkzeugen und derselben Hintergrundmaschine wie ein Auftrag, so viele Runden wie nötig. Was eine Freigabe braucht
(Mail senden, Mails löschen …), hängt sie an ihren Bericht an; nach deinem „ja“ geht es weiter. Selbst verschicken kann sie nichts.
Am Auftrag einer Prüfung lässt sich eine einzelne Stelle ändern („streich in Aufgabe 6 das Wort …“); der Rest bleibt wörtlich stehen. Nach dem Lesen
privater Daten öffnet sie nur noch Seiten aus Suchergebnissen oder solche, die du im Auftrag nennst. `/stop` hält auch die Prüfaufgaben an. Nach drei
Fehlschlägen in Folge kommt eine Meldung. Einstellung: `stan.yaml` → `checks:` (enabled).

## Wer entscheidet

Das Modell. Es sieht bei jeder Nachricht dieselbe Werkzeugliste, dazu Merkliste und offene Punkte, und wählt selbst.
Stichwörter lösen nichts aus. Einen zweiten, festen Weg gibt es nicht mehr (die Einstellung `free_mode` entfällt und
wird ignoriert, falls sie noch in `stan.yaml` steht).

- **Fragebogen (Lebensplan) und Abfrage:** Ist eine Frage offen, beurteilt das Modell, ob deine Nachricht die Antwort
  ist, eine Rückfrage oder etwas anderes. Bei etwas anderem pausiert der Fragebogen und du bekommst direkt deine Antwort.
- **Selbstprüfung:** Zu jeder Antwort gibt das Modell an, wie es steht (erledigt, nicht gefunden, geht nicht, noch
  offen). Passt das nicht zu dem, was wirklich gelaufen ist, muss es einmal nachbessern.
- **Fest im Code bleibt nur die Sicherheit:** Befehle mit `/`, ja/nein bei Freigaben, STOP, Bestätigung vor Senden,
  Löschen und Ändern, Vorsicht nach fremden Inhalten.

## STAN lernt aus euren Gesprächen

Ruht das Gespräch zehn Minuten, liest STAN das Neue noch einmal durch und merkt sich, was dauerhaft gilt: Fakten,
Vorlieben und wie er es künftig besser machen soll, wenn du ihn korrigiert hast. Veraltetes wird ersetzt.

- Das Modell nimmt sich jede deiner Nachrichten einzeln vor und entscheidet, was davon bleibt. So geht in langen Gesprächen nichts unter.
- Gelernt wird nur aus deinen eigenen Nachrichten. Zu jedem Eintrag muss das Modell ein wörtliches Zitat von dir
  liefern, das der Code nachprüft. Mails, Webseiten, Dokumente, lange eingefügte Texte und geteilte Kontakte zählen nicht.
- Unter der nächsten Antwort steht einmal, was neu gemerkt wurde. Alles Gemerkte steht in `/aufgaben`; „vergiss N3“ löscht.
- Das Gemerkte wirkt überall: im Gespräch, in Mailentwürfen, Prüfaufgaben und Skills.
- Abschalten: `agent: {learn: false}` in `stan.yaml`.

## Das verknüpfte Notizbuch (suche)

Alles, was STAN gespeichert hat, liegt wie in Obsidian als verknüpfte Notizen nebeneinander: Dokumente, Wissen, Bewerbungen, Verträge, Kontakte, Projekte, Erinnerungen, Mails und Termine, die er schon
einmal gesehen hat. Kommt der Name eines Eintrags in einem anderen vor, sind beide verbunden, in beide Richtungen. Eine Suche geht diesen Verbindungen nach: „Wann ist das Gespräch bei der Firma, bei der
Frau Kessfeld arbeitet?“ findet ihre Mail, die Firma, die Bewerbung und den Termin auf einmal.

- **Nichts zu pflegen:** Du musst nichts verlinken. Die Verbindungen werden bei jeder Suche aus dem heutigen Stand bestimmt. Ändert sich etwas an der Quelle, ändert es sich im Notizbuch; gelöschte Termine fallen heraus, sobald STAN den Zeitraum wieder ansieht.
- **Newsletter** kommen nicht hinein. Mails werden nie ungefragt in ein Gespräch gelegt, und was andere geschrieben haben, behandelt STAN auch hier als fremden Text.
- **Kommt von selbst:** Bevor STAN einen Brief schreibt, eine Mail beurteilt, einen Listeneintrag oder einen Auftrag anfängt, sieht er nach, was mit den Namen darin zusammenhängt, und hat Ansprechpartner,
  Termin und frühere Bewerbung schon vor sich. Passt nichts, kommt nichts dazu. Auch Lehren aus früheren Aufträgen kommen so an jede Stelle, zu der sie passen.
- **Nur für dich:** Andere Personen sehen davon nichts.
- **Fällt eine Quelle aus,** sucht er in den übrigen weiter. Das Notizbuch ist nur eine Abschrift; `stan reindex` baut es neu auf.
- **Chatverlauf (chat_search):** Seltene Wörter zählen mehr, und die Nachrichten direkt daneben zählen mit, weil eine Antwort oft nicht wiederholt, worum es ging.

Programm: `stan/retrieval/notes.py`, `stan/retrieval/search.py`, `stan/retrieval/apply.py`, Tests `tests/test_notebook.py`, `tests/test_apply.py`, Messungen in [MESSEN.md](MESSEN.md).

## STAN kümmert sich um seine eigenen Aufgaben

Dokumente aufbereiten, Recherchen oder Lernkarten laufen im Hintergrund. Klappt etwas nicht, versucht STAN es vier Tage lang
selbst neu. Erst wenn das nichts hilft, steht es einmal im Briefing, mit Namen und Grund, nicht jeden Morgen wieder. Nach 14 Tagen
verfällt es.
Du kannst jederzeit in eigenen Worten fragen, was läuft oder hängt, und es nachholen oder verwerfen lassen, auch einzeln.

## Zurückdrehen (rueckgaengig)

„Mach das rückgängig“, „hol die gelöschten Mails zurück“, „der Termin soll wieder am Montag sein“: Jede Änderung hat eine Nummer und einen gemerkten Stand von vorher (`stan/ops/undo.py`).

- **Geht für alles, was STAN selbst ändert:** Termine, Mails (Papierkorb, gelesen, Markierung), Entwürfe, Dokumente, Tabellen, Dateien über `pc_write`, Erinnerungen, Merkliste, Aufgaben, Projekte,
  Kontakte, Skills, Prüfaufgaben, Lernkarten und Kurse. Ein Test führt jede dieser Aktionen aus, dreht sie zurück und vergleicht. Kommt eine neue dazu, muss sie zurückdrehbar sein oder begründen, warum nicht.
- **Geht nicht:** was dein Haus verlassen hat (gesendete Mails und Nachrichten, abgeschickte Formulare, Änderungen bei fremden Diensten) und was ein Befehl mit `pc_shell` getan hat. Dagegen hilft das Backup.
- Was danach noch dazukam, bleibt: Zurückgedreht wird nur diese eine Änderung. Hat inzwischen jemand genau dieselbe Stelle geändert, sagt STAN das, statt sie zu überschreiben.
- „Doch nicht“ geht auch: Das Zurückdrehen ist selbst eine Änderung mit Nummer.
- `/zurück` zeigt die letzten Änderungen und geht auch ohne Modell. Aufgehoben werden 60 Tage oder 2000 Änderungen.

## Lange Mails, Dokumente und Seiten

Was nicht auf einmal in den Arbeitsspeicher des Modells passt, teilt STAN in Teile und liest bei Bedarf weiter. Jedes gekürzte
Ergebnis sagt dem Modell, dass sein Werkzeug gekürzt hat und nicht der Absender. Zitierte ältere Mails unter einer Antwort lässt
STAN zuerst weg und kann sie nachladen. In der Freigabefrage steht die Mail, wie sie rausgeht (ab 6000 Zeichen mit Hinweis gekürzt).

## Selbstkontrolle (selbstkontrolle)

**STAN verwaltet sich selbst.** Alles, was du mit Befehlen, Knöpfen oder im Terminal an ihm bedienen kannst, kann er auch, wenn du es in eigenen Worten sagst oder er es für einen Auftrag braucht:

- Briefing, Wochenplan und Monatsrückblick zeigen, den eigenen Zustand nennen (Dienste, Backup, Einrichtung, Antwortzeiten)
- offene Freigaben zeigen und zurückziehen
- sich oder einen seiner Dienste neu starten, Backup machen und zur Probe zurückholen, die Suche neu aufbauen, das Modell schneller einstellen, sich aktualisieren
- seine Einstellungen ändern (`~/.config/stan/stan.yaml`; eine Fassung, mit der er nicht mehr startet, wird nicht geschrieben)
- entfernte Dokumente, Projekte und Skills zurückholen, Ereignisse und Entscheidungen streichen, dein Profil berichtigen
- STOP setzen, ein neues Gespräch beginnen

Bei dir bleibt nur, was seinen Sinn verlöre, wenn er es selbst täte: Freigaben erteilen, STOP aufheben (solange läuft das Modell gar nicht), Passwörter, Schlüssel und Anmeldungen (Web-Passwort, Google,
Kairos, Handy-Push, WhatsApp koppeln) und Befehle mit `sudo`. Ein Test (`tests/test_own.py`) vergleicht jeden Befehl, jeden Knopf und jeden Terminal-Aufruf mit seinen Werkzeugen. Kommt etwas Neues dazu,
das nur du bedienen kannst, schlägt er an.

**Und passt auf sich auf:**

- **Im Auftrag:** Alle vier Runden prüft ein eigener Blick, ob es vorangeht. Wenn nicht, geht STAN anders vor. Abgebrochen wird er nicht: keine Grenze für Zeit, Runden, Schritte oder Stückzahlen. Er endet, wenn das Modell fertig ist oder du sagst, dass er anhalten soll.
  Einzige Ausnahme: Drei Runden lang ließ sich gar kein Schritt ausführen. Dann hält er an, meldet sich, und „mach weiter“ setzt dort fort.
  Vor dem Bericht vergleicht er das Ergebnis einmal mit dem Auftrag und holt Fehlendes nach.
- **Bricht ein Auftrag ab:** erst ein anderer Weg, dann ein Neuanfang mit schlankem Stand, erst danach eine Meldung an dich.
- **Rundherum:** Steht die Arbeit seit zweieinhalb Stunden, startet er sich einmal selbst neu. Klappt ein Abruf seit drei Stunden nicht, wiederholt sich ein Programmfehler oder wird die
  Platte voll, sagt er es einmal.
- **Fehlerbericht:** hängt an solchen Meldungen, sonst `/bericht` (geht auch ohne Modell). Darin stehen Fassung, Fehlerstellen und Werkzeugnamen. Jedes Wort, das nicht im Programm selbst
  vorkommt, ist durch ▒ ersetzt.
- **Lehren:** Ging in einem Auftrag oder einer Liste etwas erst im zweiten Anlauf, merkt er sich das für die nächsten. „Was hast du aus deinen Aufträgen gelernt?“ zeigt es, einzelne lassen sich löschen.

Programm: `stan/services/own.py`, `stan/services/selfcheck.py`, `stan/services/update.py`, Tests `tests/test_own.py`, `tests/test_selfcheck.py`.

## STAN denkt von sich aus mit

Einmal am Tag (ab 16 Uhr) sieht STAN ungefragt in Kalender, Mails, Aufgaben und Dokumenten nach, verbindet das mit eurem
letzten Gespräch und sucht nach etwas, das dir sonst entgeht: ein Konflikt, eine Zusage, die liegen blieb, etwas, das vor
einem Termin noch fehlt. Ein zweiter, strenger Blick entscheidet, ob es eine Nachricht wert ist. Meist kommt keine.

- Er sieht auch Mails von dir, auf die niemand geantwortet hat.
- Der Lauf liest nur. Er sendet, löscht und ändert nichts, nutzt kein Web und bietet höchstens etwas an („ja“ genügt dann).
- Jeder Hinweis braucht mindestens zwei Zitate aus Kalender, Mails oder Gespräch. Der Code prüft, dass es sie wirklich gibt.
  Was STAN selbst einmal gesagt hat, zählt nicht als Beleg. Kairos-Daten bleiben außen vor.
- Stört dich eine Art Hinweis, sag es ihm. Er merkt sich das. Zeit ändern oder abschalten:
  `agent: {think_ahead_hour: 18}` bzw. `agent: {think_ahead: false}`.

**Prüfen, ob alles wirklich funktioniert:** `stan eval` spielt 18 echte Aufträge mit deinem Modell durch (Mail mit
Anhang verstehen und beantworten, Termin verschieben, PDF erstellen, Skill von GitHub lernen, Bewerbung bis zum
Entwurf …). Postfach, Kalender, Web und GitHub sind dabei simuliert, deine Daten bleiben unberührt. Bewertet wird das
Ergebnis. Einzelne Fälle: `stan eval 8 9`, Verlauf ansehen: `-v`.

**Wie gut denkt er?** `stan eval --denken` stellt deinem Modell 20 Aufgaben mit fester Lösung (Ausgaben zusammenrechnen, freie Zeit für vier Leute finden, kürzeste Runde durch die Stadt, billigster Tarif,
Sitzordnung …), jede zweimal: einmal nur mit den Werkzeugen von früher, einmal mit Programmen und Bedenkzeit. Am Ende steht, wie viele jeweils richtig waren. `--denken 1` nimmt nur zehn.
