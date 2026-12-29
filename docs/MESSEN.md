# Messen

Zwei Teile: zuerst, wie zuverlässig STAN arbeitet und was bei dir ankommt (Umbau im Dezember 2026), danach die neun älteren Ziele.
Kein Test braucht das Sprachmodell. Es ist gespielt und macht absichtlich Fehler, damit sich vorher und nachher vergleichen lassen.

## Zuverlässigkeit, Qualität, Abläufe

| Was | vorher | nachher |
|---|---|---|
| **Strom weg an jeder Stelle jeder Aktion** (85 Aktionen): danach fehlte etwas, war doppelt oder kaputt | 1.095 von 1.344 (81 %) | 2 von 1.474 (0,14 %; höchstens 0,43 %) |
| **Hintergrundarbeit** (19 Arten) unter Absturz, Ausfall und Unsinn vom Modell | 115 von 512 (22 %) | 0 von 707 (höchstens 0,42 %) |
| **Pflichten nach der Uhr** (18, etwa Erinnerung, Termin, Update), Absturz an jeder Stelle | 226 von 849 (27 %) | 0 von 1.267 (höchstens 0,24 %) |
| **Störung mitten im Gespräch** (16 Arten): Antwort fehlt, doppelt oder falsch | 10 von 2.472 (0,40 %) | 0 von 1.684 (höchstens 0,18 %) |
| **60 Tage Alltag** mit rund 50 Neustarts und Abstürzen | 23 von 3.776 (0,61 %) | 0 von 7.430 in 480 Tagen (höchstens 0,04 %) |
| **Beschädigte eigene Dateien**, STAN startet und arbeitet damit | 37 von 236 falsch (16 %) | 0 von 342 (höchstens 0,87 %) |
| **Unsinn an den Eingängen** (Handy-App, Kairos, WhatsApp, Befehle): Absturz statt Absage | 1.164 von 6.741 (17 %) | 0 von 22.058 (höchstens 0,014 %) |
| **Fehlerhafte Ergebnisse des Modells** auf allen 25 Wegen, auf denen etwas bei dir ankommt | 203 von 264 kamen an (77 %) | 1 von 264, 262 berichtigt, 1 zurückgehalten |
| **Fehlerfreie Ergebnisse** bleiben unangetastet | 24 von 25 | 25 von 25 |
| **Derselbe Fehler noch einmal,** wenn das Modell auf Hinweise hört | 20 % | 2,4 % |
| **Eigenes Programm repariert:** falsche Vorschläge, die durchkamen | nicht vorhanden | 0 von 48, alle 12 lösbaren Fehler behoben |
| **Verknüpftes Wissen angewandt:** Arbeiten, bei denen alles Nötige aus dem Notizbuch vorlag | 0 von 252 | 252 von 252 |
| **Verknüpftes Wissen gefunden:** Fragen über mehrere Einträge, alles Nötige unter den ersten fünf (1.500 öffentliche Fragen) | 32,9 % | 60,6 % |
| **Früheres Gespräch wiedergefunden** | 38,8 % | 61,7 % |

Bewerbungen in Aufträgen zu 5, 10, 15 und 20 Stück, je 300 neu geschrieben und 300 kaputte repariert, mit und ohne Störungen, beide Fassungen mit denselben Aufträgen:

| | vorher | nachher |
|---|---|---|
| neue Briefe, die du so abschicken kannst | 253 von 300 | 300 von 300 |
| kaputte Briefe (falsche Schrift, Platzhalter, Vermerke), die danach heil waren | 0 von 300, gemeldet als erledigt | 300 von 300 |
| Entwürfe mit richtigem Empfänger, heilem Brief und Lebenslauf | 239 von 600 | 600 von 600 |
| Aufträge ganz fertig geworden | 45 von 48 | 48 von 48, jeder in einem Zug |
| Nachrichten an dich je Auftrag | 13 | 1 |
| gerechnete Zeit für 5 / 10 / 15 / 20 neue Briefe in echter Länge | | 6 / 13 / 21 / 26 Minuten |
| gerechnete Zeit für 5 / 10 / 15 / 20 Reparaturen | | 2 / 4 / 5 / 7 Minuten |

