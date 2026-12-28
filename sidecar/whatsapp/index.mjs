// STAN WhatsApp-Sidecar
// - verbindet sich per Baileys (WhatsApp Web Multi-Device), QR-Login
// - leitet eingehende Nachrichten (Text, Dokumente, Bilder, Audio) an STAN weiter (POST /internal/whatsapp/inbound)
// - nimmt Sendeaufträge von STAN an (POST /send) – nur über 127.0.0.1 mit Token
// - Self-Chat („Nachricht an dich selbst“) wie bei OpenClaw: eigene Nachrichten im eigenen Chat sind Eingaben,
//   STANs eigene Antworten werden über gemerkte Nachrichten-IDs (20 Min.) und das Präfix „STAN:“ erkannt.
//   Was du vom Handy an andere schreibst, wird nie verarbeitet.
// Keine Logik, kein Gedächtnis, keine Entscheidungen: das macht STAN.

import http from "node:http";
import fs from "node:fs";
import path from "node:path";
import os from "node:os";
import makeWASocket, {
  Browsers,
  DisconnectReason,
  downloadMediaMessage,
  fetchLatestBaileysVersion,
  useMultiFileAuthState,
} from "baileys";
import pino from "pino";
import QRCode from "qrcode";
import { OutboundCache, Relay, SentKeys, classify, isSelfChat as isSelfChatFor, jidToPhone, messageIdFor, quotedOf, selfIdsOf, textOf, unwrap } from "./lib.mjs";

const HOST = "127.0.0.1";
const PORT = Number(process.env.STAN_WA_PORT || 8790);
const STAN_URL = process.env.STAN_URL || "http://127.0.0.1:8770";
const TOKEN = process.env.STAN_SIDECAR_TOKEN || "";
const AUTH_DIR = process.env.STAN_WA_AUTH_DIR || path.join(os.homedir(), ".config", "stan", "whatsapp-auth");
const MAX_MEDIA = Number(process.env.STAN_WA_MAX_MEDIA_MB || 40) * 1024 * 1024;

if (!TOKEN || TOKEN.length < 24) {
  console.error("STAN_SIDECAR_TOKEN fehlt oder ist zu kurz (siehe ~/.config/stan/secrets.env)");
  process.exit(2);
}
fs.mkdirSync(AUTH_DIR, { recursive: true, mode: 0o700 });

const logger = pino({ level: process.env.STAN_WA_LOG || "warn" });
let sock = null;
let state = "starting";
let lastQr = null;
let retry = 0;
let connectedAt = 0;
// Wann der Sidecar zuletzt online war und alles an STAN übergeben hatte: Ab da wird nach einem Neustart nachgeholt (höchstens 3 Tage)
const LAST_FILE = path.join(AUTH_DIR, "..", "whatsapp-last.json");
let since = null;
let sent = [];
try {
  const last = JSON.parse(fs.readFileSync(LAST_FILE, "utf8"));
  since = Math.max(last.ts, Date.now() - 3 * 86_400_000) - 60_000;
  sent = last.sent || [];
} catch {}
const outbound = new OutboundCache(undefined, sent); // eigene gesendete message-ids (Echo-Schutz im Self-Chat), auch nach einem Neustart
let lastTs = since || 0;
function remember(ts) {
  lastTs = ts;
  const tmp = `${LAST_FILE}.tmp`;
  fs.writeFileSync(tmp, JSON.stringify({ ts, sent: [...outbound.map].slice(-500) }), { mode: 0o600 });
  fs.renameSync(tmp, LAST_FILE);
}
const KEYS_FILE = path.join(AUTH_DIR, "..", "whatsapp-sent.json");
const sentKeys = new SentKeys(KEYS_FILE); // was schon raus ist, auch nach einem Stromausfall
const seen = new Map(); // message-id -> ts (Dedupe bei Reconnect)
const SELF_PREFIX = process.env.STAN_WA_SELF_PREFIX ?? "STAN: ";
const selfIds = () => selfIdsOf(sock?.user);
const isSelfChat = (remote, alt) => isSelfChatFor(selfIds(), remote, alt);
async function resolvePhone(candidates) {
  for (const c of candidates) {
    const p = jidToPhone(c);
    if (p) return p;
  }
  for (const c of candidates) {
    if (c && /@(lid|hosted\.lid)$/.test(c)) {
      try {
        const pn = await sock?.signalRepository?.lidMapping?.getPNForLID?.(c);
        const p = jidToPhone(pn);
        if (p) return p;
      } catch {}
    }
  }
  return null;
}

