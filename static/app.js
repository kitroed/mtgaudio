"use strict";

const SCRYFALL = "https://api.scryfall.com";
const UUID_ANY = /[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/i;
const UUID_EXACT = new RegExp(`^${UUID_ANY.source}$`, "i");
const AUDIO_EXTS = ["mp3", "m4a", "mp4", "ogg", "opus", "webm", "wav", "flac"];

const $ = (id) => document.getElementById(id);
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

let current = null;          // Scryfall card object being shown
let printingStatus = null;   // our server's status for that printing
let printCount = null;       // how many printings the card has, once loadPrints knows
let oracleStatus = {};       // oracle_id -> status, for the shared readings
let savedNotes = "";         // last saved notes, for unsaved-changes tracking
let recording = null;        // { rec, slotId } while the mic is live
let passwordRequired = true; // from /api/config; assume locked until we know
let writeToken = localStorage.getItem("writeToken");
const cardCache = new Map();     // scryfall id -> card
const oracleCache = new Map();   // oracle id -> a card with that Oracle identity
const drafts = new Map();        // edited scripts for printing-specific readings
const flavorKeys = new Map();    // flavor text -> "flavor-<hash>", the shared reading's key
let flavorCounts = new Map();    // flavor key -> how many of the card's printings have that text
const printedCache = new Map();  // English card id -> printed wording per face (MTGJSON), or null
const openOverrides = new Set(); // "<card id>:<face>" where the user asked to add one

// --- what gets read ------------------------------------------------------------------

function faces(card) {
  return card.card_faces?.length ? card.card_faces : [card];
}

// Card text: name, cost, type line, rules text, and stats. With printed=true, uses
// the printed wording when Scryfall has it (it only does for non-English printings).
function textScript(face, printed) {
  const pick = (p, o) => (printed ? face[p] ?? face[o] : face[o]);
  const lines = [pick("printed_name", "name")];
  if (face.mana_cost) lines.push(face.mana_cost);
  const type = pick("printed_type_line", "type_line");
  if (type) lines.push(type);
  const body = pick("printed_text", "oracle_text");
  if (body) lines.push(body);
  if (face.power != null) lines.push(`${face.power}/${face.toughness}`);
  if (face.loyalty != null) lines.push(`Loyalty: ${face.loyalty}`);
  if (face.defense != null) lines.push(`Defense: ${face.defense}`);
  return lines.join("\n");
}

// MTGJSON's printed wording ({text, type}) for face i of an English printing, if loaded.
function printedWording(card, i) {
  return printedCache.get(card.id)?.[i] ?? null;
}

// The script for a printing's own reading: Scryfall's printed text for non-English
// printings, MTGJSON's for English ones, or the Oracle text as a starting point.
function printingScript(card, face, i) {
  if (card.lang !== "en") return textScript(face, true);
  const p = printedWording(card, i);
  if (!p?.text) return textScript(face, false);
  return textScript({ ...face, printed_type_line: p.type, printed_text: p.text }, true);
}

// Oracle's 2024 update changed self-references ("Acrobatic Cheerleader") to "this
// creature" and the like, so most older cards' printed wording differs only there.
const SELF_REF = /\bthis (?:creature|artifact|enchantment|land|planeswalker|battle|permanent|spell|card|Aura|Equipment|Vehicle|Saga|Class|Case|Room|token)\b/gi;

function withoutSelfRefs(script, face) {
  return script.replace(SELF_REF, "~").split(face.name).join("~");
}

// Whether an English printing's printed wording really differs from the current
// Oracle text (ignoring self-references, which every reading can pass over).
function wordingDiffers(card, face, i) {
  return card.lang === "en" && !!printedWording(card, i)?.text
    && !sameText(withoutSelfRefs(printingScript(card, face, i), face), withoutSelfRefs(textScript(face, false), face));
}

function flavorScript(face, card, i) {
  return face.flavor_text ?? (i === 0 ? card.flavor_text : null) ?? "";
}

// Shared flavor readings are keyed by a hash of the text, so every printing with
// the same flavor text finds the same reading. Mirrors flavor_key() in app.py
// (same normalization, same hash); change both together.
async function flavorKey(text) {
  if (!flavorKeys.has(text)) {
    const norm = text.normalize("NFC")
      .replace(/[\u2014\u2013]/g, "-")
      .replace(/[\u201c\u201d]/g, '"')
      .replace(/[\u2018\u2019]/g, "'")
      .replace(/[ \t\r\n\u00a0]+/g, " ")
      .replace(/^ | $/g, "");
    const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(norm));
    const hex = [...new Uint8Array(digest)].map((b) => b.toString(16).padStart(2, "0")).join("");
    flavorKeys.set(text, `flavor-${hex.slice(0, 12)}`);
  }
  return flavorKeys.get(text);
}

