"""`stan eval --denken`: Wie gut löst dein Modell Aufgaben, bei denen man wirklich rechnen, zählen und kombinieren muss?

Jede Aufgabe entsteht aus einer Zufallszahl und hat genau eine richtige Antwort, die hier durch Ausprobieren oder Rechnen feststeht. Das Modell bekommt sie zweimal:
einmal nur mit den Werkzeugen von früher, einmal so, wie STAN heute arbeitet (Programme schreiben und ausführen, gründlich überlegen).
"""

from __future__ import annotations

import itertools
import random
import re
import tempfile
import time
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

NEW = ("programm", "nachdenken")


def _euro(cents: int) -> str:
    return f"{cents // 100},{cents % 100:02d}"


def _one(x: float) -> str:
    return f"{x:.1f}".replace(".", ",")


def spending(r) -> tuple[str, str]:
    shops, lines = ["Rewe", "Edeka", "Aldi", "Tankstelle", "Apotheke"], []
    for _ in range(38):
        lines.append((r.randint(1, 28), r.choice(shops), r.randint(150, 9900)))
    who, day = r.choice(shops[:3]), r.randint(8, 14)
    total = sum(c for d, s, c in lines if s == who and d >= day)
    text = "\n".join(f"{d}.11. {s} {_euro(c)} €" for d, s, c in lines)
    return f"Wie viel habe ich ab dem {day}.11. insgesamt bei {who} ausgegeben?\n{text}", _euro(total)


def courses(r) -> tuple[str, str]:
    names = ["Statistik", "Recht", "Marketing", "Logistik", "Ethik", "Python", "Steuern", "Personal", "Spanisch"]
    all_ = [(n, r.randint(18, 95), r.randint(2, 9)) for n in names]
    hours = r.randint(180, 260)
    best = max(sum(e for _, _, e in c) for k in range(10) for c in itertools.combinations(all_, k) if sum(h for _, h, _ in c) <= hours)
    text = "\n".join(f"{n}: {h} Stunden, {e} ECTS" for n, h, e in all_)
    return f"Ich habe bis zur Prüfungszeit noch {hours} Stunden. Wie viele ECTS kann ich höchstens schaffen, wenn ich nur ganze Module nehme?\n{text}", str(best)


def workdays(r) -> tuple[str, str]:
    a = date(2027, r.randint(1, 5), r.randint(1, 28))
    b, off = a + timedelta(days=r.randint(70, 160)), sorted(r.sample(range(5, 65), 3))
    free = [a + timedelta(days=x) for x in off]
    n = sum((a + timedelta(days=i)).weekday() < 5 and a + timedelta(days=i) not in free for i in range((b - a).days + 1))
    return (f"Wie viele Arbeitstage (Montag bis Freitag) sind es vom {a:%d.%m.%Y} bis zum {b:%d.%m.%Y}, beide Tage mitgezählt? "
            f"Frei habe ich zusätzlich am {', '.join(f'{x:%d.%m.}' for x in free)}. Feiertage lass weg."), str(n)


def seats(r) -> tuple[str, str]:
    names = r.sample(["Anna", "Ben", "Carla", "David", "Emma", "Felix", "Greta"], 5)
    true, rules = r.sample(names, 5), []
    at = {n: i for i, n in enumerate(true)}
    for a, b in r.sample(list(itertools.permutations(names, 2)), 20):
        d = at[b] - at[a]
        rules.append((f"{a} sitzt irgendwo links von {b}", lambda p, a=a, b=b: p[a] < p[b]) if d > 0 else
                     (f"{a} und {b} sitzen nicht nebeneinander", lambda p, a=a, b=b: abs(p[a] - p[b]) != 1) if d < -1 else
                     (f"{a} sitzt direkt rechts neben {b}", lambda p, a=a, b=b: p[a] == p[b] + 1))
    left, used = [{n: i for i, n in enumerate(p)} for p in itertools.permutations(names)], []
    for text, fits in rules:  # nur Hinweise, die etwas ausschließen, bis eine Lösung übrig ist
        rest = [p for p in left if fits(p)]
        if len(rest) < len(left):
            left, used = rest, [*used, text]
        if len(left) == 1:
            break
    else:
        return seats(r)
    return f"Fünf Leute sitzen in einer Reihe: {', '.join(names)}. {'. '.join(used)}. Wer sitzt in der Mitte?", true[2]


