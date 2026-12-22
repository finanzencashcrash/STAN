"""Sprache: eingehende Sprachnachrichten lokal transkribieren, Antworten optional als Sprachnachricht.

- Transkription: faster-whisper (CPU, int8), Modell einmal geladen und wiederverwendet.
- Sprachausgabe: Piper (lokal, offline) -> WAV -> ffmpeg -> OGG/Opus (WhatsApp-Sprachnachricht).
- Vorgelesen wird eine bereinigte Kurzfassung: keine Belegklammern, URLs, Freigabecodes oder Aufzählungszeichen.
"""

from __future__ import annotations

import logging
import re
import shutil
import subprocess
import tempfile
import threading
from pathlib import Path

log = logging.getLogger("stan.voice")


# Wortschatz-Hinweis für die Erkennung: Befehle an den Assistenten, damit „lösch den“ nicht zu „oder schon“ wird
VOCAB = ("Sprachbefehle an den Assistenten Stan: Lösch den Termin. Trag einen Termin ein. Verschieb den Termin auf 23 Uhr. "
         "Sag den Termin ab. Erinner mich morgen um 9 Uhr. Schreib eine Mail. Ja. Nein. Kairos.")

class VoiceError(RuntimeError):
    pass


def speakable(text: str, max_chars: int = 600) -> str:
    t = re.sub(r"\[[^\]]{1,80}\]", "", text)                       # Belege [D3 S.4], Handles in Klammern
    t = re.sub(r"https?://\S+", "", t)
    t = re.sub(r"^.*\b(ok|nein) [A-Z2-9]{5}\b.*$", "", t, flags=re.M)  # Freigabe-Bedienzeilen
    t = re.sub(r"^\s*([•\-*]|\d+[.)])\s+", "", t, flags=re.M)
    t = re.sub(r"[*_`#>]", "", t)
    t = re.sub(r"\s*\n\s*", ". ", t.strip())
    t = re.sub(r"\.\s*\.", ".", t)
    t = re.sub(r"\s{2,}", " ", t).strip(" .")
    if len(t) > max_chars:
        cut = t[:max_chars]
        end = max(cut.rfind(". "), cut.rfind("? "), cut.rfind("! "))
        t = (cut[:end + 1] if end > max_chars // 3 else cut.rsplit(" ", 1)[0]) + " Rest im Text."
    return t + ("." if t and t[-1] not in ".!?" else "")


class Voice:
    def __init__(self, app):
        self.app = app
        self.cfg = app.cfg.voice
        self._model = None
        self._lock = threading.Lock()
        self.run = subprocess.run  # Tests ersetzen das

    # ---------- eingehend ----------
    def can_transcribe(self) -> bool:
        if not self.cfg.transcribe:
            return False
        try:
            import faster_whisper  # noqa: F401
            return True
        except ImportError:
            return False

    def transcribe(self, data: bytes, filename: str = "sprachnachricht.ogg") -> str:
        from faster_whisper import WhisperModel
        with self._lock:
            if self._model is None:
                self._model = WhisperModel(self.cfg.whisper_model, device="cpu", compute_type="int8",
                                           cpu_threads=self.cfg.whisper_threads or 0)
            with tempfile.NamedTemporaryFile(suffix=Path(filename).suffix or ".ogg") as fh:
                fh.write(data)
                fh.flush()
                segments, _info = self._model.transcribe(fh.name, vad_filter=True, language="de",
                                                        beam_size=max(1, self.cfg.whisper_beam),
                                                        condition_on_previous_text=False,
                                                        initial_prompt=VOCAB)
                return " ".join(s.text.strip() for s in segments).strip()

    # ---------- ausgehend ----------
    def can_speak(self) -> bool:
        c = self.cfg
        return bool(c.reply_with_voice and c.piper_model and Path(c.piper_model).exists()
                    and shutil.which(c.piper_bin) and shutil.which(c.ffmpeg_bin))

    def synthesize(self, text: str) -> bytes:
        """Text -> OGG/Opus-Bytes. Wirft VoiceError bei Fehlern."""
        c = self.cfg
        say = speakable(text, c.max_chars)
        if not say:
            raise VoiceError("nichts vorzulesen")
        with tempfile.TemporaryDirectory(prefix="stan-tts-") as d:
            wav, ogg = Path(d) / "out.wav", Path(d) / "out.ogg"
            r = self.run([c.piper_bin, "--model", c.piper_model, "--output_file", str(wav)], input=say.encode(),
                         capture_output=True, timeout=120)
            if r.returncode != 0 or not wav.exists():
                raise VoiceError(f"Piper fehlgeschlagen: {(r.stderr or b'')[-200:].decode(errors='replace')}")
            r = self.run([c.ffmpeg_bin, "-y", "-loglevel", "error", "-i", str(wav), "-ac", "1", "-ar", "48000",
                          "-c:a", "libopus", "-b:a", "32k", "-application", "voip", str(ogg)],
                         capture_output=True, timeout=120)
            if r.returncode != 0 or not ogg.exists():
                raise VoiceError(f"ffmpeg fehlgeschlagen: {(r.stderr or b'')[-200:].decode(errors='replace')}")
            return ogg.read_bytes()
