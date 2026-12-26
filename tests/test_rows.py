"""Tabellen per SQL ändern: Zeilen löschen, einfügen, ändern. Alles, was auf sie zeigt, muss mitwandern."""

from __future__ import annotations

import csv
import io
import json

import openpyxl
import pytest
from openpyxl.chart import BarChart, Reference
from openpyxl.comments import Comment
from openpyxl.formatting.rule import CellIsRule
from openpyxl.styles import Font, PatternFill
from openpyxl.workbook.defined_name import DefinedName
from openpyxl.worksheet.datavalidation import DataValidation
from openpyxl.worksheet.table import Table

from conftest import FakeLLM
from stan import evaluate
from stan.agent.tools import TurnContext, run_tool
from stan.documents.ooxml import recalc
from stan.documents.rows import Shift, move


def book() -> bytes:
    """Titel, Kopf in Zeile 3, eine leere Zeile mittendrin, berechnete Spalte, Summe darunter, zweites Blatt, Diagramm und alles, was an Zeilen hängt."""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Etat & Co"
    ws["A1"] = "Haushalt"
    ws.merge_cells("A1:C1")
    for r in ([], ["Posten", "Netto", "Brutto", "Status"], ["Miete", 500, "=B4*2", "offen"], ["Strom", 60, "=B5*2", "offen"], [], ["Gas", 40, "=B7*2", "bezahlt"], ["Wasser", 30, "=B8*2", "offen"]):
        ws.append(r)
    ws.append([])
    ws.append(["Summe", "=SUM(B4:B8)", "=SUM(C4:C8)"])
    ws["A10"].font = Font(bold=True)
    ws["B8"].number_format = "0.00"
    ws["A7"].comment = Comment("Zähler ablesen", "Timo")
    ws.conditional_formatting.add("B4:B8", CellIsRule(operator="greaterThan", formula=["$B$7"], fill=PatternFill("solid", bgColor="FF0000")))
    dv = DataValidation(type="list", formula1='"offen,bezahlt"')
    dv.add("D4:D8")
    ws.add_data_validation(dv)
    ch = BarChart()
    ch.add_data(Reference(ws, min_col=2, min_row=3, max_row=8), titles_from_data=True)
    ws.add_chart(ch, "F12")
    two = wb.create_sheet("Übersicht")
    two["A1"], two["A2"] = "='Etat & Co'!B10", "=SUM('Etat & Co'!B4:B8)"
    two["A3"] = "='Etat & Co'!B5"
    wb.defined_names["kosten"] = DefinedName("kosten", attr_text="'Etat & Co'!$B$4:$B$8")
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def cells(data: bytes, sheet: str, values: bool = False) -> dict:
    ws = openpyxl.load_workbook(io.BytesIO(data), data_only=values)[sheet]
    return {c.coordinate: c.value for r in ws.iter_rows() for c in r if c.value is not None}


def test_deleting_a_row_takes_everything_along():
    new = recalc(move(book(), "Etat & Co", gone=[5]))[0]
    c, v = cells(new, "Etat & Co"), cells(new, "Etat & Co", True)
    assert c["A6"] == "Gas" and c["C6"] == "=B6*2" and c["B9"] == "=SUM(B4:B7)" and v["B9"] == 570 and v["C9"] == 1140
    assert cells(new, "Übersicht") == {"A1": "='Etat & Co'!B9", "A2": "=SUM('Etat & Co'!B4:B7)", "A3": "='Etat & Co'!#REF!"}
    wb = openpyxl.load_workbook(io.BytesIO(new))
    ws = wb["Etat & Co"]
    assert ws["A6"].comment.text == "Zähler ablesen" and ws["A9"].font.b and ws["B7"].number_format == "0.00"
    assert [str(r.sqref) for r in ws.conditional_formatting] == ["B4:B7"] and next(iter(ws.conditional_formatting)).rules[0].formula == ["$B$6"]
    assert str(ws.data_validations.dataValidation[0].sqref) == "D4:D7" and wb.defined_names["kosten"].attr_text == "'Etat & Co'!$B$4:$B$7"
    assert [str(m) for m in ws.merged_cells.ranges] == ["A1:C1"]
    assert ws._charts[0].series[0].val.numRef.f == "'Etat & Co'!$B$4:$B$7" and ws._charts[0].anchor._from.row == 10


def test_new_rows_join_the_sum_the_chart_and_the_look():
    new = move(book(), "Etat & Co", after=8, new=2)
    c = cells(new, "Etat & Co")
    assert c["B12"] == "=SUM(B4:B10)" and c["C9"] == "=B9*2" and c["C10"] == "=B10*2" and "A9" not in c
    wb = openpyxl.load_workbook(io.BytesIO(new))
    ws = wb["Etat & Co"]
    assert ws["B10"].number_format == "0.00" and ws._charts[0].series[0].val.numRef.f == "'Etat & Co'!$B$4:$B$10"
    assert cells(new, "Übersicht")["A2"] == "=SUM('Etat & Co'!B4:B10)" and str(ws.data_validations.dataValidation[0].sqref) == "D4:D10"


