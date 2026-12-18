// STAN WhatsApp-Sidecar
// - verbindet sich per Baileys (WhatsApp Web Multi-Device), QR-Login
// - leitet eingehende Nachrichten (Text, Dokumente, Bilder, Audio) an STAN weiter (POST /internal/whatsapp/inbound)
// - nimmt Sendeaufträge von STAN an (POST /send) – nur über 127.0.0.1 mit Token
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
const seen = new Map(); // message-id -> ts (Dedupe bei Reconnect)

function jidToPhone(jid) {
  if (!jid || !jid.endsWith("@s.whatsapp.net")) return null;
  return jid.split("@")[0].split(":")[0];
}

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

function unwrap(message) {
  let m = message || {};
  for (let i = 0; i < 5; i++) {
    const inner = m.ephemeralMessage?.message || m.viewOnceMessage?.message || m.viewOnceMessageV2?.message ||
      m.documentWithCaptionMessage?.message || m.editedMessage?.message;
    if (!inner) break;
    m = inner;
  }
  return m;
}

function extFor(mime) {
  const map = {
    "application/pdf": ".pdf", "image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp",
    "audio/ogg; codecs=opus": ".ogg", "audio/ogg": ".ogg", "audio/mpeg": ".mp3", "audio/mp4": ".m4a",
    "text/csv": ".csv", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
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
    });
    if (!res.ok) logger.warn({ status: res.status }, "STAN hat Nachricht abgelehnt");
  } catch (err) {
    logger.error({ err: String(err) }, "STAN nicht erreichbar");
  }
}

async function onMessage(msg) {
  if (!msg?.message || msg.key?.fromMe) return;
  const id = msg.key?.id;
  if (id) {
    if (seen.has(id)) return;
    seen.set(id, Date.now());
    if (seen.size > 5000) for (const k of [...seen.keys()].slice(0, 1000)) seen.delete(k);
  }
  const remote = msg.key.remoteJid || "";
  if (remote === "status@broadcast" || remote.endsWith("@newsletter")) return;
  const isGroup = remote.endsWith("@g.us");
  const from = isGroup
    ? await resolvePhone([msg.key.participant, msg.key.participantAlt])
    : await resolvePhone([remote, msg.key.remoteJidAlt, msg.key.senderPn]);
  if (!from) return; // ohne auflösbare Nummer keine Autorisierung möglich
  const m = unwrap(msg.message);
  const text = m.conversation || m.extendedTextMessage?.text || m.imageMessage?.caption ||
    m.documentMessage?.caption || m.videoMessage?.caption || "";
  let media = null;
  const mediaMsg = m.documentMessage || m.imageMessage || m.audioMessage;
  if (mediaMsg) {
    const size = Number(mediaMsg.fileLength || 0);
    if (size && size > MAX_MEDIA) {
      media = { filename: mediaMsg.fileName || "datei", too_large: true };
    } else {
      try {
        const buf = await downloadMediaMessage(msg, "buffer", {}, { logger, reuploadRequest: sock.updateMediaMessage });
        if (buf.length <= MAX_MEDIA) {
          const mime = mediaMsg.mimetype || "";
          const fallback = (m.audioMessage ? "sprachnachricht" : m.imageMessage ? "bild" : "datei") + extFor(mime);
          media = { filename: mediaMsg.fileName || fallback, mimetype: mime, data_b64: buf.toString("base64") };
        }
      } catch (err) {
        logger.warn({ err: String(err) }, "Medien-Download fehlgeschlagen");
      }
    }
  }
  if (!text && !media) return;
  await forward({
    message_id: id, from, reply_jid: remote, chat_id: remote, is_group: isGroup,
    push_name: msg.pushName || null, text, media,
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
    if (type !== "notify") return;
    for (const msg of messages) {
      try {
        await onMessage(msg);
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

function readBody(req) {
  return new Promise((resolve, reject) => {
    let size = 0;
    const chunks = [];
    req.on("data", (c) => {
      size += c.length;
      if (size > 1024 * 1024) {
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
      const r = await sock.sendMessage(toJid(body.to), { text: String(body.text) });
      return send(200, { ok: true, id: r?.key?.id || null });
    }
    if (req.method === "POST" && req.url === "/typing") {
      const body = await readBody(req);
      if (state === "open") await sock.sendPresenceUpdate(body.on ? "composing" : "paused", toJid(body.to));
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
