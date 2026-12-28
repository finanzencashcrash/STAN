// Reine Entscheidungslogik des Sidecars (ohne Netzwerk) – getrennt, damit sie testbar ist.

import { createHash } from "node:crypto";
import fs from "node:fs";
import path from "node:path";

export const OUTBOUND_TTL_MS = 3 * 86_400_000; // so lange kann nach einer Pause noch Nachgereichtes kommen

export function jidToPhone(jid) {
  if (!jid || !jid.endsWith("@s.whatsapp.net")) return null;
  return jid.split("@")[0].split(":")[0];
}

export function unwrap(message) {
  let m = message || {};
  for (let i = 0; i < 5; i++) {
    const inner = m.ephemeralMessage?.message || m.viewOnceMessage?.message || m.viewOnceMessageV2?.message ||
      m.documentWithCaptionMessage?.message || m.editedMessage?.message;
    if (!inner) break;
    m = inner;
  }
  return m;
}

export function textOf(m) {
  return m?.conversation || m?.extendedTextMessage?.text || m?.imageMessage?.caption ||
    m?.documentMessage?.caption || m?.videoMessage?.caption || extraText(m);
}

// Standort, Kontaktkarte, Umfrage: als Text weitergeben statt stillschweigend fallen zu lassen
export function extraText(m) {
  const loc = m?.locationMessage || m?.liveLocationMessage;
  if (loc) {
    const place = [loc.name, loc.address].filter(Boolean).join(", ");
    return `[Standort] ${place ? place + " " : ""}(${loc.degreesLatitude}, ${loc.degreesLongitude})`;
  }
  const cards = m?.contactMessage ? [m.contactMessage] : m?.contactsArrayMessage?.contacts || [];
  if (cards.length) {
    return cards.map((c) => {
      const lines = [...String(c.vcard || "").matchAll(/^(?:item\d+\.)?(TEL|EMAIL|ORG|BDAY|ADR)[^:]*:(.+)$/gim)].map((x) => `${x[1]}: ${x[2].trim()}`);
      return `[Kontakt] ${c.displayName || ""}${lines.length ? "\n" + lines.join("\n") : ""}`;
    }).join("\n");
  }
  const poll = m?.pollCreationMessage || m?.pollCreationMessageV2 || m?.pollCreationMessageV3;
  if (poll) return `[Umfrage] ${poll.name}: ${(poll.options || []).map((o) => o.optionName).join(" / ")}`;
  return "";
}

// Übergibt Nachrichten der Reihe nach an STAN und hebt sie auf, bis er sie angenommen hat. Mit dir liegt jede als Datei auf der Platte: WhatsApp liefert
// eine zugestellte Nachricht nicht noch einmal, ein Neustart des Helfers würde sie sonst verschlucken.
export class Relay {
  constructor(deliver, { wait = 3000, dir = null } = {}) {
    Object.assign(this, { deliver, wait, dir, queue: [], running: false, n: 0 });
    if (!dir) return;
    fs.mkdirSync(dir, { recursive: true, mode: 0o700 });
    for (const name of fs.readdirSync(dir).filter((x) => x.endsWith(".json")).sort()) {
      const file = path.join(dir, name);
      try {
        this.queue.push({ item: JSON.parse(fs.readFileSync(file, "utf8")), file });
      } catch {
        fs.renameSync(file, `${file}.kaputt`);
      }
    }
  }
  keep(item) {
    if (!this.dir) return null;
    const file = path.join(this.dir, `${Date.now()}-${String(this.n++).padStart(6, "0")}.json`);
    try {
      fs.writeFileSync(`${file}.tmp`, JSON.stringify(item), { mode: 0o600 });
      fs.renameSync(`${file}.tmp`, file);
      return file;
    } catch {
      return null; // Platte voll: dann eben nur im Speicher
    }
  }
  push(item) {
    this.queue.push({ item, file: this.keep(item) });
    return this.run();
  }
  async run() {
    if (this.running) return;
    this.running = true;
    let wait = this.wait;
    while (this.queue.length) {
      const { item, file } = this.queue[0];
      if (await this.deliver(item)) {
        this.queue.shift();
        if (file) fs.rmSync(file, { force: true });
        wait = this.wait;
      } else {
        await new Promise((r) => setTimeout(r, wait));
        wait = Math.min(wait * 2, 60_000);
      }
    }
    this.running = false;
  }
}

