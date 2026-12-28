"""Backup mit Borg (Blueprint §20). Feste Argumentlisten, keine Shellstrings.

Schutz: Backupziel muss ein eigener Mount mit der freigegebenen UUID sein (kein Fallback auf das leere
Mountverzeichnis der Hauptplatte). SQLite wird per Backup-API konsistent gesichert. Prune ist NICHT Teil
des automatischen Backups (Löschwirkung) – nur `stan backup prune --dry-run` / explizit.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

from ..util import iso, utcnow


# Alles unter ROOT wird gesichert, außer dem, was sich neu erzeugen lässt. So fehlt auch nichts, was später dazukommt.
SKIP = {"tmp", "staging", "backup"}


class BackupError(Exception):
    pass


def borg_bin() -> str | None:
    """borg im PATH oder (ohne apt installiert) unter ~/.local/bin – der systemd-Dienst hat oft keinen User-PATH."""
    found = shutil.which("borg")
    if found:
        return found
    local = Path.home() / ".local" / "bin" / "borg"
    return str(local) if local.exists() and os.access(local, os.X_OK) else None


def _mount_uuid(mount: str) -> tuple[bool, str | None]:
    """Prüft, ob `mount` ein eigener Mountpunkt ist, und liefert die UUID des Geräts."""
    if not os.path.ismount(mount):
        return False, None
    if not shutil.which("findmnt"):
        return True, None
    r = subprocess.run(["findmnt", "-n", "-o", "UUID", "--target", mount], capture_output=True, text=True, timeout=10)
    return True, (r.stdout.strip() or None)


def check_target(app) -> Path:
    b = app.cfg.backup
    if not b.enabled or not b.repo or not b.mount:
        raise BackupError("Backup nicht konfiguriert (backup.enabled/repo/mount in stan.yaml)")
    is_mount, uuid = _mount_uuid(b.mount)
    if not is_mount:
        raise BackupError(f"{b.mount} ist nicht gemountet – Backup abgebrochen (kein Schreiben auf die Hauptplatte)")
    if b.device_uuid and uuid and uuid.lower() != b.device_uuid.lower():
        raise BackupError(f"falsches Backupmedium (UUID {uuid}, erwartet {b.device_uuid})")
    if b.device_uuid and not uuid:
        raise BackupError("UUID des Backupmediums nicht ermittelbar – Abbruch")
    root_dev = os.stat(app.layout.root).st_dev
    if os.stat(b.mount).st_dev == root_dev:
        raise BackupError("Backupziel liegt auf demselben Gerät wie ROOT")
    repo = Path(b.repo)
    try:
        repo.resolve().relative_to(app.layout.root.resolve())
        raise BackupError("Backup-Repo darf nicht innerhalb von ROOT liegen")
    except ValueError:
        pass
    return repo


def snapshot_databases(app) -> Path:
    target = app.layout.root / "backup" / "db-snapshots"
    target.mkdir(parents=True, exist_ok=True)
    app.db.backup_to(target / "operations.sqlite")
    import sqlite3
    root = app.layout.root
    # jede Datenbank, auch künftige: Eine laufende Datei einfach zu kopieren ergäbe womöglich einen kaputten Stand
    for p in root.rglob("*.sqlite"):
        rel = p.relative_to(root)
        if rel.parts[0] in SKIP or rel.parts[:2] == ("db", "search") or p == app.layout.ops_db:
            continue
        src = sqlite3.connect(p)
        dst = sqlite3.connect(target / ("_".join(rel.parts[1:]) if rel.parts[0] == "db" else "_".join(rel.parts)))
        src.backup(dst)
        dst.close()
        src.close()
    return target


def run_backup(app) -> dict:
    repo = check_target(app)
    borg = borg_bin()
    if not borg:
        raise BackupError("borg nicht installiert (sudo apt install borgbackup oder Einzeldatei nach ~/.local/bin/borg)")
    env = {**os.environ, "BORG_PASSCOMMAND": f"cat {app.cfg.config_path.parent / 'borg.pass'}"}
    if not (app.cfg.config_path.parent / "borg.pass").exists():
        raise BackupError(f"Passphrase-Datei fehlt: {app.cfg.config_path.parent / 'borg.pass'} (chmod 600)")
    if not (repo / "config").exists():
        raise BackupError(f"Borg-Repo nicht initialisiert: borg init --encryption=repokey-blake2 {repo}")
    snapshot_databases(app)
    from ..bootstrap import BACKUP as SPEC
    root = app.layout.root
    paths = sorted(p.name for p in root.iterdir() if p.name not in SKIP | {"db"}) + ["backup/db-snapshots"]
    name = f"stan-{utcnow().strftime('%Y-%m-%dT%H-%M-%S')}"
    cmd = [borg, "create", "--stats", "--compression", "zstd,6", "--exclude-caches"]
    for ex in SPEC["exclude"]:
        cmd += ["--exclude", ex]
    # Einstellungen, Google-Zugang und WhatsApp-Kopplung liegen außerhalb von ROOT; die Passphrase selbst bleibt draußen
    cfg_dir = app.cfg.config_path.parent
    if cfg_dir.exists():
        cmd += ["--exclude", "*/borg.pass"]
        paths = paths + [str(cfg_dir)]
    cmd += [f"{repo}::{name}"] + paths
    r = subprocess.run(cmd, cwd=root, env=env, capture_output=True, text=True, timeout=6 * 3600)
    if r.returncode not in (0, 1) and "already exists" not in r.stderr:  # 1 = Warnung. Schon da: Der eben unterbrochene Anlauf hat es fertig geschrieben
        raise BackupError(f"borg create fehlgeschlagen ({r.returncode}): {r.stderr[-800:]}")
    with app.db.tx() as c:
        c.execute("INSERT INTO meta(key, value) VALUES ('last_backup', ?) ON CONFLICT(key) DO UPDATE SET value=?",
                  (iso(), iso()))
    return {"archive": name, "returncode": r.returncode, "stats": r.stderr[-1500:]}


def restore_test(app, target_dir: str) -> dict:
    """Letztes Archiv in ein LEERES Testziel extrahieren und Manifeste/Originalhashes prüfen."""
    repo = check_target(app)
    t = Path(target_dir)
    if t.exists() and any(t.iterdir()):
        raise BackupError("Testziel ist nicht leer")
    t.mkdir(parents=True, exist_ok=True)
    env = {**os.environ, "BORG_PASSCOMMAND": f"cat {app.cfg.config_path.parent / 'borg.pass'}"}
    borg = borg_bin()
    if not borg:
        raise BackupError("borg nicht installiert")
    last = subprocess.run([borg, "list", "--last", "1", "--short", str(repo)], env=env, capture_output=True,
                          text=True, timeout=600).stdout.strip()
    if not last:
        raise BackupError("kein Archiv vorhanden")
    r = subprocess.run([borg, "extract", f"{repo}::{last}"], cwd=t, env=env, capture_output=True, text=True,
                       timeout=6 * 3600)
    if r.returncode != 0:
        raise BackupError(f"extract fehlgeschlagen: {r.stderr[-500:]}")
    from ..util import read_yaml, sha256_file
    checked = bad = 0
    for mf in (t / "documents" / "manifests").glob("D*.yaml"):
        m = read_yaml(mf, {})
        p = t / m.get("original_path", "")
        checked += 1
        if not p.exists() or sha256_file(p) != m.get("original_sha256"):
            bad += 1
    return {"archive": last, "manifests_checked": checked, "hash_mismatches": bad, "ok": bad == 0}
