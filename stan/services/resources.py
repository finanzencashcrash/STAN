"""Ressourcen-Admission (Blueprint §19): vor schweren Jobs MemAvailable und Plattenplatz prüfen."""

from __future__ import annotations

import os
import shutil


def mem_available_pct() -> float | None:
    try:
        info = {}
        with open("/proc/meminfo") as fh:
            for line in fh:
                k, v = line.split(":", 1)
                info[k] = int(v.strip().split()[0])
        return 100.0 * info["MemAvailable"] / info["MemTotal"]
    except (OSError, KeyError, ValueError):
        return None


def disk_free_pct(path) -> float:
    u = shutil.disk_usage(path)
    return 100.0 * u.free / u.total


class Resources:
    def __init__(self, app):
        self.app = app
        self.cfg = app.cfg.resources

    def snapshot(self) -> dict:
        mem = mem_available_pct()
        disk = disk_free_pct(self.app.layout.root)
        load = os.getloadavg()[0] if hasattr(os, "getloadavg") else None
        return {"mem_available_pct": round(mem, 1) if mem is not None else None, "disk_free_pct": round(disk, 1),
                "load1": round(load, 2) if load is not None else None, "cpus": os.cpu_count()}

    def admit_heavy(self) -> tuple[bool, str]:
        s = self.snapshot()
        if s["mem_available_pct"] is not None and s["mem_available_pct"] < self.cfg.heavy_min_mem_pct:
            return False, f"nur {s['mem_available_pct']} % RAM frei (< {self.cfg.heavy_min_mem_pct} %)"
        if s["disk_free_pct"] < self.cfg.disk_block_pct:
            return False, f"nur {s['disk_free_pct']} % Platte frei"
        return True, "ok"

    def background_paused(self) -> bool:
        m = mem_available_pct()
        return m is not None and m < self.cfg.pause_mem_pct

    def warnings(self) -> list[str]:
        s = self.snapshot()
        w = []
        if s["mem_available_pct"] is not None and s["mem_available_pct"] < self.cfg.heavy_min_mem_pct:
            w.append(f"RAM knapp: {s['mem_available_pct']} % verfügbar")
        if s["disk_free_pct"] < self.cfg.disk_warn_pct:
            w.append(f"Platte knapp: {s['disk_free_pct']} % frei")
        return w