**Die Nacht vom 28. auf den 29. Dezember 2026.** Bei dir hat STAN 21 Bewerbungen richtig erstellt, aber 5,5 Stunden gebraucht. Die Zeiten oben galten für die Liste. Gelaufen ist ein Auftrag, der denselben Ablauf
Stelle für Stelle startete, und den hatte ich nicht gemessen. Das Protokoll der Nacht nennt die Ursachen, `bench/nacht.py` stellt sie nach, je vier Durchläufe mit 21 Stellen:

| | vorher | nachher |
|---|---|---|
| gerechnete Zeit, alle zusammen als Liste (so arbeitet STAN jetzt) | | 34 bis 36 Minuten |
| gerechnete Zeit, wenn das Modell trotzdem jede einzeln startet | 277 bis 290 Minuten (echt waren es 322) | 72 Minuten |
| Anfragen an das Modell | 377 bis 388 | 90 bis 95, einzeln 113 bis 117 |
| Brieftexte, die es dafür schreibt | 165 bis 170 | 21, je Stelle einer |
| richtige Entwürfe mit Brief und Lebenslauf | 17 bis 18 von 21 (tote Links) | 21 von 21 |

| Ursache | in jener Nacht (überschneidet sich zum Teil) | jetzt |
|---|---|---|
| STAN hatte Schritt 1 des Ablaufs umgebaut: Er schrieb schon den ganzen Brief, je Bewerbung etwa sechs statt einem | 147 lange Texte statt 21, zusammen 207 von 322 Minuten | erprobte Abläufe sind fest, der beschädigte wird beim Update gerichtet |
| Bemerkungen in voller Länge neben jedem Zwischenschritt | darin enthalten, fast die Hälfte jedes Textes | nur noch dort, wo der Text hinausgeht, höchstens 200 Zeichen |
| ein einzelnes falsches Schriftzeichen, und der ganze Brief wurde neu geschrieben | 24 Minuten | nur der eine Satz kommt neu |
| Ergebnis im falschen Feld, der Lauf brach ab und begann neu | 50 Minuten | „geht nicht“ hat ein eigenes Feld, bei leerer Antwort wird einmal nachgefragt |

„Vorher“ ist jeweils die Fassung vor dem Umbau des Teils (`c7e9b8ce5`, bei Wissen `4ee715d59` und `334cca114`). „0“ heißt: in so vielen Versuchen keiner, nicht „unmöglich“. Die Klammer nennt, wie hoch die Rate
nach diesen Versuchen mit 95 % Sicherheit höchstens noch ist.

**Was das nicht sagt:**

- **Wie gut dein Qwen schreibt.** Gemessen ist, was STAN aus einem Fehler des Modells macht: erkennen, berichtigen lassen, zurückhalten. Nachweisen lassen sich Rechenfehler, falsche Firmen und Namen, erfundene
  Adressen und Zahlen, Reste von Vorlagen, Abgebrochenes, Doppeltes, kaputte Formatierung. Ein schwacher, aber fehlerfreier Satz fällt nicht auf.
- **Die Zeiten** sind gerechnet, mit den Geschwindigkeiten deines PCs (`bench/sim.py`), nicht dort gestoppt. In jener Nacht lag die echte Zeit rund ein Zehntel über der nachgestellten.
- **Strom weg mitten in einem PC-Befehl** bleibt offen: Ob ein fremdes Programm schon fertig war, kann STAN nicht wissen. Er sieht nach und fragt, statt es doppelt zu tun.
- **Reparatur am eigenen Programm:** Belegt ist, dass kein falscher Vorschlag durchkommt und der Fehler sonst bleibt, wo er ist. Wie oft Qwen den richtigen findet, zeigt sich erst bei dir.

