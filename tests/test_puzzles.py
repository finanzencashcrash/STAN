"""Die Knobelaufgaben von `stan eval --denken`: Stimmt die Lösung, wird sie erkannt, und fehlen beim Vergleich wirklich die neuen Werkzeuge?"""

import itertools
import random
import re

import pytest

from conftest import FakeLLM
from stan import puzzles


@pytest.mark.parametrize("kind", puzzles.KINDS)
def test_every_puzzle_has_one_answer_that_is_recognised(kind):
    for seed in range(60):
        question, true = kind(random.Random(seed))
        assert puzzles.right(f"Das sind **{true}**.", true) and not puzzles.right("Das weiß ich nicht.", true), question
        assert (question, true) == kind(random.Random(seed))  # gleiche Zahl, gleiche Aufgabe


def test_numbers_inside_other_numbers_do_not_count():
    assert puzzles.right("Du kommst auf 30.194 €.", "30194") and not puzzles.right("Du kommst auf 130.194 €.", "30194")
    assert not puzzles.right("146,42 € von 1.146,420", "46,42") and not puzzles.right("Um 17:00", "17")


def test_the_seats_really_follow_from_the_hints():
    q, true = puzzles.seats(random.Random(5))
    names = q.split(": ")[1].split(". ")[0].split(", ")
    hints = q.split(". ")[1:-1]

    def fits(p, h):
        a, b = h.split()[0], re.sub(r"\W", "", h.split()[-1])
        if "nebeneinander" in h:
            a, b = h.split()[0], h.split()[2]
            return abs(p.index(a) - p.index(b)) != 1
        return p.index(a) < p.index(b) if "links" in h else p.index(a) == p.index(b) + 1
    assert {p[2] for p in itertools.permutations(names) if all(fits(p, h) for h in hints)} == {true}


def test_the_comparison_takes_the_new_tools_away(capsys):
    llm = FakeLLM()
    llm.answers = ["Keine Ahnung."] * 100
    assert puzzles.run(rounds=1, llm=llm) == {"aufgaben": 10, "früher": 0, "heute": 0}
    fixed = [m[0]["content"] for _, m, *_ in llm.calls if m[0]["role"] == "system"]
    with_, without = [x for x in fixed if "- programm(" in x or "programm:" in x or "- programm" in x], [x for x in fixed if "- programm" not in x]
    assert with_ and without and "0 von 10 richtig" in capsys.readouterr().out
