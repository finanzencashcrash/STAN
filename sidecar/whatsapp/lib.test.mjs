import { test } from "node:test";
import assert from "node:assert/strict";
import { classify, OutboundCache, quotedOf, selfIdsOf, isSelfChat } from "./lib.mjs";

const me = selfIdsOf({ id: "491701234567:12@s.whatsapp.net", lid: "123456789012345:12@lid" });
const base = (key, extra = {}) => ({
  key, text: "hallo", upsertType: "notify", timestampMs: Date.now(), connectedAt: Date.now(),
  me, outbound: new OutboundCache(), selfPrefix: "STAN: ", ...extra,
});

test("selfIdsOf strips device suffix", () => {
  assert.deepEqual(me, { phone: "491701234567", lid: "123456789012345" });
});

test("fromMe im Self-Chat wird angenommen", () => {
  const c = classify(base({ remoteJid: "491701234567@s.whatsapp.net", fromMe: true, id: "A" }));
  assert.deepEqual(c, { selfChat: true, isGroup: false });
});

test("Self-Chat über LID", () => {
  assert.ok(isSelfChat(me, "123456789012345@lid"));
  const c = classify(base({ remoteJid: "123456789012345@lid", fromMe: true, id: "B" }));
  assert.equal(c.selfChat, true);
});

test("fromMe an andere Person wird ignoriert", () => {
  assert.equal(classify(base({ remoteJid: "4915111111111@s.whatsapp.net", fromMe: true, id: "C" })), null);
});

test("fromMe in Gruppe wird ignoriert", () => {
  assert.equal(classify(base({ remoteJid: "1203630@g.us", fromMe: true, id: "C2" })), null);
});

test("Echo eigener Antwort (ID) wird ignoriert", () => {
  const outbound = new OutboundCache();
  outbound.remember("OUT1");
  assert.equal(classify(base({ remoteJid: "491701234567@s.whatsapp.net", fromMe: true, id: "OUT1" }, { outbound })), null);
});

test("Echo mit Präfix wird ignoriert", () => {
  assert.equal(classify(base({ remoteJid: "491701234567@s.whatsapp.net", fromMe: true, id: "D" }, { text: "STAN: erledigt" })), null);
});

test("veraltetes append wird ignoriert, frisches angenommen", () => {
  const now = Date.now();
  const key = { remoteJid: "4915111111111@s.whatsapp.net", fromMe: false, id: "E" };
  assert.equal(classify(base(key, { upsertType: "append", timestampMs: now - 3_600_000, connectedAt: now })), null);
  assert.ok(classify(base(key, { upsertType: "append", timestampMs: now, connectedAt: now })));
});

test("fremde Nachricht und Status", () => {
  assert.deepEqual(classify(base({ remoteJid: "4915111111111@s.whatsapp.net", fromMe: false, id: "F" })),
    { selfChat: false, isGroup: false });
  assert.equal(classify(base({ remoteJid: "status@broadcast", fromMe: false, id: "G" })), null);
});

test("OutboundCache läuft ab", () => {
  const c = new OutboundCache(1000);
  c.remember("X", 0);
  assert.ok(c.has("X", 500));
  assert.ok(!c.has("X", 1500));
});

test("quotedOf liefert zitierten Text", () => {
  const m = { extendedTextMessage: { text: "und das?", contextInfo: { stanzaId: "Q1",
    quotedMessage: { conversation: "Entwurf M3 an Müller" } } } };
  assert.deepEqual(quotedOf(m), { id: "Q1", text: "Entwurf M3 an Müller" });
  assert.equal(quotedOf({ conversation: "x" }), null);
  const doc = { extendedTextMessage: { text: "?", contextInfo: { stanzaId: "Q2", quotedMessage: { documentMessage: { fileName: "a.pdf" } } } } };
  assert.equal(quotedOf(doc).text, "[Datei: a.pdf]");
});