// Hashing is async, so the keys are worked out before rendering, which is sync.
function prepareFlavorKeys(cards) {
  return Promise.all(cards.flatMap((card) =>
    faces(card).map((face, i) => flavorScript(face, card, i)).filter(Boolean).map(flavorKey)));
}

// Where face i's shared flavor reading lives: the card's Oracle folder, under the
// hash of its flavor text. Call prepareFlavorKeys first.
function flavorRef(card, face, i) {
  const text = flavorScript(face, card, i);
  const o = oracleRef(card, face, i);
  return text && o && flavorKeys.has(text) ? { oid: o.oid, key: flavorKeys.get(text) } : null;
}

// Where face i's shared reading lives. Usually (card.oracle_id, "<i>-text"); but on
// reversible cards each face is its own Oracle card, with its own oracle_id.
function oracleRef(card, face, i) {
  if (face !== card && face.oracle_id && face.oracle_id !== card.oracle_id) {
    return { oid: face.oracle_id, key: "0-text" };
  }
  return card.oracle_id ? { oid: card.oracle_id, key: `${i}-text` } : null;
}

function oracleIds(card) {
  return [...new Set(faces(card).map((f, i) => oracleRef(card, f, i)?.oid).filter(Boolean))];
}

// How many of a printing's readings are covered. Card text counts as covered by the
// shared Oracle reading only for English printings; other languages need their own.
function coverage(card, st) {
  const ps = st.printings[card.id]?.readings ?? {};
  let need = 0;
  let have = 0;
  faces(card).forEach((face, i) => {
    const o = oracleRef(card, face, i);
    need++;
    if (ps[`${i}-text`] || (card.lang === "en" && o && st.oracle[o.oid]?.readings[o.key])) have++;
    if (flavorScript(face, card, i)) {
      const f = flavorRef(card, face, i);
      need++;
      if (ps[`${i}-flavor`] || (f && st.oracle[f.oid]?.readings[f.key])) have++;
    }
  });
  return { need, have };
}

// --- small utilities -------------------------------------------------------------------

function el(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(props)) {
    if (v == null || v === false) continue;
    if (k === "class") node.className = v;
    else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
    else node.setAttribute(k, v === true ? "" : v);
  }
  node.append(...children.filter((c) => c != null && c !== false));
  return node;
}

// Compare scripts ignoring line-ending style (form uploads turn \n into \r\n).
function sameText(a, b) {
  const norm = (s) => s.replace(/\r\n?/g, "\n");
  return norm(a) === norm(b);
}

function say(text, isError = false) {
  $("msg").textContent = text;
  $("msg").classList.toggle("error", isError);
}

function guard(fn) {
  return (...args) => Promise.resolve().then(() => fn(...args)).catch((e) => say(e.message, true));
}

async function scryfall(pathOrUrl, init = {}) {
  const url = pathOrUrl.startsWith("http") ? pathOrUrl : SCRYFALL + pathOrUrl;
  const r = await fetch(url, { ...init, headers: { Accept: "application/json", ...init.headers } });
  const body = await r.json().catch(() => ({}));
  if (!r.ok || body.object === "error") throw new Error(body.details || `Scryfall returned ${r.status}`);
  return body;
}

// --- editing password ------------------------------------------------------------------

function canEdit() {
  return !passwordRequired || !!writeToken;
}

function authHeaders(extra = {}) {
  return writeToken ? { ...extra, Authorization: `Bearer ${writeToken}` } : extra;
}

function applyLock() {
  document.body.classList.toggle("locked", !canEdit());
  document.body.classList.toggle("open", !passwordRequired);
  if (current && printingStatus) renderFaces();
}