@pytest.mark.parametrize("ref, gone, want", [
    ("B2:B9", [2, 9], "B2:B7"), ("$B$5", [5], "#REF!"), ("B3:B4", [3, 4], "#REF!"), ("B:B", [3], "B:B"), ("3:7", [4], "3:6"), ("Andere!B5", [2], "Andere!B5"),
    ("X!C9", [1, 2, 3], "X!C6"), ("x!$C$9:D$12", [10], "x!$C$9:D$11"), ("Umsatz2024", [1], "Umsatz2024"), ("A1:B1048576", [5], "A1:B1048575")])
def test_references(ref, gone, want):
    assert Shift("X", gone).ref(ref, "X") == want


def test_a_total_over_the_only_row_left_grows_again_and_merged_cells_do_not():
    s = Shift("T", after=4, new=2)
    assert s.formula("SUM(B4:B4)", "T") == "SUM(B4:B6)" and s.formula("SUM(B4:D4)+B4", "T", 9) == "SUM(B4:D4)+B4"
    wb = openpyxl.Workbook()
    ws = wb.active
    for r in (["Art", "x"], ["Essen", 1], ["", 2], ["", 3]):
        ws.append(r)
    ws.merge_cells("A2:A4")
    out = io.BytesIO()
    wb.save(out)
    assert [str(x) for x in openpyxl.load_workbook(io.BytesIO(move(out.getvalue(), "Sheet", after=4, new=2)))["Sheet"].merged_cells.ranges] == ["A2:A4"]


def test_running_totals_do_not_reach_into_new_rows():
    s = Shift("X", after=5, new=1)
    assert s.formula("SUM(B$2:B5)", "X", 5) == "SUM(B$2:B5)" and s.formula("SUM(B$2:B5)", "X", 9) == "SUM(B$2:B6)"
    assert s.formula('IF(A7="B7 bleibt",SUM(B2:C5)*1.5,Tabelle1[Netto])', "X", 7) == 'IF(A8="B7 bleibt",SUM(B2:C6)*1.5,Tabelle1[Netto])'


# ---------------- über das Werkzeug ----------------
@pytest.fixture()
def e(tmp_path):
    return evaluate.Env(tmp_path, llm=FakeLLM())


def put(e, name: str, data: bytes) -> str:
    return e.app.documents.process("owner", e.app.documents.receive("owner", name, data, {"channel": "whatsapp"})).dataset_ids[0]


def call(e, tool="edit_table", **a):
    c = TurnContext(e.app, e.conv(), "owner", "runtime", 3000, touched_docs=[], actions=[], ordered=True)
    return json.loads(run_tool(c, tool, a))


def now(e, r) -> bytes:
    return e.app.documents.original("owner", r["ergebnis"]["document_id"])[1]


def test_change_delete_and_add_rows_by_condition(e):
    t = put(e, "etat.xlsx", book())
    r = call(e, dataset_id=t, sql=f"UPDATE {t} SET status = 'bezahlt' WHERE status = 'offen' AND netto < 100")
    assert r["ergebnis"]["geänderte_zeilen"] == 2 and "Zeile 8 (Wasser" in " ".join(r["ergebnis"]["zeilen"])
    assert {k: v for k, v in cells(now(e, r), "Etat & Co").items() if k[0] == "D"} == {"D3": "Status", "D4": "offen", "D5": "bezahlt", "D7": "bezahlt", "D8": "bezahlt"}
    r = call(e, dataset_id=t, sql=f"INSERT INTO {t}(posten, netto) VALUES ('Internet', '39,90'), ('Handy', 10)")  # die alte Kennung meint weiter dieselbe Tabelle
    v = cells(now(e, r), "Etat & Co", True)
    assert v["A9"] == "Internet" and v["B9"] == 39.9 and v["C9"] == 79.8 and v["A12"] == "Summe" and v["B12"] == 679.9 and v["C12"] == 1359.8
    r = call(e, dataset_id=t, sql=f"DELETE FROM {t} WHERE status = 'bezahlt'")
    v = cells(now(e, r), "Etat & Co", True)
    assert [v.get(f"A{i}") for i in range(4, 10)] == ["Miete", None, "Internet", "Handy", None, "Summe"] and v["B9"] == 549.9
    assert call(e, "table_query", dataset_id=r["ergebnis"]["tabellen"][0], sql=f"SELECT _row FROM {r['ergebnis']['tabellen'][0]} WHERE posten='Handy'")["rows"] == [{"_row": 7}]


