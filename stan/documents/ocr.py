"""Texterkennung mit Tesseract: bevorzugt das pip-Paket tesserocr (bringt Tesseract mit, kein apt nötig),
sonst ein installiertes `tesseract` über pytesseract. Sprachdaten: ~/.local/share/stan/tessdata."""

from __future__ import annotations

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
