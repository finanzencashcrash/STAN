"""Systemkonfiguration.

Die Konfigurationsdatei liegt bewusst AUSSERHALB von ROOT (Standard: ~/.config/stan/stan.yaml),
damit der Agent sie nicht über seine eigenen Dateioperationen verändern kann. Secrets liegen in
~/.config/stan/secrets.env (Rechte 0600) und werden nie in Prompts, Knowledge oder Logs geschrieben.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .util import read_yaml

CONFIG_ENV = "STAN_CONFIG"
DEFAULT_CONFIG = Path.home() / ".config" / "stan" / "stan.yaml"


@dataclass
class LLMConfig:
    # OpenAI-kompatibler llama-server (llama.cpp). Ein generatives Modell zur Zeit.
    base_url: str = "http://127.0.0.1:8080"
    model_id: str = "local_default"
    # Kontext, den der Server mit -c bereitstellt (pro Slot). Broker plant darunter.
    context_tokens: int = 16384
    # Reserve für die Antwort.
    max_answer_tokens: int = 1024
    temperature: float = 0.4
    request_timeout_s: float = 600.0
    # Qwen3 & Co: Thinking-Modus erzeugt auf CPU minutenlange Gedankenschleifen. Standard aus.
    disable_thinking: bool = True
    # Anzahl Slots des Servers (--parallel). Jede Konversation bekommt einen festen Slot für Prompt-Cache.
    slots: int = 2
    # Nach dem Start den festen Prompt-Präfix je Slot vorberechnen (erstes „Hallo“ ohne Kaltstart)
    warmup: bool = True
    # Prompt-Cache der Slots beim Beenden sichern und beim Start laden (braucht --slot-save-path)
    persist_slots: bool = True
    slot_save_minutes: int = 30


@dataclass
class EmbedConfig:
    enabled: bool = False
    base_url: str = "http://127.0.0.1:8081"
    model_id: str = "embedding"
    query_prefix: str = "query: "
    doc_prefix: str = "passage: "
    batch_size: int = 16


@dataclass
class AgentConfig:
    max_steps: int = 5
    turn_timeout_s: float = 420.0  # Obergrenze pro Turn; normal sind 5 Schritte in 1–3 Minuten durch
    history_tokens: int = 3000
    context_tokens: int = 5000
    tool_result_tokens: int = 1500
    # Antwort direkt in der Schrittentscheidung erlauben: spart einen kompletten Modellaufruf
    inline_answer: bool = True
    # Aufträge, die nicht in eine Antwort passen, im Hintergrund zu Ende bringen (stan/services/job.py)
    finish_jobs: bool = True
    # In Gesprächspausen Dauerhaftes aus den eigenen Nachrichten des Owners merken (stan/services/reflect.py)
    learn: bool = True
    # Einmal am Tag von sich aus nachsehen, ob etwas übersehen wird; meldet sich nur, wenn es sich lohnt (stan/services/ahead.py)
    think_ahead: bool = True
    think_ahead_hour: int = 16
    # Werkzeugliste vorne im Prompt (Cache bei Folgenachrichten); false = wie früher hinter dem Kontext
    tools_in_system: bool = True


@dataclass
class WhatsAppConfig:
    enabled: bool = False
    sidecar_url: str = "http://127.0.0.1:8790"
    # E.164 ohne + (z. B. 491701234567). Nur diese Nummer ist Owner.
    owner_numbers: list[str] = field(default_factory=list)
    # Weitere erlaubte Absender -> person_id (Shared-Scope). Alle anderen werden ignoriert.
    shared_contacts: dict[str, str] = field(default_factory=dict)
    allow_groups: list[str] = field(default_factory=list)
    max_media_mb: int = 40
    # Tägliches Briefing per WhatsApp an Owner (ausdrückliche Ausnahme, Standard aus)
    daily_briefing: bool = False
    briefing_hour: int = 7
    # Wochenplan sonntags per WhatsApp (Kalender, Fristen, fällige Karten, offene Mails)
    weekly_plan: bool = True
    weekly_plan_hour: int = 18
    # Self-Chat wie bei OpenClaw: „Nachricht an dich selbst“ ist der STAN-Chat (eigene Nummer = Owner)
    self_chat: bool = True
    # Schnell hintereinander gesendete Nachrichten zu einer zusammenfassen (Sekunden, 0 = aus)
    debounce_s: float = 2.0
    # Nach so vielen Sekunden ohne Antwort eine kurze Zwischenmeldung senden (0 = aus)
    progress_after_s: float = 25.0


@dataclass
class WebConfig:
    host: str = "127.0.0.1"
    port: int = 8770
    # pbkdf2-Hash des Owner-Passworts; mit `stan passwd` setzen.
    password_hash: str | None = None
    session_hours: int = 12


@dataclass
class KairosConfig:
    enabled: bool = False
    host: str = ""          # Tailscale-IP dieses PCs (leer = automatisch per `tailscale ip -4`)
    port: int = 8771
    reminders: bool = True  # Nachfassen, Kündigungsfristen, Geburtstage per WhatsApp
    remind_hour: int = 8


@dataclass
class BackupConfig:
    enabled: bool = False
    repo: str | None = None  # z. B. /mnt/stan-backup/borg
    mount: str | None = None  # erwarteter Mountpunkt
    device_uuid: str | None = None  # erwartete Filesystem-UUID des Backupmediums
    schedule_hour: int = 3  # tägliches Backup ab dieser Uhrzeit (holt verpasste Läufe nach)
    keep_daily: int = 30
    keep_weekly: int = 12
    keep_monthly: int = -1  # -1 = unbegrenzt


@dataclass
class ResourceConfig:
    heavy_min_mem_pct: float = 20.0
    pause_mem_pct: float = 10.0
    disk_warn_pct: float = 15.0
    disk_block_pct: float = 10.0
    max_attempts: int = 3


@dataclass
class GoogleConfig:
    """Gmail + Google Kalender (Blueprint §17). Stufen: disconnected | read_only | drafts | confirmed_writes."""
    enabled: bool = False
    stage: str = "confirmed_writes"   # Senden/Kalender schreiben weiterhin nur mit Freigabe (ok CODE)
    mail_watch: bool = True           # neue Mails automatisch einordnen
    poll_minutes: int = 5
    mail_query: str = "in:inbox is:unread newer_than:2d -category:promotions -category:social -category:forums"
    auto_drafts: bool = True          # Antwortentwürfe selbstständig im Gmail-Entwürfe-Ordner anlegen
    notify_new_mail: bool = True      # wichtige neue Mails per WhatsApp melden
    calendar_id: str = "primary"
    confirm_events: bool = False      # true = auch ausdrücklich beauftragte neue Termine erst nach „ja“
    reminder_minutes: int = 60        # Erinnerung vor Terminen (0 = aus)


@dataclass
class LearningConfig:
    enabled: bool = True
    session_cards: int = 10           # Karten pro Abfragerunde
    llm_grading: bool = True          # Antwort vom Modell bewerten lassen (sonst Selbstbewertung 1–4)
    daily_reminder: bool = False      # Erinnerung „N Karten fällig“ per WhatsApp
    reminder_hour: int = 18
    cards_per_document: int = 30


@dataclass
class OnlineConfig:
    """Websuche (selbst gehostetes SearXNG), Webseiten lesen, News-Feeds, Wetter (Open-Meteo)."""
    searxng_url: str | None = None    # z. B. http://127.0.0.1:8888
    fetch_enabled: bool = True
    max_fetch_kb: int = 2048
    news_feeds: list[str] = field(default_factory=list)
    news_keywords: list[str] = field(default_factory=list)
    news_poll_hours: int = 3
    weather_place: str | None = None  # z. B. "Köln" – nur Stadtgenauigkeit
    weather_lat: float | None = None
    weather_lon: float | None = None


@dataclass
class NotifyConfig:
    """Handy-Push über ntfy. Topic/Token stehen in secrets.env (STAN_NTFY_TOPIC, STAN_NTFY_TOKEN)."""
    ntfy_url: str | None = None       # z. B. https://ntfy.sh oder eigener Server
    review_url: str = "http://127.0.0.1:8770/#appr"
    approvals: bool = True
    reminders: bool = True
    mail: bool = True
    answers: bool = True              # Antwort im Chat hat lange gedauert: Hinweis, dass sie da ist
    answers_after_s: int = 60


@dataclass
class VoiceConfig:
    """Sprachnachrichten: eingehend lokal transkribieren (faster-whisper), Antwort optional als Sprachnachricht (Piper)."""
    transcribe: bool = True
    whisper_model: str = "small"      # "base" ist ca. 2–3x schneller, etwas ungenauer
    whisper_beam: int = 5             # 1 = schneller, 5 = genauer (kurze Notizen: Unterschied nur wenige Sekunden)
    whisper_threads: int = 0          # 0 = automatisch
    reply_with_voice: bool = False    # true = auf Sprachnachrichten zusätzlich per Sprachnachricht antworten
    piper_bin: str = "piper"
    piper_model: str | None = None    # z. B. /opt/piper/de_DE-thorsten-high.onnx
    ffmpeg_bin: str = "ffmpeg"
    max_chars: int = 600


@dataclass
class VisionConfig:
    """Bildverständnis über einen zweiten llama-server mit Vision-Modell (--mmproj), siehe deploy/stan-vision.service."""
    enabled: bool = False
    base_url: str = "http://127.0.0.1:8082"
    max_tokens: int = 500
    timeout_s: int = 300
    sort: bool = True                 # Bilder ohne Text in Bilder/ oder Dokumente/ einsortieren (nur Owner, braucht pc.enabled)
    save_description: bool = True     # Beschreibung beim Bild speichern, damit es sich finden lässt


@dataclass
class ResearchConfig:
    """Hintergrund-Recherche: Suchanfragen, ≤ max_pages Quellen lesen, Bericht als Dokument ablegen."""
    max_queries: int = 3
    max_pages: int = 5
    page_chars: int = 6000


@dataclass
class SkillsConfig:
    """Selbst gebaute Abläufe (Skills): mehrstufig, im Hintergrund, alles wird nur einmal gelesen."""
    enabled: bool = True
    max_steps: int = 20               # Schritte pro Skill (mindestens 20)
    doc_chars: int = 24000            # je Dokument (Lebenslauf, Vorlagen) im Schritt-Kontext
    step_tokens: int = 1400           # Antwortlänge je Textschritt


@dataclass
class ChecksConfig:
    """Prüfaufgaben: wiederkehrende Aufträge, die STAN selbstständig ausführt (nur lesen, Entwürfe, Erinnerungen)."""
    enabled: bool = True
    max_active: int = 20
    max_steps: int = 8


@dataclass
class GitHubConfig:
    """Lesender Zugriff auf öffentliche GitHub-Repositories (Vorbilder für Skills suchen und lesen).
    Optionales Token in secrets.env: STAN_GITHUB_TOKEN (erhöht das Abfragelimit, nur Leserechte nötig)."""
    enabled: bool = True
    api_url: str = "https://api.github.com"
    raw_url: str = "https://raw.githubusercontent.com"
    max_file_kb: int = 256


@dataclass
class PCConfig:
    """Zugriff auf den eigenen Rechner (stan/connectors/pc.py)."""
    enabled: bool = True
    # true: jeder ändernde Befehl erst nach „ja“. false: direkt; nach dem Lesen von Mails oder Webseiten nur in den eigenen Ordnern und ohne Netz
    ask: bool = False
    timeout_s: int = 180
    # weitere Ordner oder Dateien (ab dem persönlichen Ordner), die STAN nie sehen soll
    private: list[str] = field(default_factory=list)


@dataclass
class ExtensionsConfig:
    """Fremde Programme und Dienste über MCP (stan/connectors/extensions.py). Eingetragen sind sie in erweiterungen.json."""
    enabled: bool = True


@dataclass
class Config:
    root: Path
    config_path: Path
    owner_name: str = "Owner"
    timezone: str = "Europe/Berlin"
    llm: LLMConfig = field(default_factory=LLMConfig)
    embed: EmbedConfig = field(default_factory=EmbedConfig)
    agent: AgentConfig = field(default_factory=AgentConfig)
    whatsapp: WhatsAppConfig = field(default_factory=WhatsAppConfig)
    web: WebConfig = field(default_factory=WebConfig)
    backup: BackupConfig = field(default_factory=BackupConfig)
    kairos: KairosConfig = field(default_factory=KairosConfig)
    resources: ResourceConfig = field(default_factory=ResourceConfig)
    google: GoogleConfig = field(default_factory=GoogleConfig)
    learning: LearningConfig = field(default_factory=LearningConfig)
    online: OnlineConfig = field(default_factory=OnlineConfig)
    notify: NotifyConfig = field(default_factory=NotifyConfig)
    voice: VoiceConfig = field(default_factory=VoiceConfig)
    vision: VisionConfig = field(default_factory=VisionConfig)
    research: ResearchConfig = field(default_factory=ResearchConfig)
    skills: SkillsConfig = field(default_factory=SkillsConfig)
    checks: ChecksConfig = field(default_factory=ChecksConfig)
    github: GitHubConfig = field(default_factory=GitHubConfig)
    pc: PCConfig = field(default_factory=PCConfig)
    extensions: ExtensionsConfig = field(default_factory=ExtensionsConfig)
    secrets: dict[str, str] = field(default_factory=dict, repr=False)

    @property
    def config_dir(self) -> Path:
        return self.config_path.parent

    @property
    def secrets_path(self) -> Path:
        return self.config_path.parent / "secrets.env"


def _merge(dc_cls, data: dict[str, Any] | None):
    data = data or {}
    known = {f for f in dc_cls.__dataclass_fields__}
    return dc_cls(**{k: v for k, v in data.items() if k in known})


def _read_secrets(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.exists():
        return out
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def load_config(path: str | Path | None = None, root_override: str | Path | None = None) -> Config:
    cfg_path = Path(path or os.environ.get(CONFIG_ENV) or DEFAULT_CONFIG).expanduser()
    data = read_yaml(cfg_path, {}) or {}
    root = Path(root_override or os.environ.get("STAN_ROOT") or data.get("root") or Path.home() / "stan-data")
    cfg = Config(
        root=root.expanduser().resolve(),
        config_path=cfg_path,
        owner_name=data.get("owner_name", "Owner"),
        timezone=data.get("timezone", "Europe/Berlin"),
        llm=_merge(LLMConfig, data.get("llm")),
        embed=_merge(EmbedConfig, data.get("embed")),
        agent=_merge(AgentConfig, data.get("agent")),
        whatsapp=_merge(WhatsAppConfig, data.get("whatsapp")),
        web=_merge(WebConfig, data.get("web")),
        backup=_merge(BackupConfig, data.get("backup")),
        kairos=_merge(KairosConfig, data.get("kairos")),
        resources=_merge(ResourceConfig, data.get("resources")),
        google=_merge(GoogleConfig, data.get("google")),
        learning=_merge(LearningConfig, data.get("learning")),
        online=_merge(OnlineConfig, data.get("online")),
        notify=_merge(NotifyConfig, data.get("notify")),
        voice=_merge(VoiceConfig, data.get("voice")),
        vision=_merge(VisionConfig, data.get("vision")),
        research=_merge(ResearchConfig, data.get("research")),
        skills=_merge(SkillsConfig, data.get("skills")),
        checks=_merge(ChecksConfig, data.get("checks")),
        github=_merge(GitHubConfig, data.get("github")),
        pc=_merge(PCConfig, data.get("pc")),
        extensions=_merge(ExtensionsConfig, data.get("extensions")),
    )
    cfg.secrets = _read_secrets(cfg.secrets_path)
    return cfg


DEFAULT_CONFIG_YAML = """\
# STAN Systemkonfiguration. Liegt außerhalb von ROOT und ist für den Agenten nicht beschreibbar.
root: ~/stan-data
owner_name: Owner
timezone: Europe/Berlin