| Was | Befehl |
|---|---|
| Strom weg an jeder Stelle jeder Aktion | `python bench/absturz.py --teil 0/4` |
| Hintergrundarbeit unter jeder Störung | `python bench/hintergrund.py --teil 0/4` |
| Pflichten nach der Uhr | `python bench/uhrwerk.py` |
| Störungen mitten im Gespräch | `python bench/stoerung.py` |
| 60 Tage Alltag | `python bench/dauer.py --tage 60` |
| Beschädigte Dateien | `python bench/schaden.py --teil 0/4` |
| Fehlerhafte Ergebnisse auf jedem Weg | `python bench/qualitaet.py --teil 0/4` |
| Unsinn an Werkzeugen, Dateien und Eingängen | `python bench/beschuss.py` |
| Wissen finden, Wissen anwenden | `python bench/verknuepft.py`, `python bench/anwenden.py` |
| 21 Bewerbungen als Auftrag, wie in der Nacht zum 29.12. | `python bench/nacht.py --modell liste`, `--modell einzeln` |
| Erwarten, erkennen, abstellen | `python bench/kreislauf.py --teil 0/4` |

## Neun Ziele, je eine Messung

Ziel war: in jedem Punkt 1000-mal besser. Hier steht für jeden Punkt, womit gemessen wurde, was vorher und nachher herauskam und wie weit das vom Ziel weg ist.
„Vorher“ ist die Fassung `e5486b335`. Kein Test braucht das Sprachmodell. Wo die Antwortzeit vorkommt, ist sie mit den gemessenen Geschwindigkeiten des PCs
gerechnet (Qwen4 35B-A3B Q4: 128 Token/s lesen, 14,2 schreiben, `bench/sim.py`).

| Ziel | gemessen | vorher | nachher | Faktor |
|---|---|---|---|---|
| **schneller** | tägliche Auswertung von 300 Mails | 1.521 s | 1,2 s | **1.270** |
| | einmal 300 Mails zusammenrechnen | 2.708 s | 18,2 s | 149 |
| | PDF mit Text lesen (24 Seiten) | 3,6 s | 0,06 s | 59 |
| | 300 Mails einzeln beurteilen | 2.707 s | 562 s | 4,8 |
| | eine Bewerbung (die erste / jede weitere hintereinander) | 167 s / 166 s | 107 s / 88 s | 1,6 / 1,9 |
| | Mail einordnen, beantworten, Bewerbungsliste nachtragen | 37 s | 29 s | 1,3 |
| | Suche in 10.000 Textstellen | 43,8 ms | 24,7 ms | 1,8 |
| | ein Tag mit 28 normalen Nachrichten | 274 s | 275 s | 1,0 |
| **effizienter** | Token für die tägliche Auswertung | 142.075 | 0 | entfällt ganz |
| | Token für einmal 300 Mails zusammenrechnen | 254.120 | 521 | 488 |
| | Zeichen, die das Modell für 690 Büroaufgaben schreibt | 220.180 | 138.533 | 1,6 |
| **umfangreicher** | Funktionen, die STAN aufrufen kann | 88 | 93 eigene + 111.461 in 2.285 Diensten | **1.268** |
| | lesbare Dateien von 758 (98 Formate) | 452 (56 Formate) | 617 (86 Formate) | 1,4 |
| **fehlerfreier** | Ausfälle bei Unsinn an den Werkzeugen | 370 von 22.323 | 0 von 429.889 | mindestens **2.370** |
| | Ausfälle bei kaputten Dateien | 253 von 3.798 | 0 von 393.817 | mindestens **8.700** |
| **funktionaler** | lösbare von 568 fremden Büroaufgaben | 378 | 568 | keine offen |
| | Handlungen, die sich mit „mach das rückgängig“ zurücknehmen lassen | 0 | 53 | neu |
| **hilfreicher** | Handgriffe, die dabei am Owner hängen bleiben | 354 | 0 | keiner übrig |
| **besser** | Fragen, bei denen die falsche Textstelle oben steht | 19,1 % | 11,1 % | 1,7 |
| | Fragen, bei denen die richtige nicht unter den ersten 6 ist | 6,7 % | 2,5 % | 2,7 |
| **eleganter** | Maß der Verwicklung über der Grenze | 1.554 | 783 | 2,0 |
| | verwickeltste Funktion | 115 | 37 | 3,1 |
| | Funktionen über der Verwicklungsgrenze | 121 von 1.845 | 135 von 2.447 | 1,2 (Anteil) |
| **intelligenter** | 20 Knobelaufgaben mit dem eigenen Modell | offen | offen | `stan eval --denken` |