function extFor(mime) {
  const map = {
    "application/pdf": ".pdf", "image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp",
    "audio/ogg; codecs=opus": ".ogg", "audio/ogg": ".ogg", "audio/mpeg": ".mp3", "audio/mp4": ".m4a",
    "video/mp4": ".mp4", "text/csv": ".csv", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
  };
  return map[mime] || "";
}

async function forward(payload) {
  try {
    const res = await fetch(`${STAN_URL}/internal/whatsapp/inbound`, {
      method: "POST",
      headers: { "content-type": "application/json", "x-stan-token": TOKEN },
      body: JSON.stringify(payload),
      signal: AbortSignal.timeout(120_000),
    });
    if (!res.ok) logger.warn({ status: res.status }, "STAN hat Nachricht abgelehnt");
    return res.ok || (res.status >= 400 && res.status < 500 && res.status !== 401); // 401/5xx: STAN ist noch nicht so weit
  } catch (err) {
    logger.warn({ err: String(err) }, "STAN nicht erreichbar, neuer Versuch folgt");
    return false;
  }
}
// Vorab ohne Inhalt der Anhänge fragen, ob eine fremde Nachricht STAN überhaupt gilt. Was nicht für ihn ist, wird weder geladen noch als gelesen markiert
async function concerns(probe) {
  try {
    const res = await fetch(`${STAN_URL}/internal/whatsapp/inbound`, {
      method: "POST",
      headers: { "content-type": "application/json", "x-stan-token": TOKEN },
      body: JSON.stringify({ ...probe, probe: true }),
      signal: AbortSignal.timeout(10_000),
    });
    return res.ok ? (await res.json()).accepted === true : null;
  } catch {
    return null; // STAN ist gerade weg: aufheben, er entscheidet später
  }
}
const relay = new Relay(forward, { dir: path.join(AUTH_DIR, "..", "whatsapp-eingang") });
relay.run(); // was vor einem Neustart liegen blieb
setInterval(() => {
  if (state !== "open" || relay.queue.length) return;
  since = null; // das Nachholen ist durch
  remember(Date.now());
}, 60_000).unref();

async function onMessage(msg, upsertType) {
  if (!msg?.message) return;
  const id = msg.key?.id;
  const remote = msg.key?.remoteJid || "";
  const m0 = unwrap(msg.message);
  const ts = Number(msg.messageTimestamp?.low ?? msg.messageTimestamp ?? 0) * 1000;
  const c = classify({ key: msg.key, text: textOf(m0), upsertType, timestampMs: ts, connectedAt, since, me: selfIds(),
                       outbound, selfPrefix: SELF_PREFIX });
  if (!c) return;
  const { selfChat, isGroup } = c;
  if (id) {
    if (seen.has(id)) return;
    seen.set(id, Date.now());
    if (seen.size > 5000) for (const k of [...seen.keys()].slice(0, 1000)) seen.delete(k);
  }
  const from = selfChat ? selfIds().phone
    : isGroup
      ? await resolvePhone([msg.key.participant, msg.key.participantAlt])
      : await resolvePhone([remote, msg.key.remoteJidAlt, msg.key.senderPn]);
  if (!from) return; // ohne auflösbare Nummer keine Autorisierung möglich
  const m = m0;
  const text = textOf(m);
  const mine = selfChat || await concerns({ from, text, quoted: quotedOf(m), is_group: isGroup, chat_id: remote });
  if (mine === false) return;
  let media = null;
  const mediaMsg = m.documentMessage || m.imageMessage || m.audioMessage || m.videoMessage;
  if (mediaMsg) {
    const size = Number(mediaMsg.fileLength || 0);
    if (size && size > MAX_MEDIA) {
      media = { filename: mediaMsg.fileName || "datei", too_large: true };
    } else {
      try {
        const buf = await downloadMediaMessage(msg, "buffer", {}, { logger, reuploadRequest: sock.updateMediaMessage });
        if (buf.length > MAX_MEDIA) {
          media = { filename: mediaMsg.fileName || "datei", too_large: true };
        } else {
          const mime = mediaMsg.mimetype || "";
          const fallback = (m.audioMessage ? "sprachnachricht" : m.imageMessage ? "bild" : m.videoMessage ? "video" : "datei") + extFor(mime);
          media = { filename: mediaMsg.fileName || fallback, mimetype: mime, data_b64: buf.toString("base64"),
                    voice: Boolean(m.audioMessage?.ptt), image: Boolean(m.imageMessage) };
        }
      } catch (err) {
        logger.warn({ err: String(err) }, "Medien-Download fehlgeschlagen");
        media = { filename: mediaMsg.fileName || "Der Anhang", failed: true };
      }
    }
  }
  if (!text && !media) return;
  // Lesebestätigung nur für das, was wirklich an STAN ging
  if (mine === true && !selfChat && !isGroup && id) sock.readMessages([msg.key]).catch(() => {});
  relay.push({
    message_id: id, from, reply_jid: remote, chat_id: remote, is_group: isGroup, self_chat: selfChat,
    push_name: msg.pushName || null, text, media, quoted: quotedOf(m),
  });
}