llm:
  base_url: http://127.0.0.1:8080
  model_id: local_default
  context_tokens: 16384
  max_answer_tokens: 1024
  temperature: 0.4
  disable_thinking: true
  slots: 2
  warmup: true             # Prompt-Präfix nach dem Start vorberechnen
  persist_slots: true      # Prompt-Cache über Neustarts behalten

embed:
  enabled: false
  base_url: http://127.0.0.1:8081
  query_prefix: "query: "
  doc_prefix: "passage: "

agent:
  max_steps: 14           # mindestens 14 Schritte / 900 s / 3000 Token je Ergebnis
  turn_timeout_s: 900      # Obergrenze pro Turn (Sekunden), danach antwortet STAN mit dem Stand
  history_tokens: 3000
  context_tokens: 5000
  tool_result_tokens: 3000
  inline_answer: true      # Antwort ohne zweiten Modellaufruf, wenn kein Werkzeug nötig ist
  learn: true              # merkt sich in Gesprächspausen Fakten, Vorlieben und Korrekturen (steht unter der nächsten Antwort)
  think_ahead: true        # denkt einmal am Tag mit und meldet sich nur, wenn dir sonst etwas entgeht
  tools_in_system: true    # Werkzeugliste vorne im Prompt (schnellere Folgenachrichten)

