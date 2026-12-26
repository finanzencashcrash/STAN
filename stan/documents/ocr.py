"""Bilder öffnen und Text darauf erkennen. Texterkennung mit Tesseract: bevorzugt das pip-Paket tesserocr (bringt Tesseract mit, kein apt nötig),
sonst ein installiertes `tesseract` über pytesseract. Sprachdaten: ~/.local/share/stan/tessdata."""

from __future__ import annotations

import io
import os
import shutil
from pathlib import Path


def tessdata() -> Path:
    return Path(os.environ.get("STAN_TESSDATA") or Path.home() / ".local" / "share" / "stan" / "tessdata")


def _tesserocr():
    if not (tessdata() / "deu.traineddata").exists():
        return None
    try:
        import tesserocr
        return tesserocr
    except ImportError:
        return None


def engine() -> str | None:
    if _tesserocr():
        return "tesserocr"
    if shutil.which("tesseract"):
        try:
            import pytesseract  # noqa: F401
            return "tesseract"
        except ImportError:
            return None
    return None


def read(img) -> str:
    """Text eines PIL-Bildes; "" wenn nichts erkannt."""
    t = _tesserocr()
    if t:
        return t.image_to_text(img, lang="deu+eng", path=str(tessdata()) + "/").strip()
    import pytesseract
    return pytesseract.image_to_string(img, lang="deu+eng").strip()


def picture(data: bytes):
    """PIL-Bild, aufrecht: Handys speichern gedrehte Fotos ungedreht und nur mit einem Vermerk. iPhone-Fotos (HEIC) gehen, wenn pillow-heif da ist."""
    from PIL import Image, ImageOps
    if data[4:8] == b"ftyp" and data[8:12] != b"avif":
        import pillow_heif
        pillow_heif.register_heif_opener()
    img = Image.open(io.BytesIO(data))
    if img.width * img.height > 80_000_000:
        raise ValueError("Bild zu groß")
    img.load()
    return ImageOps.exif_transpose(img)


def plain(data: bytes) -> tuple[bytes, str]:
    """(Inhalt, Typ) so, wie ihn das Bildmodell versteht: JPEG oder PNG und aufrecht. Alles andere wird umgewandelt."""
    kind = "image/jpeg" if data[:3] == b"\xff\xd8\xff" else "image/png" if data[:4] == b"\x89PNG" else ""
    try:
        from PIL import Image
        if kind and Image.open(io.BytesIO(data)).getexif().get(0x0112, 1) == 1:
            return data, kind
        out = io.BytesIO()
        picture(data).convert("RGB").save(out, "JPEG", quality=92)
        return out.getvalue(), "image/jpeg"
    except Exception:  # noqa: BLE001 – ohne Pillow oder beschädigt: das Modell versucht es selbst
        return data, kind or "image/jpeg"
