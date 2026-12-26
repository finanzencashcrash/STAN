"""Eine einzelne kaputte Datei darf STAN weder anhalten noch mitreißen."""

import os
import signal
import threading
import time

import pytest

from stan.documents import apart
from stan.documents.parsers import ParseError, parse


# Der Helfer kennt keine Testdateien, deshalb Funktionen aus der Standardbibliothek
def test_answers_and_errors_come_back():
    assert apart.run(sum, [1, 2, 3]) == 6
    with pytest.raises(ZeroDivisionError):
        apart.run(divmod, 1, 0)
    assert apart.run(os.getpid) != os.getpid() and apart.run(os.getpid) == apart.run(os.getpid)  # derselbe Helfer für die nächste Datei
    assert apart.run(os.getenv, "STAN_GEHEIM") is None
    with pytest.raises(RuntimeError):  # Ergebnis, das sich nicht übertragen lässt
        apart.run(threading.Lock)


def test_secrets_stay_out(monkeypatch):
    monkeypatch.setenv("STAN_GEHEIM", "x")
    monkeypatch.setattr(apart, "_idle", [])
    assert apart.run(os.getenv, "STAN_GEHEIM") is None and apart.run(os.getenv, "HOME")


def test_a_hanging_file_is_given_up(monkeypatch):
    monkeypatch.setattr(apart, "QUIET_S", 0.4)
    began = time.monotonic()
    with pytest.raises(apart.GaveUp, match="nicht zum Ende"):
        apart.run(time.sleep, 30)
    assert time.monotonic() - began < 5
    monkeypatch.setattr(apart, "QUIET_S", 60)
    assert apart.run(sum, [1]) == 1


def test_a_crash_only_hits_the_helper():
    pid = apart.run(os.getpid)
    with pytest.raises(apart.GaveUp, match="abgestürzt"):
        apart.run(signal.raise_signal, signal.SIGSEGV)
    assert apart.run(os.getpid) != pid


def test_a_helper_that_waited_too_long_is_replaced(monkeypatch):
    pid = apart.run(os.getpid)
    monkeypatch.setattr(apart, "IDLE_S", 0)
    assert apart.run(os.getpid) != pid


def test_several_at_once():
    out = []
    threads = [threading.Thread(target=lambda i=i: out.append(apart.run(divmod, i, 7))) for i in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(out) == sorted(divmod(i, 7) for i in range(20)) and len(apart._idle) <= apart.SPARE


@pytest.mark.parametrize("how", ["direkt", "verwiesen", "über zwei"])
def test_a_form_field_that_points_to_itself(how, monkeypatch):
    import pymupdf
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 72), "Antrag auf Erstattung der Reisekosten vom 3. Mai")
    w = pymupdf.Widget()
    w.field_name, w.field_type, w.field_value, w.rect = "name", pymupdf.PDF_WIDGET_TYPE_TEXT, "Kim", pymupdf.Rect(72, 100, 200, 120)
    page.add_widget(w)
    field = next(x for x, kind, _ in page.annot_xrefs() if kind == pymupdf.PDF_ANNOT_WIDGET)
    other = doc.get_new_xref()
    doc.update_object(other, {"direkt": "<<>>", "verwiesen": f"[{field} 0 R]", "über zwei": f"<</Kids [{field} 0 R]>>"}[how])
    doc.xref_set_key(field, "Kids", {"direkt": f"[{field} 0 R]", "verwiesen": f"{other} 0 R", "über zwei": f"[{other} 0 R]"}[how])
    monkeypatch.setattr(apart, "QUIET_S", 30)
    assert "Reisekosten" in parse(doc.tobytes(), "antrag.pdf").segments[0].text


def test_pdf_answers_as_before():
    with pytest.raises(ParseError):
        parse(b"%PDF-1.4 kaputt", "x.pdf")