function lock() {
  writeToken = null;
  localStorage.removeItem("writeToken");
  applyLock();
}

async function unlock(password) {
  const r = await fetch("/api/auth", { headers: { Authorization: `Bearer ${password}` } });
  if (!r.ok) throw new Error("Wrong password.");
  writeToken = password;
  localStorage.setItem("writeToken", password);
  applyLock();
  if (current) await loadNotes();
}

async function api(path, init = {}) {
  const r = await fetch(path, { ...init, headers: authHeaders(init.headers) });
  if (r.status === 401) {
    lock();
    throw new Error("The write password is missing or has changed. Unlock editing and try again.");
  }
  const isJson = (r.headers.get("content-type") || "").includes("json");
  const body = isJson ? await r.json() : await r.text();
  if (!r.ok) throw new Error((isJson && body.error) || `HTTP ${r.status}`);
  return body;
}

function lookup(ids, oracle_ids) {
  return api("/api/lookup", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ ids, oracle_ids }),
  });
}

function remember(card) {
  cardCache.set(card.id, card);
  if (card.oracle_id && !oracleCache.has(card.oracle_id)) oracleCache.set(card.oracle_id, card);
  for (const f of card.card_faces ?? []) {
    if (f.oracle_id && !oracleCache.has(f.oracle_id)) oracleCache.set(f.oracle_id, card);
  }
  return card;
}

function cardImage(card, size = "normal") {
  return card.image_uris?.[size] ?? card.card_faces?.[0]?.image_uris?.[size] ?? "";
}

function displayName(card) {
  const printed = card.printed_name ?? card.card_faces?.map((f) => f.printed_name).filter(Boolean).join(" // ");
  return printed && card.lang !== "en" ? `${printed} (${card.name})` : card.name;
}

function readingCountBadge(n, notes) {
  return el("span", { class: "badges" },
    n ? el("span", { class: "badge", title: `${n} reading${n > 1 ? "s" : ""}` }, `🎧 ${n}`) : null,
    notes ? el("span", { class: "badge", title: "Has notes" }, "📝") : null,
  );
}

// --- parsing what the user typed -------------------------------------------------------