export function quotedOf(m) {
  const ctx = m?.extendedTextMessage?.contextInfo || m?.imageMessage?.contextInfo || m?.documentMessage?.contextInfo ||
    m?.audioMessage?.contextInfo || m?.videoMessage?.contextInfo;
  if (!ctx || (!ctx.quotedMessage && !ctx.stanzaId)) return null;
  const q = unwrap(ctx.quotedMessage || {});
  let text = textOf(q);
  if (!text && q.documentMessage) text = `[Datei: ${q.documentMessage.fileName || "Dokument"}]`;
  if (!text && q.imageMessage) text = "[Bild]";
  if (!text && q.audioMessage) text = "[Sprachnachricht]";
  return { id: ctx.stanzaId || null, text: text.slice(0, 2000) };
}

export function selfIdsOf(user) {
  const u = user || {};
  return {
    phone: jidToPhone(u.id?.replace(/:\d+@/, "@")),
    lid: u.lid ? u.lid.split(":")[0].split("@")[0] : null,
  };
}

export function isSelfChat(me, remote, remoteAlt) {
  for (const j of [remote, remoteAlt]) {
    if (!j) continue;
    const user = j.split("@")[0].split(":")[0];
    if (j.endsWith("@s.whatsapp.net") && me.phone && user === me.phone) return true;
    if (/@(lid|hosted\.lid)$/.test(j) && me.lid && user === me.lid) return true;
  }
  return false;
}

/** Feste message-id zu einer Sendung, in der Form, die WhatsApp Web selbst vergibt. */
export function messageIdFor(key) {
  return "3EB0" + createHash("sha256").update(String(key)).digest("hex").slice(0, 18).toUpperCase();
}

/** Kennungen, die schon raus sind. Liegt auf der Platte, sonst wäre nach einem Neustart alles vergessen. */
export class SentKeys {
  constructor(file, keep = 2000) {
    this.file = file;
    this.keep = keep;
    try {
      this.keys = new Set(JSON.parse(fs.readFileSync(file, "utf8")));
    } catch {
      this.keys = new Set();
    }
  }
  has(key) {
    return this.keys.has(key);
  }
  add(key) {
    this.keys.add(key);
    if (this.keys.size > this.keep) this.keys = new Set([...this.keys].slice(-Math.floor(this.keep * 0.75)));
    const tmp = `${this.file}.tmp`;
    try {
      fs.writeFileSync(tmp, JSON.stringify([...this.keys]), { mode: 0o600, flush: true });
      fs.renameSync(tmp, this.file);
    } catch {} // Platte voll: Die feste message-id fängt eine Wiederholung trotzdem ab
  }
}

export class OutboundCache {
  constructor(ttl = OUTBOUND_TTL_MS, known = []) {
    this.ttl = ttl;
    this.map = new Map(known);
  }
  remember(id, now = Date.now()) {
    if (!id) return;
    this.map.set(id, now);
    if (this.map.size > 5000) {
      for (const [k, t] of this.map) if (now - t > this.ttl || this.map.size > 4000) this.map.delete(k);
    }
  }
  has(id, now = Date.now()) {
    if (!id || !this.map.has(id)) return false;
    return now - this.map.get(id) < this.ttl;
  }
}

// Entscheidung für eine eingehende Nachricht: null = ignorieren, sonst {selfChat}
export function classify({ key, text, upsertType, timestampMs, connectedAt, since, me, outbound, selfPrefix }) {
  const remote = key?.remoteJid || "";
  if (!remote || remote === "status@broadcast" || remote.endsWith("@newsletter") || remote.endsWith("@broadcast")) return null;
  if (upsertType !== "notify" && upsertType !== "append") return null;
  // „append“ ist Nachgereichtes: alles seit dem letzten Mal online, auch wenn der PC nachts aus war, aber kein alter Verlauf
  if (upsertType === "append" && timestampMs < Math.min(connectedAt - 60_000, since || Infinity)) return null;
  const isGroup = remote.endsWith("@g.us");
  if (!key.fromMe) return { selfChat: false, isGroup };
  if (isGroup || !isSelfChat(me, remote, key.remoteJidAlt)) return null; // an andere geschrieben
  if (outbound.has(key.id)) return null; // Echo der eigenen Antwort
  if (selfPrefix && (text || "").startsWith(selfPrefix.trim())) return null; // zweite Echo-Sicherung
  return { selfChat: true, isGroup: false };
}