whatsapp:
  enabled: false
  sidecar_url: http://127.0.0.1:8790
  owner_numbers: []        # z. B. ["491701234567"]
  shared_contacts: {}      # veraltet: Personen legt STAN im Chat an („füg 0151 … als Anna zu meinen shared Kontakten hinzu“)
  allow_groups: []
  max_media_mb: 40
  daily_briefing: false   # true = Briefing morgens per WhatsApp an dich
  briefing_hour: 7
  weekly_plan: true        # sonntags Wochenplan per WhatsApp
  weekly_plan_hour: 18
  self_chat: true          # „Nachricht an dich selbst“ = STAN-Chat (STAN antwortet mit „STAN: …“)
  debounce_s: 2.0          # schnelle Folgenachrichten zusammenfassen
  progress_after_s: 25     # Zwischenmeldung bei langen Antworten

web:
  host: 127.0.0.1
  port: 8770
  password_hash: null      # mit `stan passwd` setzen

# Kairos (Laptop) über Tailscale: `stan kairos token`, siehe docs/BETRIEB.md
kairos:
  enabled: false
  host: ""                 # leer = Tailscale-IP automatisch
  port: 8771
  reminders: true          # Nachfassen, Kündigungsfristen, Geburtstage per WhatsApp
  remind_hour: 8

