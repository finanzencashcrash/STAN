import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { test } from "node:test";
import assert from "node:assert/strict";
import { classify, extraText, messageIdFor, OutboundCache, quotedOf, Relay, SentKeys, textOf, selfIdsOf, isSelfChat } from "./lib.mjs";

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

test("Relay hält Nachrichten in der Reihenfolge, bis STAN sie annimmt", async () => {
  const got = [];
  let down = 2;
  const r = new Relay(async (x) => (down-- > 0 ? false : (got.push(x), true)), { wait: 1 });
  const first = r.push("a");
  r.push("b");
  await first;
  assert.deepEqual(got, ["a", "b"]);
  assert.equal(r.queue.length, 0);
});

test("Relay: Ein Neustart des Helfers verliert keine Nachricht, eine kaputte Datei hält nichts auf", async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "relay-"));
  const before = new Relay(() => new Promise(() => {}), { dir }); // STAN nimmt nichts an, dann ist der Helfer weg
  before.push({ id: 1 });
  before.push({ id: 2 });
  fs.writeFileSync(path.join(dir, "0-kaputt.json"), "{");
  const got = [];
  const after = new Relay(async (x) => (got.push(x.id), true), { dir });
  await after.run();
  await after.push({ id: 3 });
  assert.deepEqual(got, [1, 2, 3]);
  assert.deepEqual(fs.readdirSync(dir), ["0-kaputt.json.kaputt"]);
  fs.rmSync(dir, { recursive: true });
});

test("Nachholen: was während der Pause kam, aber kein alter Verlauf", () => {
  const now = Date.now(), since = now - 10 * 3_600_000;
  const at = (h, id) => classify(base({ remoteJid: "491701234567@s.whatsapp.net", fromMe: true, id },
    { upsertType: "append", timestampMs: now - h * 3_600_000, connectedAt: now, since }));
  assert.ok(at(8, "nachts"));
  assert.equal(at(30, "alt"), null);
});

test("eigene Antworten werden auch nach einem Neustart erkannt", () => {
  const old = new OutboundCache();
  old.remember("X");
  const again = new OutboundCache(undefined, [...old.map]);
  assert.equal(classify(base({ remoteJid: "491701234567@s.whatsapp.net", fromMe: true, id: "X" }, { outbound: again })), null);
});

test("Standort, Kontakt und Umfrage kommen als Text an", () => {
  assert.match(textOf({ locationMessage: { name: "Hafen", degreesLatitude: 54.3, degreesLongitude: 10.1 } }), /Hafen \(54.3, 10.1\)/);
  assert.match(extraText({ contactMessage: { displayName: "Lena", vcard: "BEGIN:VCARD\nitem1.TEL;waid=49151:+49 151 1\nEND:VCARD" } }), /Lena\nTEL: \+49 151 1/);
  assert.equal(extraText({ pollCreationMessage: { name: "Wann?", options: [{ optionName: "Mo" }, { optionName: "Di" }] } }), "[Umfrage] Wann?: Mo / Di");
  assert.equal(extraText({ conversation: "x" }), "");
});

test("Eine Sendung behält ihre Kennung, und was raus ist, bleibt auch nach einem Neustart gemerkt", () => {
  assert.equal(messageIdFor("p7-1"), messageIdFor("p7-1"));
  assert.notEqual(messageIdFor("p7-1"), messageIdFor("p7-2"));
  assert.match(messageIdFor("p7-1"), /^3EB0[0-9A-F]{18}$/);
  const file = path.join(fs.mkdtempSync(path.join(os.tmpdir(), "keys-")), "sent.json");
  const keys = new SentKeys(file, 4);
  for (const k of ["a", "b", "c", "d", "e"]) keys.add(k);
  const again = new SentKeys(file, 4);
  assert.ok(again.has("e") && !again.has("a"));
  fs.writeFileSync(file, "{kaputt");
  assert.equal(new SentKeys(file).has("e"), false);
});