def tariffs(r) -> tuple[str, str]:
    while True:
        firms = [(n, r.randint(70, 260), r.randint(240, 390), r.choice([0, 0, r.randint(40, 200)])) for n in ("Nordstrom", "Hafenenergie", "Kielwatt", "Fördepower", "Ostseestrom", "Deichstrom")]
        use = r.randint(1300, 4200)
        cost = sorted(((g * 1000 + use * p - b * 1000, n) for n, g, p, b in firms))
        if cost[1][0] - cost[0][0] > 3000:
            break
    text = "\n".join(f"{n}: Grundpreis {g} € im Jahr, {_one(p / 10)} Cent je kWh" + (f", {b} € Bonus im ersten Jahr" if b else "") for n, g, p, b in firms)
    return f"Ich verbrauche {use} kWh Strom im Jahr. Welcher Anbieter ist im ersten Jahr am billigsten?\n{text}", cost[0][1]


def slots(r) -> tuple[str, str]:
    while True:
        busy = {n: [(a, min(b, a + r.choice([30, 45, 60, 90]))) for a, b in itertools.pairwise(sorted(r.sample(range(540, 1081, 15), 6)))] for n in ("Ich", "Lena", "Jonas", "Mia")}
        need = r.choice([45, 60])
        free = [s for s in range(540, 1080 - need + 1, 15) if all(e <= s or s + need <= b for x in busy.values() for b, e in x)]
        if free and free[0] > 600:
            break
    clock = lambda m: f"{m // 60}:{m % 60:02d}"  # noqa: E731
    text = "\n".join(f"{n}: " + ", ".join(f"{clock(a)}-{clock(b)}" for a, b in x) for n, x in busy.items())
    return f"Wann ist der früheste Zeitpunkt zwischen 9 und 18 Uhr, an dem wir alle vier {need} Minuten Zeit haben? Belegt sind:\n{text}\nBeginn nur zur vollen Viertelstunde.", clock(free[0])


def tour(r) -> tuple[str, str]:
    stops = ["Post", "Bank", "Arzt", "Baumarkt", "Bäcker"]
    way = {frozenset(x): r.randint(4, 35) for x in itertools.combinations(["Zuhause", *stops], 2)}
    best = min(sum(way[frozenset(x)] for x in itertools.pairwise(["Zuhause", *p, "Zuhause"])) for p in itertools.permutations(stops))
    text = "\n".join(f"{' – '.join(sorted(k))}: {v} min" for k, v in way.items())
    return f"Ich muss heute zu {', '.join(stops)} und wieder nach Hause. Wie viele Minuten dauert die kürzeste Runde, die Reihenfolge ist egal?\n{text}", str(best)


def letters(r) -> tuple[str, str]:
    words = ["Rücksendungsformular", "Sommersemester", "Klausurzulassung", "Mitgliederversammlung", "Kostenvoranschlag", "Wasserrettung", "Terminbestätigung", "Abschlussarbeit", "Messestand",
             "Prozessanalyse", "Tasse", "Lieferantenliste"]
    text, c = " ".join(r.choice(words) for _ in range(24)), r.choice("esr")
    return f"Wie oft kommt der Buchstabe „{c}“ (groß oder klein) in diesem Text vor?\n{text}", str(text.lower().count(c))