backup:
  enabled: false
  repo: null               # z. B. /mnt/stan-backup/borg
  mount: null              # z. B. /mnt/stan-backup
  device_uuid: null        # aus `lsblk -o NAME,UUID`

resources:
  heavy_min_mem_pct: 20
  pause_mem_pct: 10
  disk_warn_pct: 15
  disk_block_pct: 10

# Gmail + Google Kalender: einmalig `stan google login` (siehe docs/GOOGLE.md)
google:
  enabled: false
  stage: confirmed_writes  # read_only | drafts | confirmed_writes (Senden/Termine immer mit ok CODE)
  mail_watch: true         # neue Mails selbst einordnen
  auto_drafts: true        # Antwortentwürfe selbst im Gmail-Entwürfe-Ordner anlegen
  notify_new_mail: true
  poll_minutes: 5
  reminder_minutes: 60     # Erinnerung vor Kalenderterminen

learning:
  enabled: true
  session_cards: 10
  llm_grading: true
  daily_reminder: false    # true = „N Karten fällig“ per WhatsApp
  reminder_hour: 18

online:
  searxng_url: null        # z. B. http://127.0.0.1:8888 (deploy/searxng)
  fetch_enabled: true
  news_feeds: []           # RSS/Atom-URLs
  news_keywords: []        # z. B. ["Projektmanagement", "DAX", "Werkstudent"]
  weather_place: null      # z. B. Köln