### Was die Zahlen nicht sagen

- **Normale Nachrichten** sind nicht schneller, die typische dauert rund 6 Sekunden. Fast die ganze Zeit schreibt das Modell, und das kann der Prozessor nicht schneller. Der große Sprung kommt nur dort, wo ein
  kleines Programm die Arbeit macht, die sonst das Modell Mail für Mail erledigt.
- **Bewerbungen** schreibt das Modell selbst, deshalb ist dort kein großer Sprung möglich: Allein der Brieftext dauert gut 35 Sekunden. Weggefallen ist, was doppelt war: Lebenslauf und
  Anzeige mehrfach lesen, den Brief zweimal schreiben, Briefkopf und Begleitmail schreiben. Gerechnet ist mit vier Änderungen beim Prüfen und einem kurzen Lebenslauf.
  Ob die Briefe so gut sind wie vorher, ist nicht gemessen, das zeigt nur das Modell selbst.
- **Die 111.461 Funktionen** stehen in öffentlichen Beschreibungen, zum Teil von 2023. Geprüft ist, dass STAN sie versteht und die Anfrage richtig aufbaut, nicht dass jeder Dienst
  heute noch antwortet. Ohne Anmeldung nutzbar sind 523 Dienste, für die übrigen braucht es einen Schlüssel.
- **Büroaufgaben:** Geprüft wird, ob STAN die Handlungen ausführen kann und danach alles richtig dasteht. Ob das Modell den richtigen Weg wählt, misst das nicht. Die Lücken wurden mit
  derselben Sammlung gefunden, die sie jetzt misst.
- **Null Ausfälle** heißt: in so vielen Versuchen keiner. Der Faktor ist deshalb die Untergrenze, die sich mit 95 % Sicherheit daraus ergibt. Es heißt nicht, dass kein Fehler
  mehr da ist: Der vorletzte Lauf hatte noch drei gefunden, darunter eine Art kaputter PDF, die ganz STAN angehalten hätte.
- **Suche:** Gezählt ist nur die Hälfte der Fragen, die beim Bauen nicht angesehen wurde.

### Selbst messen

| Ziel | Befehl |
|---|---|
| schneller, effizienter | `python bench/tempo.py`, `python bench/menge.py --mails 300`, `python bench/programm.py`, `python bench/bewerbung.py` |
| umfangreicher | `python bench/umfang.py --apis ORDNER`, `python bench/formate.py --dateien ORDNER` |
| fehlerfreier | `python bench/beschuss.py --sekunden 600` |
| funktionaler, hilfreicher | `python bench/buero.py --daten ORDNER` |
| besser | `python bench/finden.py --haelfte pruefung` |
| eleganter | `python bench/eleganz.py` |
| intelligenter | `stan eval --denken` (braucht das Modell, etwa so lange wie 40 ausführliche Antworten) |

Woher die Ordner mit fremden Daten kommen, steht oben in der jeweiligen Datei. Mit `--tree ORDNER` läuft dieselbe Messung mit einer anderen Fassung (außer bei `umfang.py`: Dienste gab es vorher nicht).
