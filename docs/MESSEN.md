# Messen: neun Ziele, je eine Messung

Ziel war: in jedem Punkt 1000-mal besser. Hier steht für jeden Punkt, womit gemessen wurde, was vorher und nachher herauskam und wie weit das vom Ziel weg ist.
„Vorher“ ist die Fassung `e5486b335`. Kein Test braucht das Sprachmodell. Wo die Antwortzeit vorkommt, ist sie mit den gemessenen Geschwindigkeiten des PCs
gerechnet (Qwen4 35B-A3B Q4: 128 Token/s lesen, 14,2 schreiben, `bench/sim.py`).

| Ziel | gemessen | vorher | nachher | Faktor |
|---|---|---|---|---|
| **schneller** | tägliche Auswertung von 300 Mails | 1.521 s | 1,2 s | **1.270** |
| | einmal 300 Mails zusammenrechnen | 2.708 s | 18,2 s | 149 |
| | PDF mit Text lesen (24 Seiten) | 3,6 s | 0,06 s | 59 |
| | 300 Mails einzeln beurteilen | 2.707 s | 562 s | 4,8 |
| | eine Bewerbung (die erste / jede weitere hintereinander) | 167 s / 166 s | 104 s / 84 s | 1,6 / 2,0 |
| | Mail einordnen, beantworten, Bewerbungsliste nachtragen | 37 s | 26 s | 1,5 |
| | Suche in 10.000 Textstellen | 43,8 ms | 24,7 ms | 1,8 |
| | ein Tag mit 28 normalen Nachrichten | 274 s | 257 s | 1,07 |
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
| **eleganter** | Maß der Verwicklung über der Grenze | 1.554 | 758 | 2,1 |
| | verwickeltste Funktion | 115 | 33 | 3,5 |
| | Funktionen über der Verwicklungsgrenze | 121 von 1.845 | 133 von 2.431 | 1,2 (Anteil) |
| **intelligenter** | 20 Knobelaufgaben mit dem eigenen Modell | offen | offen | `stan eval --denken` |

## Was die Zahlen nicht sagen

- **Normale Nachrichten** sind kaum schneller. Fast die ganze Zeit schreibt das Modell, und das kann der Prozessor nicht schneller. Der große Sprung kommt nur dort, wo ein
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

## Selbst messen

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
