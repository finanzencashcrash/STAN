"""Schreiben und Messen auf einer PyMuPDF-Seite, mit einer Schrift, die Umlaute und € kann."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

FONTS = ["/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
         "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf", "/usr/share/fonts/TTF/DejaVuSans.ttf"]


@lru_cache(1)
def font():
    """(Schrift zum Messen, ihre Datei oder None)."""
    import pymupdf
    file = next((f for f in FONTS if Path(f).exists()), None)
    return (pymupdf.Font(fontfile=file) if file else pymupdf.Font("helv")), file


class Pen:
    def __init__(self, page):
        self.page = page
        self.font, self.file = font()
        if self.file:
            page.insert_font(fontname="stan", fontfile=self.file)

    def width(self, s: str, size: float) -> float:
        return self.font.text_length(s, size)

    def text(self, xy, s: str, size: float = 10, color=(0, 0, 0), align: str = "left") -> None:
        """Eine Zeile. align: xy ist ihr linker Rand (left), ihre Mitte (center) oder ihr rechter Rand (right)."""
        if not self.file:
            s = s.replace("€", "EUR").replace("–", "-").replace("•", "-")
        x = xy[0] - self.width(s, size) * {"left": 0, "center": 0.5, "right": 1}[align]
        self.page.insert_text((x, xy[1]), s, fontsize=size, fontname="stan" if self.file else "helv", color=color)

    def fit(self, s: str, size: float, width: float) -> str:
        """Auf die Breite gekürzt."""
        if self.width(s, size) <= width:
            return s
        while s and self.width(s + "…", size) > width:
            s = s[:-1]
        return s.rstrip() + "…"

    def wrap(self, s: str, size: float, width: float) -> list[str]:
        """Umbruch zwischen Wörtern nach echter Breite."""
        out, line = [], ""
        for w in s.replace(" €", "\u00a0€").replace(" %", "\u00a0%").split(" "):
            if line and self.width(f"{line} {w}", size) > width:
                out.append(line)
                line = w
            else:
                line = f"{line} {w}".strip()
        return [*out, line] if line else out