function parseQuery(raw) {
  const q = raw.trim();
  if (!q) return null;

  let url = null;
  try { url = new URL(q); } catch { /* not a URL */ }
  if (url) {
    // api.scryfall.com/cards/<id>, cards.scryfall.io image URLs, etc.
    const id = q.match(UUID_ANY);
    if (id) return { id: id[0].toLowerCase() };
    // scryfall.com/card/<set>/<number>/<slug>  or  /card/<set>/<number>/<lang>/<slug>
    const segs = url.pathname.split("/").filter(Boolean).map(decodeURIComponent);
    if (url.hostname.endsWith("scryfall.com") && segs[0] === "card" && segs.length >= 3) {
      return { set: segs[1], number: segs[2], lang: segs.length >= 5 ? segs[3] : null };
    }
    throw new Error("Couldn't find a card printing in that URL.");
  }

  if (UUID_EXACT.test(q)) return { id: q.toLowerCase() };

  // "dom 1", "dom/1", "plst XLN-123", "war 1★ ja". The number must contain a digit,
  // so two-word names like "Black Lotus" fall through to a name search.
  const m = q.match(/^([a-z0-9]{2,6})\s*[\s/#:]\s*(\S*\d\S*)(?:\s+([a-z]{2,3}))?$/i);
  if (m) return { set: m[1].toLowerCase(), number: m[2], lang: m[3]?.toLowerCase() ?? null };

  return { name: q };
}

async function resolve(q) {
  if (q.id) return scryfall(`/cards/${q.id}`);
  if (q.set) {
    let path = `/cards/${encodeURIComponent(q.set)}/${encodeURIComponent(q.number)}`;
    if (q.lang) path += `/${encodeURIComponent(q.lang)}`;
    return scryfall(path);
  }
  return scryfall(`/cards/named?fuzzy=${encodeURIComponent(q.name)}`);
}

// --- showing a printing ----------------------------------------------------------------

function notesDirty() {
  return current && $("notes").value !== savedNotes;
}

async function show(card) {
  if (current && card.id !== current.id) {
    if (recording) {
      say("Stop the current recording first.", true);
      return;
    }
    if (notesDirty() && !confirm("Discard unsaved notes?")) return;
  }
  current = remember(card);
  printingStatus = null;
  printCount = null;
  flavorCounts = new Map();

  $("card").hidden = false;
  $("img").src = cardImage(card);
  $("img").alt = card.name;
  $("img-link").href = card.scryfall_uri;
  $("name").textContent = displayName(card);
  $("meta").textContent =
    `${card.set_name} (${card.set.toUpperCase()}) · #${card.collector_number} · ${card.lang} · ${card.rarity}`;
  $("sid").textContent = card.id;
  $("sf").href = card.scryfall_uri;
  $("faces").replaceChildren();
  history.replaceState(null, "", `#${card.id}`);

  await Promise.all([refreshStatus(), loadNotes(), loadPrints(card), loadPrinted(card)]);
}

// Printed wording for English printings comes from MTGJSON, via our server. It's
// optional: without it, the printing's own script starts from the Oracle text.
async function loadPrinted(card) {
  if (card.lang !== "en" || printedCache.has(card.id)) return;
  let faces = null;
  try {
    const r = await fetch(`/api/printing/${card.id}/printed?set=${encodeURIComponent(card.set)}`);
    if (r.ok) faces = (await r.json()).faces;
  } catch {
    // network trouble: carry on without it
  }
  printedCache.set(card.id, faces);
  if (current?.id === card.id && printingStatus) renderFaces();
}

async function refreshStatus() {
  const card = current;
  const [st] = await Promise.all([lookup([card.id], oracleIds(card)), prepareFlavorKeys([card])]);
  if (current?.id !== card.id) return;
  printingStatus = st.printings[card.id];
  oracleStatus = st.oracle;
  renderFaces();
}

function renderFaces() {
  const card = current;
  const fs = faces(card);
  $("faces").replaceChildren(...fs.map((face, i) => el("section", { class: "face" },
    el("h3", {}, fs.length > 1 ? `Face ${i + 1}: ${face.printed_name ?? face.name}` : "Readings"),
    renderCardText(card, face, i),
    renderFlavor(card, face, i),
  )));
}

function renderCardText(card, face, i) {
  const oref = oracleRef(card, face, i);
  const shared = oref && oracleStatus[oref.oid]?.readings[oref.key];
  const ownKey = `${i}-text`;
  const own = printingStatus.readings[ownKey];
  const fromScryfall = face.printed_text != null;  // non-English printings only
  const differs = wordingDiffers(card, face, i);   // English, via MTGJSON
  const showOwn = own || fromScryfall || differs || !oref || (canEdit() && openOverrides.has(`${card.id}:${i}`));
  // Why the shared (English Oracle) slot is the wrong place to read this printing's card.
  const mismatch = card.lang !== "en"
    ? `This printing isn't in English (${card.lang}).`
    : differs ? "This printing's wording differs from Oracle." : null;

  let inUse = null;
  if (own) inUse = "this printing's own reading";
  else if (shared) inUse = card.lang === "en"
    ? "the shared Oracle reading"
    : "the shared English Oracle reading until one is recorded in this printing's language";

  return el("div", { class: "block" },
    el("div", { class: "block-head" },
      el("h4", {}, "Card text"),
      own || shared ? playLink(card, ownKey) : null,
      el("span", { class: own || (shared && card.lang === "en") ? "pill on" : "pill" },
        own || (shared && card.lang === "en") ? "Covered" : "Needs a reading"),
    ),
    inUse ? el("p", { class: "caption muted" }, `This printing plays ${inUse}.`) : null,
    oref ? renderSlot({
      scope: "oracle",
      id: oref.oid,
      key: oref.key,
      label: "Shared by all printings",
      sub: `Current Oracle wording · plays for ${sharedAudience()} unless a printing has its own reading`,
      text: textScript(face, false),
      reading: shared,
      checkStale: true,
      note: mismatch && `${mismatch} Read the Oracle text here, and the printed card under “This printing only”.`,
      caution: mismatch && `${mismatch}\n\nThis records the shared Oracle reading, which plays for every printing. To record the printed card, use “This printing only” instead.\n\nRecord the shared reading?`,
    }) : null,
    showOwn ? renderSlot({
      scope: "printing",
      id: card.id,
      key: ownKey,
      label: "This printing only",
      sub: [
        `${card.set_name} #${card.collector_number}${card.lang !== "en" ? ` (${card.lang})` : ""}`,
        fromScryfall ? "printed wording from Scryfall"
          : differs ? "printed wording from MTGJSON, which differs from Oracle"
            : "edit the script to match the printed card",
        "plays instead of the shared reading",
      ].join(" · "),
      text: own?.text ?? printingScript(card, face, i),
      reading: own,
      editable: true,
    }) : el("button", {
      type: "button",
      class: "link edit-only",
      onclick: () => { openOverrides.add(`${card.id}:${i}`); renderFaces(); },
    }, "+ Add a reading of this printing's own wording (when it differs from Oracle)"),
  );
}

function sharedAudience() {
  if (printCount === 1) return "this card's only printing";
  return printCount ? `all ${printCount} printings` : "every printing";
}

// Stable link to whatever this printing plays for a slot (the server picks the
// printing's own reading or the shared one), for sharing and embedding.
function playLink(card, key) {
  return el("a", {
    class: "play-link",
    href: `/api/printing/${card.id}/play/${key}`,
    target: "_blank",
    rel: "noopener",
    title: "Direct link to this printing's audio, for sharing or embedding",
  }, "🔗 Link");
}

function renderFlavor(card, face, i) {
  const ownKey = `${i}-flavor`;
  const text = flavorScript(face, card, i);
  const own = printingStatus.readings[ownKey];
  if (!text && !own) return null;
  const fref = flavorRef(card, face, i);
  const shared = fref && oracleStatus[fref.oid]?.readings[fref.key];
  const showOwn = own || !fref || (canEdit() && openOverrides.has(`${card.id}:${i}:flavor`));
  const count = fref && flavorCounts.get(fref.key);
  const covered = own || shared;

  return el("div", { class: "block" },
    el("div", { class: "block-head" },
      el("h4", {}, "Flavor text"),
      covered ? playLink(card, ownKey) : null,
      el("span", { class: covered ? "pill on" : "pill" }, covered ? "Covered" : "Needs a reading"),
    ),
    own && shared ? el("p", { class: "caption muted" }, "This printing plays its own reading.") : null,
    fref ? renderSlot({
      scope: "oracle",
      id: fref.oid,
      key: fref.key,
      label: "Shared flavor text",
      sub: count > 1
        ? `The same text is on ${count} printings · plays for all of them unless a printing has its own reading`
        : "Plays for every printing with this exact flavor text, including future reprints",
      text,
      reading: shared,
      flavor: true,
    }) : null,
    showOwn ? renderSlot({
      scope: "printing",
      id: card.id,
      key: ownKey,
      label: "This printing only",
      sub: `${card.set_name} #${card.collector_number} · plays instead of the shared reading`,
      text: own?.text ?? text,
      reading: own,
      checkStale: true,
      flavor: true,
    }) : el("button", {
      type: "button",
      class: "link edit-only",
      onclick: () => { openOverrides.add(`${card.id}:${i}:flavor`); renderFaces(); },
    }, "+ Add a reading of the flavor text for this printing only"),
  );
}

function renderSlot({ scope, id, key, label, sub, text, reading, editable, checkStale, flavor, note, caution }) {
  editable = editable && canEdit();
  const slotId = `${scope}-${id}-${key}`;
  const isRec = recording?.slotId === slotId;
  const stale = checkStale && reading?.text != null && !sameText(reading.text, text);
  const credit = reading && [
    reading.reader && `Read by ${reading.reader}`,
    reading.license,
    reading.recorded_at?.slice(0, 10),
  ].filter(Boolean).join(" · ");

  let script;
  if (editable) {
    const value = drafts.get(slotId) ?? text;
    script = el("textarea", {
      class: "script-edit",
      rows: Math.max(3, value.split("\n").length + 1),
      "aria-label": `${label}: script to read`,
      oninput: (e) => drafts.set(slotId, e.target.value),
    }, value);
  } else {
    script = el("pre", { class: flavor ? "script flavor" : "script" }, text || "(This printing has no text here.)");
  }
  const getText = () => (editable ? script.value : text);
  const slot = { slotId, scope, id, key, label, getText, exists: !!reading, caution };

  return el("div", { class: "slot" },
    el("div", { class: "slot-head" },
      el("h5", {}, label),
      el("span", { class: reading ? "pill on" : "pill" }, reading ? "Recorded" : "Not recorded"),
    ),
    sub ? el("p", { class: "caption muted" }, sub) : null,
    note ? el("p", { class: "warn edit-only" }, `⚠ ${note}`) : null,
    script,
    stale ? el("p", { class: "warn" }, "⚠ The text has changed since this was recorded. It was recorded from:") : null,
    stale ? el("pre", { class: "script old" }, reading.text) : null,
    reading ? el("audio", {
      controls: true,
      preload: "metadata",
      "aria-label": `${label}: recording`,
      src: `/api/${scope}/${id}/audio/${key}?v=${encodeURIComponent(reading.recorded_at ?? Date.now())}`,
    }) : null,
    credit ? el("p", { class: "credit muted" }, credit) : null,
    el("div", { class: "row edit-only" },
      el("button", {
        type: "button",
        class: isRec ? "recording" : null,
        "data-rec": slotId,
        "aria-pressed": isRec ? "true" : "false",
        onclick: guard(() => toggleRecording(slot)),
      }, isRec ? "■ Stop" : reading ? "● Re-record" : "● Record"),
      el("label", { class: "btn", for: `file-${slotId}` }, "Upload…"),
      el("input", {
        id: `file-${slotId}`, type: "file", accept: "audio/*", hidden: true,
        onchange: guard((e) => onFileChosen(e, slot)),
      }),
      reading ? el("button", { type: "button", class: "danger", onclick: guard(() => deleteReading(slot)) }, "Delete") : null,
    ),
  );
}

// --- recording and uploading -------------------------------------------------------------

function sharedBy(slot) {
  return slot.key.startsWith("flavor-")
    ? "every printing with this flavor text"
    : "every printing of this card";
}

function confirmReplace(slot) {
  if (slot.caution && !confirm(slot.caution)) return false;
  if (!slot.exists) return true;
  const shared = slot.scope === "oracle" ? ` It's shared by ${sharedBy(slot)}.` : "";
  return confirm(`Replace the existing reading (${slot.label.toLowerCase()})?${shared}`);
}

async function uploadReading(slot, blob, filename, text) {
  const form = new FormData();
  form.append("audio", blob, filename);
  form.append("text", text);
  form.append("reader", $("reader").value.trim());
  form.append("license", $("license").value.trim());
  say("Saving reading…");
  await api(`/api/${slot.scope}/${slot.id}/audio/${slot.key}`, { method: "PUT", body: form });
  drafts.delete(slot.slotId);
  say("Reading saved.");
  if (current) await refreshStatus();
  refreshLists();
}

async function onFileChosen(e, slot) {
  const file = e.target.files[0];
  e.target.value = "";
  if (!file) return;
  const ext = (file.name.split(".").pop() || "").toLowerCase();
  if (!AUDIO_EXTS.includes(ext)) {
    say(`Unsupported file type .${ext}. Use one of: ${AUDIO_EXTS.join(", ")}`, true);
    return;
  }
  if (!confirmReplace(slot)) return;
  await uploadReading(slot, file, file.name, slot.getText());
}

async function toggleRecording(slot) {
  if (recording) {
    if (recording.slotId === slot.slotId) return stopRecording();
    say("Stop the current recording first.", true);
    return;
  }
  if (!confirmReplace(slot)) return;

  const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
  const type = ["audio/webm;codecs=opus", "audio/mp4", "audio/ogg;codecs=opus"]
    .find((t) => MediaRecorder.isTypeSupported(t));
  const rec = new MediaRecorder(stream, type ? { mimeType: type } : undefined);
  const chunks = [];

  rec.ondataavailable = (e) => { if (e.data.size) chunks.push(e.data); };
  rec.onstop = guard(async () => {
    stream.getTracks().forEach((t) => t.stop());
    const mime = (rec.mimeType || type || "audio/webm").split(";")[0];
    const ext = mime.includes("mp4") ? "m4a" : mime.includes("ogg") ? "ogg" : "webm";
    await uploadReading(slot, new Blob(chunks, { type: mime }), `recording.${ext}`, slot.getText());
  });

  rec.start();
  recording = { rec, slotId: slot.slotId };
  setRecordButton(slot.slotId, true);
  say(`Recording (${slot.label.toLowerCase()})… press Stop when done.`);
}

function stopRecording() {
  if (!recording) return;
  const { rec, slotId } = recording;
  recording = null;
  setRecordButton(slotId, false);
  rec.stop();
}

function setRecordButton(slotId, on) {
  const btn = document.querySelector(`[data-rec="${slotId}"]`);
  if (!btn) return;
  btn.textContent = on ? "■ Stop" : "● Record";
  btn.classList.toggle("recording", on);
  btn.setAttribute("aria-pressed", on ? "true" : "false");
}

async function deleteReading(slot) {
  const shared = slot.scope === "oracle" ? ` It's shared by ${sharedBy(slot)}.` : "";
  if (!confirm(`Delete this reading (${slot.label.toLowerCase()})?${shared}`)) return;
  await api(`/api/${slot.scope}/${slot.id}/audio/${slot.key}`, { method: "DELETE" });
  say("Reading deleted.");
  await refreshStatus();
  refreshLists();
}

// --- notes ---------------------------------------------------------------------------------

async function loadNotes() {
  const id = current.id;
  if (!canEdit()) {  // notes are private to people with the password
    savedNotes = "";
    $("notes").value = "";
    return;
  }
  const r = await fetch(`/api/printing/${id}/notes`, { cache: "no-store", headers: authHeaders() });
  if (current?.id !== id) return;
  if (r.status === 401) return lock();
  if (!r.ok && r.status !== 404) say(`Couldn't load notes (HTTP ${r.status})`, true);
  savedNotes = r.ok ? await r.text() : "";
  $("notes").value = savedNotes;
  markNotes();
}

function markNotes() {
  $("notes-state").textContent = notesDirty() ? "Unsaved changes" : savedNotes ? "Saved" : "";
}

async function saveNotes() {
  if (!current) return;
  const id = current.id;
  const text = $("notes").value;
  await api(`/api/printing/${id}/notes`, {
    method: "PUT",
    headers: { "Content-Type": "text/plain; charset=utf-8" },
    body: text,
  });
  if (current?.id === id) {
    savedNotes = text.trim() ? text : "";
    $("notes").value = savedNotes;
    markNotes();
  }
  say(text.trim() ? "Notes saved." : "Notes deleted.");
  refreshLists();
}

// --- other printings of the same card --------------------------------------------------------

async function loadPrints(card) {
  if (!card.prints_search_uri) {
    $("prints-section").hidden = true;
    return;
  }
  const res = await scryfall(card.prints_search_uri);
  if (current?.id !== card.id) return;
  res.data.forEach(remember);
  // Non-English printings aren't in Scryfall's (English) prints list; show this one first.
  const prints = res.data.some((p) => p.id === card.id) ? res.data : [card, ...res.data];
  printCount = Math.max(res.total_cards ?? 0, prints.length);
  await prepareFlavorKeys(prints);
  if (current?.id !== card.id) return;
  flavorCounts = new Map();
  for (const p of prints) {
    const keys = new Set(faces(p).map((f, i) => flavorRef(p, f, i)?.key).filter(Boolean));
    keys.forEach((k) => flavorCounts.set(k, (flavorCounts.get(k) ?? 0) + 1));
  }
  if (printingStatus) renderFaces();
  const st = await lookup(prints.map((p) => p.id), [...new Set(prints.flatMap(oracleIds))]);
  if (current?.id !== card.id) return;

  $("prints").replaceChildren(...prints.map((p) => {
    const { need, have } = coverage(p, st);
    const done = have === need;
    return el("li", {},
      el("button", {
        type: "button",
        class: p.id === card.id ? "current" : null,
        "aria-current": p.id === card.id ? "true" : null,
        title: `${p.set_name} · ${p.released_at} · ${have} of ${need} readings covered`,
        onclick: guard(() => show(p)),
      },
        `${p.set.toUpperCase()} #${p.collector_number}${p.lang !== "en" ? ` ${p.lang}` : ""}`,
        el("span", { class: done ? "badge complete" : "badge" }, `${done ? "✓" : "🎧"} ${have}/${need}`),
        st.printings[p.id]?.notes ? el("span", { class: "badge", title: "Has notes" }, "📝") : null,
      ),
    );
  }));
  $("prints-note").textContent = res.has_more ? `(first ${res.data.length})` : `(${prints.length})`;
  $("prints-section").hidden = false;
}

// --- library ---------------------------------------------------------------------------------

async function resolveMany(items) {
  const missing = items
    .filter((i) => !(i.scope === "oracle" ? oracleCache : cardCache).has(i.id))
    .map((i) => (i.scope === "oracle" ? { oracle_id: i.id } : { id: i.id }));
  for (let i = 0; i < missing.length; i += 75) {  // Scryfall's /cards/collection limit
    const res = await scryfall("/cards/collection", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ identifiers: missing.slice(i, i + 75) }),
    });
    res.data.forEach(remember);
    if (i + 75 < missing.length) await sleep(100);  // be polite to Scryfall
  }
}

