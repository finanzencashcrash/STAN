// Reine Entscheidungslogik des Sidecars (ohne Netzwerk) – getrennt, damit sie testbar ist.

export const OUTBOUND_TTL_MS = 20 * 60_000;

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
    m?.documentMessage?.caption || m?.videoMessage?.caption || "";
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

export class OutboundCache {
  constructor(ttl = OUTBOUND_TTL_MS) {
    this.ttl = ttl;
    this.map = new Map();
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
export function classify({ key, text, upsertType, timestampMs, connectedAt, me, outbound, selfPrefix }) {
  const remote = key?.remoteJid || "";
  if (!remote || remote === "status@broadcast" || remote.endsWith("@newsletter") || remote.endsWith("@broadcast")) return null;
  if (upsertType !== "notify" && upsertType !== "append") return null;
  if (upsertType === "append" && timestampMs < connectedAt - 60_000) return null;
  const isGroup = remote.endsWith("@g.us");
  if (!key.fromMe) return { selfChat: false, isGroup };
  if (isGroup || !isSelfChat(me, remote, key.remoteJidAlt)) return null; // an andere geschrieben
  if (outbound.has(key.id)) return null; // Echo der eigenen Antwort
  if (selfPrefix && (text || "").startsWith(selfPrefix.trim())) return null; // zweite Echo-Sicherung
  return { selfChat: true, isGroup: false };
}