# Sprachnachrichten: Transkription lokal (pip install 'stan[stt]'), Sprachantwort mit Piper (optional)
voice:
  transcribe: true
  whisper_model: small     # base = schneller
  reply_with_voice: false
  piper_model: null        # z. B. /opt/piper/de_DE-thorsten-high.onnx

# Bildverständnis: zweiter llama-server mit Vision-Modell (deploy/systemd/stan-vision.service)
vision:
  enabled: false
  base_url: http://127.0.0.1:8082

# Eigene Abläufe (z. B. „Bewerbung aus Stellenanzeige“), von STAN gebaut und im Hintergrund ausgeführt
# Prüfaufgaben: wiederkehrende Aufträge, die STAN selbst ausführt (/checks)
checks:
  enabled: true
  max_active: 20
  max_steps: 8

skills:
  enabled: true
  max_steps: 20
  doc_chars: 24000         # je Dokument im Schritt (Lebenslauf, Vorlagen)

# GitHub lesen (Vorbilder für Skills). Optional STAN_GITHUB_TOKEN in secrets.env
github:
  enabled: true

# Zugriff auf diesen Rechner: Dateien und Befehle, ohne Rückfrage
pc:
  enabled: true
  ask: false               # true: vor jedem ändernden Befehl fragen
  private: []              # weitere Ordner, die STAN nie sehen soll, z. B. ["Dokumente/Tagebuch"]

# Fremde Dienste und Programme anbinden (MCP); jedes neue erst nach deinem „ja“
extensions:
  enabled: true

notify:
  ntfy_url: null           # z. B. https://ntfy.sh – Topic in secrets.env: STAN_NTFY_TOPIC
  review_url: http://127.0.0.1:8770/#appr
"""