async function loadLibrary() {
  const items = await api("/api/library");
  const ul = $("library");
  if (!items.length) {
    ul.replaceChildren(el("li", { class: "muted" }, "Nothing recorded yet. Look up a card to start."));
    return;
  }
  try {
    await resolveMany(items);
  } catch (e) {
    say(`Couldn't fetch names from Scryfall: ${e.message}`, true);
  }
  ul.replaceChildren(...items.map((item) => {
    const oracle = item.scope === "oracle";
    const c = (oracle ? oracleCache : cardCache).get(item.id);
    const keys = [...new Set(Object.keys(item.readings).map((k) => (k.startsWith("flavor-") ? "flavor" : k)))].join(", ");
    const where = oracle
      ? "Shared readings"
      : c && `${c.set.toUpperCase()} #${c.collector_number} · ${c.lang}`;
    return el("li", {},
      el("button", {
        type: "button",
        onclick: guard(async () => show(c ?? remember(await resolve({ id: item.id })))),
      },
        el("span", { class: "name" }, c ? (oracle ? c.name : displayName(c)) : item.id),
        el("span", { class: "meta" }, [where, keys].filter(Boolean).join(" · ")),
        readingCountBadge(Object.keys(item.readings).length, item.notes),
      ),
    );
  }));
}