def test_dates_stay_dates_and_can_be_compared(e):
    from datetime import datetime
    wb = openpyxl.Workbook()
    for x in (["Aufgabe", "Fällig"], ["A", datetime(2026, 1, 5)], ["B", datetime(2026, 3, 1)]):
        wb.active.append(x)
    out = io.BytesIO()
    wb.save(out)
    t = put(e, "aufgaben.xlsx", out.getvalue())
    assert call(e, "table_query", dataset_id=t, sql=f"SELECT aufgabe FROM {t} WHERE fallig = '2026-03-01'")["rows"] == [{"aufgabe": "B"}]
    r = call(e, dataset_id=t, sql=f"UPDATE {t} SET fallig = date(fallig, '+7 days') WHERE fallig < '2026-02-01'")
    r = call(e, dataset_id=t, sql=f"INSERT INTO {t} VALUES (NULL, 'C', '24.12.2026')")
    ws = openpyxl.load_workbook(io.BytesIO(now(e, r))).active
    assert [ws[f"B{i}"].value for i in (2, 3, 4)] == [datetime(2026, 1, 12), datetime(2026, 3, 1), datetime(2026, 12, 24)]


def test_csv_keeps_its_spelling_and_leading_zeros(e):
    data = "Name;PLZ;Betrag\r\nMüller;01067;1.234,50\r\nKöhler;24114;7,25\r\nWeiß;80331;3\r\n".encode("cp1252")
    t = put(e, "kunden.csv", data)
    assert call(e, "table_query", dataset_id=t, sql=f"SELECT plz FROM {t} LIMIT 1")["rows"] == [{"plz": "01067"}]
    r = call(e, dataset_id=t, sql=f"UPDATE {t} SET betrag = betrag * 2 WHERE name = 'Köhler'")
    assert now(e, r) == data.replace(b"7,25", b"14,5")
    r = call(e, dataset_id=t, sql=f"INSERT INTO {t}(name, plz, betrag) VALUES ('Ünal', '04109', 5.5)")
    assert now(e, r).decode("cp1252").endswith("Weiß;80331;3\r\nÜnal;04109;5,5\r\n")
    r = call(e, dataset_id=t, sql=f"DELETE FROM {t} WHERE plz LIKE '0%'")
    assert [x[0] for x in csv.reader(io.StringIO(now(e, r).decode("cp1252")), delimiter=";")] == ["Name", "Köhler", "Weiß"]


def test_only_this_table_can_be_changed_and_a_miss_says_so(e):
    a, b = put(e, "a.csv", b"n;x\nA;1\nB;2\n"), put(e, "b.csv", b"n;x\nB;9\nC;8\n")
    assert "Keine Zeile passt" in call(e, dataset_id=a, sql=f"UPDATE {a} SET x = 5 WHERE n = 'Z'")["fehler"]
    assert "steht das schon so" in call(e, dataset_id=a, sql=f"UPDATE {a} SET x = 1 WHERE n = 'A'")["ergebnis"]["unverändert"]
    assert "nur Änderungen an dieser" in call(e, dataset_id=a, sql=f"DELETE FROM {b}")["fehler"]
    assert "Spalten: n, x" in call(e, dataset_id=a, sql=f"UPDATE {a} SET y = 1")["fehler"]
    assert "fehler" in call(e, dataset_id=a, sql="DROP TABLE x") and "fehler" in call(e, dataset_id=a, sql=f"UPDATE {a} SET x=1; DELETE FROM {a}")
    r = call(e, dataset_id=a, sql=f"UPDATE {a} SET x = (SELECT x FROM {b} WHERE {b}.n = {a}.n) WHERE n IN (SELECT n FROM {b})")
    assert now(e, r) == b"n;x\nA;1\nB;9\n"


def test_a_formatted_table_never_loses_its_last_row(e):
    wb = openpyxl.Workbook()
    for x in (["A", "B"], ["x", 1], ["y", 2]):
        wb.active.append(x)
    wb.active.add_table(Table(displayName="Liste", ref="A1:B3"))
    out = io.BytesIO()
    wb.save(out)
    t = put(e, "liste.xlsx", out.getvalue())
    r = call(e, dataset_id=t, sql=f"INSERT INTO {t}(a, b) VALUES ('z', 3)")
    assert openpyxl.load_workbook(io.BytesIO(now(e, r))).active.tables["Liste"].ref == "A1:B4"
    r = call(e, dataset_id=t, sql=f"DELETE FROM {t}")
    ws = openpyxl.load_workbook(io.BytesIO(now(e, r))).active
    assert ws.tables["Liste"].ref == "A1:B2" and ws["A2"].value is None
