"""Bilder ohne Auftrag: kurz antworten, einsortieren, ein Album gemeinsam beantworten."""

import io
import json
import time

import httpx
import pytest

from stan.channels.base import ChannelHub, Inbound
from stan.services import pictures
from test_pc import e  # noqa: F401 (Fixture)


def photo(color="red", day=None):
    from PIL import Image
    img, buf = Image.new("RGB", (8, 8), color), io.BytesIO()
    exif = Image.Exif()
    if day:
        exif[0x0132] = day
    img.save(buf, "JPEG", exif=exif)
    return buf.getvalue()


@pytest.fixture
def cam(e):  # noqa: F811
    e.app.cfg.vision.enabled = True
    e.asked, e.say = [], {"kurz": "Geschmückter Baum mit Geschenken.", "beschreibung": "Baum, Lichterkette", "ordner": "Bilder/Weihnachten 2026", "titel": "Weihnachtsbaum"}

    def model(req):
        e.asked.append(json.loads(req.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": e.say if isinstance(e.say, str) else json.dumps(e.say)}}]})
    e.app.http_transport = httpx.MockTransport(model)
    return e


def send(e, *files, text=""):  # noqa: F811
    return e.app.agent.handle(e.conv(), text, list(files)).text


def test_picture_is_filed_and_answer_is_short(cam):
    r = send(cam, ("bild.jpg", photo(day="2026:12:24 18:30:00")))
    assert r == "Geschmückter Baum mit Geschenken.\nLiegt in Bilder/Weihnachten 2026."
    f = cam.home / "Bilder/Weihnachten 2026/2026-12-24 Weihnachtsbaum.jpg"
    assert f.read_bytes() == photo(day="2026:12:24 18:30:00") and len(cam.asked) == 1 and cam.app.llm.calls == []
    assert "Taken: 24.12.2026" in cam.asked[0]["messages"][1]["content"][1]["text"]
    # das nächste Bild kennt den Ordner; gleicher Name überschreibt nichts, dasselbe Bild kommt nicht doppelt
    send(cam, ("b.jpg", photo("blue", "2026:12:24 19:00:00")))
    send(cam, ("b.jpg", photo("blue", "2026:12:24 19:00:00")))
    assert "Bilder/Weihnachten 2026" in cam.asked[1]["messages"][1]["content"][1]["text"]
    assert sorted(x.name for x in f.parent.iterdir()) == ["2026-12-24 Weihnachtsbaum (2).jpg", "2026-12-24 Weihnachtsbaum.jpg"]
    # Ort steht im Verlauf, damit „leg das woanders hin“ geht
    assert str(f) in json.dumps(cam.app.sessions.history(cam.conv().conv_id), default=str, ensure_ascii=False)


@pytest.mark.parametrize("ordner", ["../../.ssh", "/etc/cron.d", ".config/autostart", "Bilder/../../x", "~/.bashrc"])
def test_folder_from_the_model_stays_inside(cam, ordner):
    cam.say["ordner"] = ordner
    send(cam, ("b.jpg", photo()))
    new = [p for p in cam.home.rglob("*Weihnachtsbaum*.jpg") if cam.home / "stan" not in p.parents]
    assert len(new) == 1 and cam.home / "Bilder" in new[0].parents
    assert not any(x.startswith(".") for x in new[0].relative_to(cam.home).parts)


def test_not_filed_through_a_link_to_elsewhere(cam, tmp_path):
    (cam.home / "Bilder").mkdir()
    (cam.home / "Bilder" / "Extern").symlink_to(tmp_path)
    cam.say["ordner"] = "Bilder/Extern"
    assert "in STAN gespeichert" in send(cam, ("b.jpg", photo())) and not list(tmp_path.iterdir())


def test_unreadable_answer_switch_and_other_people(cam):
    cam.say = "Ein Baum."
    assert send(cam, ("a.jpg", photo())) == "Ein Baum."
    cam.say = {"kurz": "Baum.", "beschreibung": "x", "ordner": "Bilder/A", "titel": "t"}
    cam.app.cfg.vision.sort = False
    assert send(cam, ("b.jpg", photo("blue"))) == "Baum."
    cam.app.cfg.vision.sort = True
    conv = cam.app.sessions.get_or_create("whatsapp", "49150", "person_anna", "shared")
    assert cam.app.agent.handle(conv, "", [("c.jpg", photo("green"))]).text == "Baum." and not (cam.home / "Bilder").exists()


def test_with_text_the_order_counts(cam):
    seen = []
    cam.say = "Ein Baum."
    cam.app.llm.answers = [lambda msgs: seen.append(json.dumps(msgs, ensure_ascii=False)) or "Mach ich."]
    send(cam, ("a.jpg", photo()), text="Was ist das?")
    assert "pc_write mit aus=D" in seen[0] and not (cam.home / "Bilder").exists()


def test_folders_named_by_the_system(tmp_path):
    (tmp_path / ".config").mkdir()
    (tmp_path / ".config/user-dirs.dirs").write_text('XDG_PICTURES_DIR="$HOME/Fotos"\n')
    (tmp_path / "Fotos/Urlaub").mkdir(parents=True)
    assert pictures.bases(tmp_path)["Bilder"] == tmp_path / "Fotos" and pictures.known(tmp_path) == ["Bilder/Urlaub"]


def test_album_gets_one_answer(cam):
    hub, out = ChannelHub(cam.app), []
    cam.app.cfg.whatsapp.debounce_s = 0.3
    n = cam.app.cfg.whatsapp.owner_numbers[0]
    for i, c in enumerate(("red", "blue", "green")):
        hub.submit(Inbound("whatsapp", n, "", [(f"{c}.jpg", photo(c))], message_id=f"m{i}"), out.append)
    end = time.time() + 20
    while not out and time.time() < end:
        time.sleep(0.05)
    time.sleep(1)
    assert len(out) == 1 and out[0].startswith("3 Bilder angesehen:") and out[0].count("•") == 3 and out[0].count("Bilder/Weihnachten 2026") == 1