function refreshLists() {
  guard(loadLibrary)();
  if (current) loadPrints(current).catch(() => {});
}

// --- wiring ----------------------------------------------------------------------------------

async function loadSettings() {
  const cfg = await api("/api/config");
  passwordRequired = cfg.password_required;
  // Drop a remembered password that no longer works.
  if (passwordRequired && writeToken) {
    const r = await fetch("/api/auth", { headers: authHeaders() });
    if (!r.ok) lock();
  }
  applyLock();
  if (current) await loadNotes();
  $("reader").value = localStorage.getItem("reader") ?? "";
  $("license").value = localStorage.getItem("license") ?? cfg.default_license;
}

$("unlock").addEventListener("submit", guard(async (e) => {
  e.preventDefault();
  const password = $("password").value;
  if (!password) return;
  await unlock(password);
  $("password").value = "";
  say("Editing unlocked.");
}));

$("lock").addEventListener("click", () => {
  if (recording) stopRecording();
  lock();
  say("Editing locked.");
});

for (const field of ["reader", "license"]) {
  $(field).addEventListener("change", () => localStorage.setItem(field, $(field).value.trim()));
}

$("search").addEventListener("submit", guard(async (e) => {
  e.preventDefault();
  const q = parseQuery($("q").value);
  if (!q) return;
  say("Looking up…");
  const card = await resolve(q);
  say("");
  await show(card);
}));

$("save").addEventListener("click", guard(saveNotes));
$("notes").addEventListener("input", markNotes);
$("notes").addEventListener("keydown", (e) => {
  if ((e.metaKey || e.ctrlKey) && e.key === "s") {
    e.preventDefault();
    guard(saveNotes)();
  }
});
$("refresh").addEventListener("click", guard(loadLibrary));
window.addEventListener("beforeunload", (e) => {
  if (notesDirty() || recording) e.preventDefault();
});

guard(loadSettings)();
guard(loadLibrary)();
const initial = location.hash.slice(1).match(UUID_EXACT);
if (initial) guard(async () => show(await resolve({ id: initial[0].toLowerCase() })))();