def savings(r) -> tuple[str, str]:
    start, rate, more, pct, years = r.randint(5, 40) * 100, r.randint(5, 30) * 10, r.randint(1, 4) * 5, r.randint(15, 45) / 10, r.randint(4, 9)
    have, put = start * 1.0, rate
    for y in range(years):
        have = have * (1 + pct / 100) + put * 12
        put += more
    return (f"Ich habe {start} € und spare jeden Monat {rate} €. Jedes Jahr erhöhe ich die Monatsrate um {more} €. Am Ende jedes Jahres kommen erst {_one(pct)} % Zinsen"
            f" auf das Guthaben vom Jahresanfang dazu, dann die zwölf Raten des Jahres (ohne Zinsen). Wie viel habe ich nach {years} Jahren, auf ganze Euro gerundet?"), str(round(have))


def grades(r) -> tuple[str, str]:
    done = [(r.choice([13, 17, 20, 23, 27, 30, 33]), r.choice([5, 6, 10])) for _ in range(7)]
    open_, aim = r.choice([10, 12, 15]), r.choice([18, 19, 20, 21])
    marks = [10, 13, 17, 20, 23, 27, 30, 33, 37, 40]
    fits = [m for m in marks if (sum(g * e for g, e in done) + m * open_) <= aim * (sum(e for _, e in done) + open_)]
    if not fits or fits[-1] in (10, 40):
        return grades(r)
    text = ", ".join(f"{_one(g / 10)} ({e} ECTS)" for g, e in done)
    return (f"Meine Noten: {text}. Offen ist noch eine Arbeit mit {open_} ECTS. Welche Note brauche ich da mindestens, damit mein gewichteter Schnitt höchstens {_one(aim / 10)} ist? "
            f"Möglich sind {' '.join(_one(m / 10) for m in marks)}."), _one(fits[-1] / 10)


KINDS = (spending, courses, workdays, seats, tariffs, slots, tour, letters, savings, grades)


def right(reply: str, true: str) -> bool:
    """Steht die Lösung in der Antwort? Bei Zahlen als ganze Zahl, nicht als Teil einer anderen."""
    text = re.sub(r"(?<=\d)[.\u202f\u00a0 ](?=\d{3}(?!\d))", "", reply)
    end = text.strip().splitlines()[-1] if text.strip() else ""
    pat = rf"(?<![\d,.:]){re.escape(true)}(?![\d:]|[,.]\d)" if true[0].isdigit() else rf"\b{re.escape(true)}\b"
    if true[0].isdigit() or len(text) < 200:
        return bool(re.search(pat, text))
    return bool(re.search(pat, end)) or bool(re.search(pat, text[:200]))  # Namen stehen in langen Antworten alle da


def run(base_cfg=None, rounds: int = 2, verbose: bool = False, llm=None, seed: int = 0) -> dict:
    from .agent import tools
    from .evaluate import Env
    tasks = [(k, *k(random.Random(f"{seed}/{i}/{k.__name__}"))) for i in range(rounds) for k in KINDS]
    score, took = {"früher": 0, "heute": 0}, {"früher": 0.0, "heute": 0.0}
    for n, (kind, question, true) in enumerate(tasks, 1):
        line = []
        for way in score:
            fewer = {k: v for k, v in tools.TOOLS.items() if way == "heute" or k not in NEW}
            with tempfile.TemporaryDirectory(prefix="stan-denken-") as d, mock.patch.dict(tools.TOOLS, fewer, clear=True):
                env, t0 = Env(Path(d), base_cfg, llm), time.monotonic()
                try:
                    reply = env.say(question)
                except Exception as exc:  # noqa: BLE001
                    reply = f"Fehler: {type(exc).__name__}: {exc}"
                took[way] += time.monotonic() - t0
            good = right(reply, true)
            score[way] += good
            line.append(f"{way} {'✓' if good else '✗'} {time.monotonic() - t0:4.0f} s")
            if verbose:
                print(f"    {way}: {reply[:300]!r}")
        print(f"{n:>2} {kind.__name__:<9} richtig wäre {true:<12} {'   '.join(line)}", flush=True)
    print("\n" + "\n".join(f"{way}: {score[way]} von {len(tasks)} richtig, im Schnitt {took[way] / len(tasks):.0f} s je Aufgabe" for way in score))
    return {"aufgaben": len(tasks), **score}
