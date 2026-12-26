"""Rechenkern gegen die Original-Excel (Lebenserwartungsbilder.xlsx), wie lifee/test/validate.ts."""

import json
from pathlib import Path

import pytest

from stan.finance import engine as E

REF = json.loads((Path(__file__).parent / "data" / "finance_excel_ref.json").read_text())
MAP = {"jahr": "A", "alter": "B", "einkommen": "D", "lebenskosten": "E", "persMiete": "F", "mieteinnahmen": "G",
       "eigentuemerkosten": "H", "schuldendienst": "I", "opCashflow": "J", "kaufmittel": "K", "gesamtCashflow": "L",
       "depotAnfang": "M", "depotErtrag": "N", "depotFluss": "O", "depotEnde": "P", "bankAnfang": "Q", "bankEnde": "R",
       "ungedeckt": "S", "schulden": "T", "immoWert": "U", "immoEK": "V", "vermoegen": "W", "barwert": "Y",
       "wohnkosten": "AB", "wohnkostenquote": "AC", "kreditzins": "AI", "tilgung": "AJ", "immoZuwachs": "AK",
       "startvermoegen": "AL", "vermoegensertrag": "AM", "jahresrendite": "AN", "sparbeitrag": "AO",
       "vermoegenNominal": "AP", "luecke": "AQ", "bankzinsReal": "AR", "irr": "AS", "bruecke": "BX"}


@pytest.fixture(scope="module")
def plan():
    p = E.default_plan()
    p["zusatzAusgaben"] = [0 if v in (None, "") else float(v) for v in REF["extra"]]
    return p


@pytest.fixture(scope="module")
def rows(plan):
    return E.compute(plan, with_irr=True)


def test_zeitachse_identisch_mit_excel(rows):
    bad, cnt = [], 0
    for r, x in zip(rows, REF["zeit"], strict=True):
        for k, c in MAP.items():
            a, b = r[k], x[c]
            if b in ("", None):
                if a not in (None, "") and (k in ("irr", "jahresrendite") or abs(a) > 1e-6):
                    bad.append((r["jahr"], k, a, b))
                continue
            if a is None:
                bad.append((r["jahr"], k, a, b))
                continue
            cnt += 1
            if abs(a - b) / max(1, abs(b)) > 1e-7:
                bad.append((r["jahr"], k, a, b))
        for o, c in enumerate(["AD", "AE", "AF", "AG", "AH"]):
            if abs(r["restschuld"][o] - x[c]) > 1e-6:
                bad.append((r["jahr"], "restschuld", o))
    assert cnt > 2500 and not bad, bad[:10]


def test_szenarien_und_sensitivitaet(plan):
    for s, x in zip(E.szenarien(plan), REF["szen"], strict=True):
        assert abs(s["endReal"] - x[7]) < 1e-4 and abs(s["barwert"] - x[9]) < 1e-4
        assert abs(s["wohnBarwert"] - x[10]) < 1e-4 and abs(s["delta"] - x[11]) < 1e-4
        assert s["einordnung"] == x[12] and s["tragfaehig"] == x[13]
    for rendite, x in zip(plan["renditeBand"], REF["sens"], strict=True):
        for i, b in zip([0, 2, 1, 3, 4, 5], x[1:], strict=True):  # Reihenfolge der Spalten in der Excel
            end = E.compute(plan, objekte=E.szenario_objekte(plan, plan["szenarien"][i]), depot_rendite=rendite)[-1]
            assert end["luecke"] > 0 if b == "nicht finanziert" else abs(end["vermoegen"] - b) < 1e-3


def test_rente_und_auswertungen(plan, rows):
    a = E.analyse(plan, rows)
    assert abs(a["rente"]["ersatzquote"] - REF["rente"]["Ersatzquote gegen letztes Erwerbsjahr"]) < 1e-9
    assert abs(a["rente"]["gesamtausgaben"] - REF["rente"]["Gesamtausgaben im Rentenstart"]) < 1e-6
    sp = E.rendite_spanne(plan, 0, 3)
    assert abs(sp["endP50"] - rows[-1]["vermoegen"]) < 1e-6
    rb = E.rentenbeginn_sweep(plan)
    assert rb["fruehester"] is not None and E.compute(E.plan_mit_rentenalter(plan, rb["fruehester"]))[-1]["luecke"] <= 0
    kj = E.kaufjahr_sweep(plan)
    assert abs(next(x for x in kj["punkte"] if x["jahr"] == 2035)["endvermoegen"] - 5473411.59453856) < 1e-3
    z = E.ziel_rechner(plan, 5_000_000, 60)
    assert z["extraSparrate"] is not None
    p2 = dict(plan, zusatzAusgaben=[(-z["extraSparrate"] * 12 if r["alter"] < 60 else 0) for r in rows])
    assert next(r for r in E.compute(p2) if r["alter"] == 60)["vermoegen"] >= 5_000_000 - 1


def test_immobilien_kennzahlen():
    for i, x in enumerate(REF["immo"]):
        k = E.objekt_kennzahlen(E.default_prop(i))
        got = [k["nebenkosten"], k["kaufmittelbedarf"], k["eigenkapital"], k["kredit"], k["monatsmiete"],
               k["jahresmieteBrutto"], k["jahresmieteNetto"], k["startschuldendienst"], k["eigentuemerkosten"]]
        assert all(abs(a - b) < 1e-6 for a, b in zip(got, x[1:], strict=True)), (i, got, x)
