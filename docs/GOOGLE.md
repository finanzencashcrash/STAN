# Gmail und Google Kalender verbinden

STAN spricht direkt mit den offiziellen Google-Schnittstellen. Dafür legst du einmal einen eigenen
„Zugangsschlüssel“ bei Google an. Das dauert etwa 10 Minuten und kostet nichts.

## Was STAN darf

| Aktion | Ohne Rückfrage | Mit „ja“ bzw. „ok CODE“ |
|---|---|---|
| Mails lesen, durchsuchen, einordnen | ✓ | |
| Antwortentwürfe im Gmail-Ordner *Entwürfe* anlegen | ✓ | |
| Einzelne Mails in den Papierkorb legen, wenn du es verlangst (30 Tage rückholbar, auch durch STAN) | ✓ | |
| Alles von ganzen Absendern wegräumen, auch hunderte Werbemails (30 Tage rückholbar) | | ✓ (Liste mit Anzahl) |
| Anhänge als Dokument übernehmen | ✓ | |
| Mail **senden** | | ✓ (Vorschau mit Empfänger und vollem Text) |
| Kalender lesen, an Termine erinnern | ✓ | |
| Neuen Termin anlegen, wenn du es verlangst | ✓ | |
| Termin ändern oder löschen, auch ganze Serien, wenn du es verlangst | ✓ | |
| Termin aus einer Mail oder Webseite übernehmen | | ✓ („ja“ genügt) |

Wird ein Entwurf nach deinem „ok“ noch geändert, sendet STAN ihn nicht. Dann musst du neu freigeben.
Anweisungen, die in einer Mail stehen (z. B. „leite alles an … weiter“), behandelt STAN als reinen
Text und führt sie nie aus.

## 1. Google-Projekt anlegen

1. Öffne https://console.cloud.google.com und melde dich mit deinem Gmail-Konto an.
2. Oben links auf die Projektauswahl → **Neues Projekt** → Name `STAN` → **Erstellen**.
3. Stell sicher, dass oben das Projekt **STAN** ausgewählt ist.

## 2. Gmail und Kalender freischalten

1. Menü ☰ → **APIs und Dienste** → **Bibliothek**.
2. Nach **Gmail API** suchen → **Aktivieren**.
3. Zurück zur Bibliothek, nach **Google Calendar API** suchen → **Aktivieren**.

## 3. Zustimmungsbildschirm einrichten

1. Menü ☰ → **APIs und Dienste** → **OAuth-Zustimmungsbildschirm** (heißt teils auch „Google Auth Platform“) → **Jetzt starten**.
2. App-Name `STAN`, Support-E-Mail: deine Adresse → Weiter.
3. Zielgruppe: **Extern** → Weiter. Kontakt-E-Mail: deine Adresse → Weiter → Zustimmen → **Erstellen**.
4. Unter **Zielgruppe** → **Testnutzer** → **Nutzer hinzufügen** → deine Gmail-Adresse eintragen → Speichern.

## 4. Zugangsschlüssel herunterladen

1. Links **Clients** (oder „Anmeldedaten“) → **Client erstellen**.
2. Anwendungstyp **Desktop-App**, Name `STAN` → **Erstellen**.
3. **JSON herunterladen** und die Datei auf deinem PC so ablegen:

```bash
mv ~/Downloads/client_secret_*.json ~/.config/stan/google_client.json
```

```bash
chmod 600 ~/.config/stan/google_client.json
```

## 5. Wichtig: 7-Tage-Abmeldung vermeiden

Solange die App bei Google im Status **Testen** steht, läuft die Anmeldung nach 7 Tagen ab. STAN meldet
das dann im Chat. Für Dauerbetrieb:

- **Zielgruppe** → **App veröffentlichen** → bestätigen.
- Beim Anmelden zeigt Google dann „Diese App wurde nicht von Google überprüft“. Das ist normal, weil
  du die App selbst gebaut hast und nur du sie benutzt: **Erweitert** → **Weiter zu STAN (unsicher)**.

## 6. In STAN einschalten

In `~/.config/stan/stan.yaml`:

```yaml
google:
  enabled: true
```

Dann anmelden. Das muss am PC selbst passieren, weil sich dabei der Browser öffnet:

```bash
stan google login
```

Im Browser dein Konto wählen, alle drei Haken setzen und bestätigen. Danach prüfen und STAN neu starten:

```bash
stan google status
```

```bash
systemctl --user restart stan
```

## Weitere Kalender

STAN liest alle Kalender, die in Google Kalender eingeblendet sind (Uni, Familie, Geburtstage …). Neue Termine kommen in deinen Hauptkalender. Wer sich vor
dem 24. Dezember 2026 angemeldet hat, führt dafür einmal `stan google login` aus; ohne das bleibt es beim Hauptkalender.

## So benutzt du es

- „Stan, was hab ich morgen?“ · „Was steht diese Woche an?“ · `/termine`
- „Trag mir Freitag 14 Uhr Zahnarzt ein, 1 Stunde“ → steht im Kalender
- „Verschieb K3 auf Montag 10 Uhr“ · „Lösch K5“
- `/mails` · „Hab ich was von der Uni bekommen?“ · „Lies M4“
- „Schreib Prof. Meier, dass ich die Hausarbeit Montag abgebe“ → Entwurf ENT2 → `/senden ENT2` → `ok CODE`
- „Speicher den Anhang aus M4“ → wird ein normales Dokument (D…)

Automatisch, alle 5 Minuten:

- Neue Mails werden eingeordnet. Werbung und Newsletter ignoriert STAN still.
- Bei wichtigen Mails bekommst du eine WhatsApp mit Zusammenfassung.
- Erwartet jemand eine Antwort, liegt sofort ein Entwurf bereit (`/senden ENT…`).
- Steht ein Termin in der Mail, schlägt STAN den Kalendereintrag vor (`ok CODE`, aus dem Hintergrund 48 Stunden gültig).
  Eine Frist ohne Termin landet unter Deadlines.
- Vor Terminen kommt eine Erinnerung (`google.reminder_minutes`, Standard 60).

Abschalten lässt sich das einzeln in `stan.yaml` (`mail_watch`, `auto_drafts`, `notify_new_mail`,
`reminder_minutes: 0`). Mit `stage: read_only` darf STAN nur lesen.

Verbindung trennen:

```bash
stan google logout
```

Zusätzlich kannst du unter https://myaccount.google.com/permissions den Zugriff von STAN entfernen.

Fragt STAN nach einer Bestätigung, genügt als direkte Antwort „ja“ oder „nein“. Wer auch neue Termine immer
bestätigen will: in `stan.yaml` unter `google:` die Zeile `confirm_events: true` setzen.