async function connect() {
  const { state: auth, saveCreds } = await useMultiFileAuthState(AUTH_DIR);
  let version;
  try {
    ({ version } = await fetchLatestBaileysVersion());
  } catch {}
  sock = makeWASocket({
    auth, version, logger, printQRInTerminal: false, browser: Browsers.ubuntu("STAN"),
    markOnlineOnConnect: false, syncFullHistory: false,
  });
  sock.ev.on("creds.update", saveCreds);
  sock.ev.on("connection.update", async (u) => {
    if (u.qr) {
      lastQr = u.qr;
      state = "qr";
      try {
        console.log(await QRCode.toString(u.qr, { type: "terminal", small: true }));
      } catch {}
      console.log("QR scannen: WhatsApp > Verknüpfte Geräte > Gerät hinzufügen (oder im STAN-Webinterface)");
    }
    if (u.connection === "open") {
      state = "open";
      connectedAt = Date.now();
      lastQr = null;
      retry = 0;
      console.log("WhatsApp verbunden");
    }
    if (u.connection === "close") {
      const code = u.lastDisconnect?.error?.output?.statusCode;
      if (code === DisconnectReason.loggedOut) {
        state = "logged_out";
        console.error("Abgemeldet. Auth-Ordner löschen und neu koppeln:", AUTH_DIR);
        return;
      }
      state = "reconnecting";
      retry = Math.min(retry + 1, 8);
      const delay = Math.min(60000, 1000 * 2 ** retry);
      setTimeout(() => connect().catch((e) => logger.error(String(e))), delay);
    }
  });
  sock.ev.on("messages.upsert", async ({ messages, type }) => {
    if (type !== "notify" && type !== "append") return;
    for (const msg of messages) {
      try {
        await onMessage(msg, type);
      } catch (err) {
        logger.error({ err: String(err) }, "Nachricht konnte nicht verarbeitet werden");
      }
    }
  });
}

function toJid(to) {
  if (String(to).includes("@")) return String(to);
  const digits = String(to).replace(/\D/g, "");
  if (digits.length < 6) throw new Error("ungültige Nummer");
  return `${digits}@s.whatsapp.net`;
}

function isSelfTarget(jid) {
  return isSelfChat(jid, null);
}

async function sendTracked(jid, content, key) {
  if (key && sentKeys.has(key)) return { key: { id: messageIdFor(key) } }; // kam schon an, nur die Bestätigung nicht
  // Dieselbe Sendung hat immer dieselbe message-id: Fällt der Strom genau zwischen Senden und Merken aus, verwirft WhatsApp beim Empfänger die zweite
  const r = await sock.sendMessage(jid, content, key ? { messageId: messageIdFor(key) } : {});
  outbound.remember(r?.key?.id);
  if (lastTs) remember(lastTs);
  if (key) sentKeys.add(key);
  return r;
}

