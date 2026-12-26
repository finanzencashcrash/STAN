"""Packt .7z, .rar, .zst, .iso, .deb und Ähnliches aus und schreibt den Inhalt als tar auf die Standardausgabe.

Läuft als eigener Prozess (python -I unpack.py DATEI NAME PLATZ ANZAHL): Das Entpacken macht libarchive, eine C-Bibliothek, die jedes Ubuntu schon hat. Bringt eine
präparierte Datei sie zum Absturz, trifft das nur diesen Prozess.
"""

import ctypes as c
import io
import itertools
import sys
import tarfile

REGULAR, DONE, RAW = 0o100000, 1, 0x90000


def load():
    lib = c.CDLL("libarchive.so.13")
    for name in ("archive_read_new", "archive_entry_pathname_w", "archive_entry_pathname", "archive_error_string"):
        getattr(lib, name).restype = c.c_void_p
    lib.archive_entry_pathname_w.restype = c.c_wchar_p
    lib.archive_entry_pathname.restype = lib.archive_error_string.restype = c.c_char_p
    lib.archive_read_data.restype = c.c_ssize_t
    lib.archive_read_data.argtypes = [c.c_void_p, c.c_void_p, c.c_size_t]
    lib.archive_read_open_filename.argtypes = [c.c_void_p, c.c_char_p, c.c_size_t]
    lib.archive_read_next_header.argtypes = [c.c_void_p, c.POINTER(c.c_void_p)]
    lib.archive_entry_is_encrypted.argtypes = lib.archive_entry_filetype.argtypes = [c.c_void_p]
    for name in ("archive_read_support_filter_all", "archive_read_support_format_all", "archive_read_support_format_raw", "archive_entry_pathname_w", "archive_entry_pathname",
                 "archive_error_string", "archive_format", "archive_filter_count"):
        getattr(lib, name).argtypes = [c.c_void_p]
    return lib


class Stop(Exception):
    """Hier geht es nicht weiter. hard: auch das schon Ausgepackte zählt dann nicht."""

    def __init__(self, why: str, hard: bool):
        self.why, self.hard = why, hard


def locked(lib, a) -> bool:
    return b"ncrypt" in (lib.archive_error_string(a) or b"")


def content(lib, a, room: int) -> bytes:
    """Inhalt der Datei, an der das Archiv gerade steht."""
    chunk, got = c.create_string_buffer(1 << 20), bytearray()
    while (n := lib.archive_read_data(a, chunk, len(chunk))) > 0:
        got += chunk.raw[:n]
        if len(got) > room:
            raise Stop("zu groß", hard=True)
    if n < 0 and not got:
        raise Stop("passwort", hard=True) if locked(lib, a) else Stop("beschädigt", hard=False)
    return bytes(got)


def files(lib, a, room: int):
    """(Name, Inhalt) je Datei."""
    entry = c.c_void_p()
    while (code := lib.archive_read_next_header(a, c.byref(entry))) != DONE:
        if code < -20:  # -20 ist nur eine Warnung
            raise Stop("passwort" if locked(lib, a) else "beschädigt", hard=False)
        if lib.archive_format(a) == RAW and lib.archive_filter_count(a) < 2:  # nichts erkannt, gar nichts ausgepackt
            raise Stop("beschädigt", hard=True)
        if lib.archive_entry_is_encrypted(entry):
            raise Stop("passwort", hard=True)
        if lib.archive_entry_filetype(entry) in (REGULAR, 0):
            data = content(lib, a, room)
            room -= len(data)
            yield lib.archive_entry_pathname_w(entry) or (lib.archive_entry_pathname(entry) or b"").decode("utf-8", "replace"), data


def main(path: str, plain: str, room: int, most: int) -> str | None:
    """Gibt den Grund zurück, wenn es nicht ging."""
    try:
        lib = load()
    except OSError:
        return "fehlt"
    a, count = c.c_void_p(lib.archive_read_new()), 0
    for step in ("filter_all", "format_all", "format_raw"):  # raw: eine einzelne gepackte Datei ohne Verzeichnis (bericht.txt.zst)
        getattr(lib, f"archive_read_support_{step}")(a)
    if lib.archive_read_open_filename(a, path.encode(), 1 << 16) != 0:
        return "beschädigt"
    with tarfile.open(fileobj=sys.stdout.buffer, mode="w|") as out:
        try:
            for name, data in itertools.islice(files(lib, a, room), most):
                info = tarfile.TarInfo(plain if name in ("", "data") and not count else name)
                info.size = len(data)
                out.addfile(info, io.BytesIO(data))
                count += 1
        except Stop as s:
            return s.why if s.hard or not count else None
    return None if count else "leer"


if __name__ == "__main__":
    if why := main(sys.argv[1], sys.argv[2], int(sys.argv[3]), int(sys.argv[4])):
        sys.stderr.write(why)
        sys.exit(3)