function readBody(req) {
  return new Promise((resolve, reject) => {
    let size = 0;
    const chunks = [];
    req.on("data", (c) => {
      size += c.length;
      if (size > 1.4 * MAX_MEDIA + 1024 * 1024) { // base64 braucht ein Drittel mehr
        reject(new Error("zu groß"));
        req.destroy();
      } else chunks.push(c);
    });
    req.on("end", () => {
      try {
        resolve(chunks.length ? JSON.parse(Buffer.concat(chunks).toString("utf8")) : {});
      } catch (e) {
        reject(e);
      }
    });
  });
}

const server = http.createServer(async (req, res) => {
  const send = (code, obj) => {
    res.writeHead(code, { "content-type": "application/json" });
    res.end(JSON.stringify(obj));
  };
  if (req.headers["x-stan-token"] !== TOKEN) return send(401, { error: "unauthorized" });
  try {
    if (req.method === "GET" && req.url === "/status") return send(200, { state });
    if (req.method === "GET" && req.url === "/qr") {
      if (!lastQr) return send(200, { state, qr: null });
      return send(200, { state, qr: await QRCode.toDataURL(lastQr) });
    }
    if (req.method === "POST" && req.url === "/send") {
      if (state !== "open") return send(503, { error: `nicht verbunden (${state})` });
      const body = await readBody(req);
      if (!body.text) return send(400, { error: "text fehlt" });
      const jid = toJid(body.to);
      const text = isSelfTarget(jid) && SELF_PREFIX ? SELF_PREFIX + String(body.text) : String(body.text);
      const r = await sendTracked(jid, { text }, body.key);
      return send(200, { ok: true, id: r?.key?.id || null });
    }
    if (req.method === "POST" && req.url === "/send_voice") {
      if (state !== "open") return send(503, { error: `nicht verbunden (${state})` });
      const body = await readBody(req);
      if (!body.ogg_b64) return send(400, { error: "ogg_b64 fehlt" });
      const r = await sendTracked(toJid(body.to), {
        audio: Buffer.from(body.ogg_b64, "base64"), ptt: true, mimetype: "audio/ogg; codecs=opus" });
      return send(200, { ok: true, id: r?.key?.id || null });
    }
    if (req.method === "POST" && req.url === "/send_media") {
      // Bild inline (image/*) oder als Dokument (z. B. PDF des Lebensplans)
      if (state !== "open") return send(503, { error: `nicht verbunden (${state})` });
      const body = await readBody(req);
      if (!body.b64 || !body.mimetype) return send(400, { error: "b64/mimetype fehlt" });
      const jid = toJid(body.to);
      const buf = Buffer.from(body.b64, "base64");
      const cap = body.caption ? (isSelfTarget(jid) && SELF_PREFIX ? SELF_PREFIX + body.caption : body.caption) : undefined;
      const content = String(body.mimetype).startsWith("image/")
        ? { image: buf, mimetype: body.mimetype, caption: cap }
        : { document: buf, mimetype: body.mimetype, fileName: body.filename || "datei", caption: cap };
      const r = await sendTracked(jid, content, body.key);
      return send(200, { ok: true, id: r?.key?.id || null });
    }
    if (req.method === "GET" && req.url === "/self") return send(200, { state, ...selfIds() });
    if (req.method === "POST" && req.url === "/typing") {
      const body = await readBody(req);
      const jid = toJid(body.to);
      if (state === "open" && !isSelfTarget(jid)) await sock.sendPresenceUpdate(body.on ? "composing" : "paused", jid);
      return send(200, { ok: true });
    }
    send(404, { error: "not found" });
  } catch (err) {
    send(500, { error: String(err?.message || err) });
  }
});

server.listen(PORT, HOST, () => console.log(`STAN WhatsApp-Sidecar auf http://${HOST}:${PORT}`));
connect().catch((e) => {
  console.error(e);
  process.exit(1);
});
