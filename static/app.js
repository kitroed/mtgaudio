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
let phraseStatus = {};       // lang -> {phrase key -> reading}, for the shared phrases
let savedNotes = "";         // last saved notes, for unsaved-changes tracking
let recording = null;        // { rec, slotId } while the mic is live
let passwordRequired = true; // from /api/config; assume locked until we know
let writeToken = localStorage.getItem("writeToken");
const cardCache = new Map();     // scryfall id -> card
const oracleCache = new Map();   // oracle id -> a card with that Oracle identity
const drafts = new Map();        // edited scripts for printing-specific readings
const textKeys = new Map();      // "<kind>\0<text>" -> "<kind>-<hash>", for shared flavor and phrases
let flavorCounts = new Map();    // flavor key -> how many of the card's printings have that text
const printedCache = new Map();  // English card id -> printed wording per face (MTGJSON), or null
const openOverrides = new Set(); // "<card id>:<face>" where the user asked to add one
const openTakes = new Set();     // slot ids whose list of takes is expanded
const openInfo = new Set();      // take URLs whose sound details are expanded
const takeInfo = new Map();      // take URL -> its details from /info (a promise until loaded)
let voice = localStorage.getItem("voice") ?? "";  // the listener's preferred reader, or ""
let withFlavor = localStorage.getItem("withFlavor") === "1";  // Whole card player adds the flavor text

// The browser's processing of the microphone while recording, set under "Recording settings"
// and remembered in this browser. Auto gain is off by default: with a quiet mic it turns
// the level up while the reader speaks, so a take gets louder (and its hum with it) as it
// goes; each take is levelled as a whole when it's saved instead.
const MIC_OPTIONS = { noiseSuppression: true, echoCancellation: true, autoGainControl: false };
const MIC_NAMES = { noiseSuppression: "noise suppression", echoCancellation: "echo cancellation", autoGainControl: "auto gain" };
function micSettings() {
  let saved = {};
  try { saved = JSON.parse(localStorage.getItem("mic") || "{}"); } catch { /* ignore a bad value */ }
  return Object.fromEntries(Object.entries(MIC_OPTIONS).map(([k, d]) => [k, typeof saved[k] === "boolean" ? saved[k] : d]));
}

// What the server does to a take as it's saved (process_audio), set under "Recording settings"
// and remembered in this browser. Readers who level or edit their own recordings switch these off.
const PROCESS_OPTIONS = { level: true, trim: true };
function processSettings() {
  let saved = {};
  try { saved = JSON.parse(localStorage.getItem("process") || "{}"); } catch { /* ignore a bad value */ }
  return Object.fromEntries(Object.entries(PROCESS_OPTIONS).map(([k, d]) => [k, typeof saved[k] === "boolean" ? saved[k] : d]));
}

// The browser and its major version, e.g. "Firefox 133", saved with a recording.
function browserName() {
  const ua = navigator.userAgent;
  for (const [name, re] of [["Edge", /Edg\/(\d+)/], ["Firefox", /Firefox\/(\d+)/], ["Chrome", /Chrome\/(\d+)/], ["Safari", /Version\/(\d+).*Safari/]]) {
    const m = ua.match(re);
    if (m) return `${name} ${m[1]}`;
  }
  return "";
}

// --- what gets read ------------------------------------------------------------------

// A card's text is recorded in pieces, read in this order. Name and rules text
// belong to the card; the others ("phrases") repeat across many cards, so one
// reading of each exact text is shared, per language.
const PIECES = ["name", "cost", "type", "rules", "pt", "loyalty", "defense"];
const PHRASE_KINDS = ["cost", "type", "pt", "loyalty", "defense"];
const PIECE_LABELS = {
  name: "Name", cost: "Mana cost", type: "Type line", rules: "Rules text",
  pt: "Power/toughness", loyalty: "Loyalty", defense: "Defense",
};

function faces(card) {
  return card.card_faces?.length ? card.card_faces : [card];
}

// The text of each piece a face has, in reading order. Non-English printings use
// their printed name, type line and rules text. Mirrors face_texts() in app.py;
// the phrase keys depend on it.
function pieceTexts(card, face) {
  return faceTexts(face, card.lang !== "en");
}

function faceTexts(face, printed) {
  const pick = (p, o) => (printed ? face[p] ?? face[o] : face[o]);
  const texts = {
    name: pick("printed_name", "name"),
    cost: face.mana_cost,
    type: pick("printed_type_line", "type_line"),
    rules: pick("printed_text", "oracle_text"),
  };
  if (face.power != null) texts.pt = `${face.power}/${face.toughness}`;
  if (face.loyalty != null) texts.loyalty = `Loyalty: ${face.loyalty}`;
  if (face.defense != null) texts.defense = `Defense: ${face.defense}`;
  return Object.fromEntries(Object.entries(texts).filter(([, v]) => v));
}

// MTGJSON's printed wording ({text, type}) for face i of an English printing, if loaded.
function printedWording(card, i) {
  return printedCache.get(card.id)?.[i] ?? null;
}

// The rules text for a printing's own reading: Scryfall's printed text for
// non-English printings, MTGJSON's for English ones, or the Oracle text as a
// starting point.
function printingScript(card, face, i) {
  if (card.lang !== "en") return pieceTexts(card, face).rules ?? "";
  return printedWording(card, i)?.text ?? face.oracle_text ?? "";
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
    && !sameText(withoutSelfRefs(printingScript(card, face, i), face), withoutSelfRefs(face.oracle_text ?? "", face));
}
function flavorScript(face, card, i) {
  return face.flavor_text ?? (i === 0 ? card.flavor_text : null) ?? "";
}

// Shared flavor readings and phrases are keyed by a hash of their text, so every
// card with the same text finds the same reading. Mirrors text_key() in app.py
// (same normalization, same hash); change both together.
async function textKey(kind, text) {
  const id = `${kind}\0${text}`;
  if (!textKeys.has(id)) {
    const norm = text.normalize("NFC")
      .replace(/[\u2014\u2013]/g, "-")
      .replace(/[\u201c\u201d]/g, '"')
      .replace(/[\u2018\u2019]/g, "'")
      .replace(/[ \t\r\n\u00a0]+/g, " ")
      .replace(/^ | $/g, "");
    const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(norm));
    const hex = [...new Uint8Array(digest)].map((b) => b.toString(16).padStart(2, "0")).join("");
    textKeys.set(id, `${kind}-${hex.slice(0, 12)}`);
  }
  return textKeys.get(id);
}

// The key worked out by textKey, or null if it hasn't been yet.
function keyFor(kind, text) {
  return textKeys.get(`${kind}\0${text}`) ?? null;
}
// Hashing is async, so the keys are worked out before rendering, which is sync.
function prepareKeys(cards) {
  return Promise.all(cards.flatMap((card) => faces(card).flatMap((face, i) => {
    const flavor = flavorScript(face, card, i);
    const phrases = Object.entries(pieceTexts(card, face)).filter(([kind]) => PHRASE_KINDS.includes(kind));
    return [...(flavor ? [textKey("flavor", flavor)] : []), ...phrases.map(([kind, text]) => textKey(kind, text))];
  })));
}

// Each face's phrase readings: {piece: {lang, key, text}}. Call prepareKeys first.
function phraseRefs(card, face) {
  return Object.fromEntries(Object.entries(pieceTexts(card, face))
    .filter(([kind]) => PHRASE_KINDS.includes(kind))
    .map(([kind, text]) => [kind, { lang: card.lang, key: keyFor(kind, text), text }]));
}

// What /api/lookup needs to know about these cards' phrases: {lang: [keys]}.
function phraseKeys(cards) {
  const out = {};
  for (const card of cards) {
    faces(card).forEach((face) => Object.values(phraseRefs(card, face)).forEach(({ lang, key }) => {
      if (key) (out[lang] ??= new Set()).add(key);
    }));
  }
  return Object.fromEntries(Object.entries(out).map(([lang, keys]) => [lang, [...keys]]));
}
// Where face i's shared flavor reading lives: the card's Oracle folder, under the
// hash of its flavor text. Call prepareKeys first.
function flavorRef(card, face, i) {
  const text = flavorScript(face, card, i);
  const o = oracleRef(card, face, i);
  const key = text && keyFor("flavor", text);
  return key && o ? { oid: o.oid, key } : null;
}

// Where face i's shared readings live: the Oracle card and its face index there.
// Usually (card.oracle_id, i); but on reversible cards each face is its own
// Oracle card, with its own oracle_id, so the face index there is 0.
function oracleRef(card, face, i) {
  if (face !== card && face.oracle_id && face.oracle_id !== card.oracle_id) {
    return { oid: face.oracle_id, face: 0 };
  }
  return card.oracle_id ? { oid: card.oracle_id, face: i } : null;
}

function oracleIds(card) {
  return [...new Set(faces(card).map((f, i) => oracleRef(card, f, i)?.oid).filter(Boolean))];
}

// Which of a face's pieces are recorded, given lookup results st: the printing's
// own, else the shared one. Name and rules text only fall back to the (English)
// Oracle card for English printings. The card text plays (joined) once every
// piece is recorded. Mirrors face_refs() in app.py.
function faceReadings(card, face, i, st) {
  const ps = st.printings[card.id]?.readings ?? {};
  const o = oracleRef(card, face, i);
  const os = (o && st.oracle[o.oid]?.readings) ?? {};
  const j = o?.face;
  const en = card.lang === "en";
  const phrases = phraseRefs(card, face);
  const pieces = {};
  for (const piece of Object.keys(pieceTexts(card, face))) {
    pieces[piece] = phrases[piece]
      ? st.phrases?.[card.lang]?.[phrases[piece].key] ?? null
      : ps[`${i}-${piece}`] ?? (en && o ? os[`${j}-${piece}`] : null) ?? null;
  }
  return { pieces, complete: Object.values(pieces).every(Boolean) };
}

// --- takes -------------------------------------------------------------------------------

// Each slot can have several takes, possibly by different readers. A slot plays
// its chosen take, else its newest; a listener's preferred voice wins wherever
// that reader recorded one. Mirrors Slot in app.py.
function readerKey(name) {
  return (name ?? "").split(/\s+/).filter(Boolean).join(" ").toLowerCase();
}

// Takes with no voice in them (blank) only play if every take is blank.
function playable(reading) {
  const voiced = reading.takes.filter((t) => !t.blank);
  return voiced.length ? voiced : reading.takes;
}

function defaultTake(reading) {
  const takes = playable(reading);
  return takes.find((t) => t.take === reading.chosen) ?? takes[0];
}

// The take a slot plays here: the preferred voice's, else the card's main voice's
// (see faceMain), else the chosen one, else the newest. Mirrors Slot.pick in app.py.
function pickTake(reading, main = "") {
  if (!reading) return null;
  const by = (who) => {
    const mine = who ? playable(reading).filter((t) => readerKey(t.reader) === readerKey(who)) : [];
    return mine.find((t) => t.take === reading.chosen) ?? mine[0];
  };
  return by(voice) ?? by(main) ?? defaultTake(reading);
}

// Whose voice face i's text is mainly in: the reader of the rules text that plays,
// else of the name, else of the first recorded piece.
// Every slot of the face, shared phrases and flavor included, prefers this reader
// after the preferred voice, so the card sounds like one person. Mirrors
// face_main_voice() in app.py.
function faceMain(card, face, i) {
  const st = { printings: { [card.id]: printingStatus }, oracle: oracleStatus, phrases: phraseStatus };
  const fr = faceReadings(card, face, i, st);
  const r = fr.pieces.rules ?? fr.pieces.name ?? Object.values(fr.pieces).find(Boolean);
  return r ? readerKey(defaultTake(r).reader) : "";
}

// "?reader=…" for links that should play the listener's preferred voice.
function voiceQuery(sep = "?") {
  return voice ? `${sep}reader=${encodeURIComponent(voice)}` : "";
}

function takeUrl(scope, id, key, take) {
  return `/api/${scope}/${id}/audio/${key}/${take.take}`;
}

// How many of a printing's readings are covered: each face's card text (all its
// pieces) and its flavor text.
function coverage(card, st) {
  const ps = st.printings[card.id]?.readings ?? {};
  let need = 0;
  let have = 0;
  faces(card).forEach((face, i) => {
    need++;
    if (faceReadings(card, face, i, st).complete) have++;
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

function lookup(ids, oracle_ids, phrases = {}) {
  return api("/api/lookup", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ ids, oracle_ids, phrases }),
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

function readingCountBadge(n, notes, title = `${n} reading${n > 1 ? "s" : ""}`) {
  return el("span", { class: "badges" },
    n ? el("span", { class: "badge", title }, `🎧 ${n}`) : null,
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

// Real cards with text to read: no tokens, emblems, art cards, joke sets or
// digital-only cards.
const RANDOM_FILTER = "game:paper -is:funny -t:token -t:emblem -layout:art_series -layout:double_faced_token";
const RANDOM_TRIES = 5;

// The search box narrows Random down when it holds a Scryfall search with a
// filter (t:creature, set:dom, cmc<3, …), not a name, URL or set + number.
function randomFilter() {
  const q = $("q").value.trim();
  return /\b[a-z]+[:<>=]/i.test(q) && !q.includes("://") ? q : "";
}

// A random card to record, preferring one whose readings aren't all done. Tries a
// few times, then settles for whatever it got (almost everything needs readings).
async function randomCard() {
  const extra = randomFilter();
  const q = extra ? `(${extra}) ${RANDOM_FILTER}` : RANDOM_FILTER;
  let card;
  for (let n = 0; n < RANDOM_TRIES; n++) {
    if (n) await sleep(100);  // be polite to Scryfall
    card = await scryfall(`/cards/random?q=${encodeURIComponent(q)}`);
    await prepareKeys([card]);
    const { need, have } = coverage(card, await lookup([card.id], oracleIds(card), phraseKeys([card])));
    if (have < need) break;
  }
  return card;
}

// The printing after this one in its set, in Scryfall's set order (1, 1★, 2, …;
// 200a, 200b; The List's XLN-123 sorts by the 123), in the same language. Searching
// from the collector number's numeric part usually finds it on the first page; if
// this printing isn't in those results, walk the whole set. After the last card it
// wraps around to the first: { card, wrapped }, or null when the set has only this card.
function setSearchUrl(q) {
  return "/cards/search?order=set&dir=asc&unique=prints&include_extras=true" +
    `&include_variations=true&q=${encodeURIComponent(q)}`;
}

async function nextInSet(card) {
  const base = `e:${card.set} lang:${card.lang}`;
  const num = card.collector_number.match(/\d+(?=\D*$)/)?.[0];
  for (const q of num ? [`${base} cn>=${num}`, base] : [base]) {
    let url = setSearchUrl(q);
    let seen = false;
    while (url) {
      const page = await scryfall(url);
      for (const c of page.data) {
        if (seen) return { card: c, wrapped: false };
        seen = c.id === card.id;
      }
      url = page.has_more && page.next_page;
      if (url) await sleep(100);  // be polite to Scryfall
    }
    if (seen) {
      await sleep(100);
      const first = (await scryfall(setSearchUrl(base))).data[0];
      return first.id === card.id ? null : { card: first, wrapped: true };
    }
  }
  throw new Error(`Couldn't find ${card.set.toUpperCase()} #${card.collector_number} in its set's listing.`);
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
  closeFlavor();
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
  history.replaceState(null, "", `/card/${card.id}`);  // shareable, with a link preview
  // Opened from a list further down (Library, Recent activity, Printings): bring the
  // card into view. From the search box or the card's own buttons it's already there.
  const top = $("card").getBoundingClientRect().top;
  if (top < 0 || top > window.innerHeight / 2) $("card").scrollIntoView({ behavior: "smooth", block: "start" });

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
  await prepareKeys([card]);
  const st = await lookup([card.id], oracleIds(card), phraseKeys([card]));
  if (current?.id !== card.id) return;
  printingStatus = st.printings[card.id];
  oracleStatus = st.oracle;
  phraseStatus = st.phrases;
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
  const st = { printings: { [card.id]: printingStatus }, oracle: oracleStatus, phrases: phraseStatus };
  const fr = faceReadings(card, face, i, st);
  const texts = pieceTexts(card, face);
  const total = Object.keys(fr.pieces).length;
  const done = Object.values(fr.pieces).filter(Boolean).length;
  const flavor = faceFlavor(card, face, i).playing;
  const plays = fr.complete
    ? "This printing plays the pieces below, joined into one recording."
    : `${done} of ${total} pieces recorded.`;

  return el("div", { class: "block" },
    el("div", { class: "block-head" },
      el("h4", {}, "Card text"),
      fr.complete ? playLink(card, withFlavor && flavor ? `${i}-all` : `${i}-text`) : null,
      el("span", { class: fr.complete ? "pill on" : "pill" }, fr.complete ? "Covered" : "Needs readings"),
    ),
    el("p", { class: "caption muted" }, plays),
    fr.complete ? wholeCardPlayer(card, face, i, fr, flavor) : null,
    ...Object.keys(texts).map((piece) => renderPiece(card, face, i, piece, texts[piece])),
  );
}

// Plays what the whole-card link plays: the pieces joined (in one voice where
// possible); with "+ flavor" ticked, then the flavor text.
// The ?v= changes whenever a take is added, deleted or chosen, so the player
// fetches the new audio instead of reusing what it loaded before.
function wholeCardPlayer(card, face, i, fr, flavor) {
  const both = withFlavor && flavor;
  const stamps = [...Object.values(fr.pieces), both ? flavor : null]
    .map((r) => (r ? `${r.chosen}:${r.takes.map((t) => t.take).join(",")}` : "")).join("|");
  return el("div", { class: "whole-player" },
    el("span", { class: "whole-label" }, both ? "Whole card + flavor" : "Whole card"),
    el("audio", {
      controls: true,
      preload: "metadata",
      "aria-label": `${both ? "Whole card and flavor text" : "Whole card"}: ${face.printed_name ?? face.name}`,
      src: `/api/printing/${card.id}/play/${i}-${both ? "all" : "text"}?v=${hashString(stamps)}${voiceQuery("&")}`,
    }),
    flavor ? el("label", { class: "with-flavor", title: "Play the flavor text after the card text" },
      el("input", {
        type: "checkbox",
        checked: withFlavor,
        onchange: (e) => {
          withFlavor = e.target.checked;
          localStorage.setItem("withFlavor", withFlavor ? "1" : "0");
          renderFaces();
        },
      }),
      "+ flavor") : null,
  );
}

// The flavor readings of face i: the printing's own, the shared one, and which plays.
function faceFlavor(card, face, i) {
  const own = printingStatus.readings[`${i}-flavor`] ?? null;
  const fref = flavorRef(card, face, i);
  const shared = (fref && oracleStatus[fref.oid]?.readings[fref.key]) ?? null;
  return { own, shared, playing: own ?? shared };
}

// A short, stable fingerprint of a string (not for security).
function hashString(str) {
  let h = 5381;
  for (let k = 0; k < str.length; k++) h = (h * 33 + str.charCodeAt(k)) >>> 0;
  return h.toString(36);
}

function renderPiece(card, face, i, piece, text) {
  if (PHRASE_KINDS.includes(piece)) return renderPhrase(card, face, i, piece, text);
  if (piece === "rules") return renderRules(card, face, i, text);
  // The name: shared by every printing in English, per printing in other languages.
  const oref = oracleRef(card, face, i);
  const j = oref?.face;
  const own = printingStatus.readings[`${i}-name`];
  const sharedOk = card.lang === "en" && oref;
  return el("div", { class: "piece" },
    sharedOk ? renderSlot({
      main: faceMain(card, face, i),
      scope: "oracle", id: oref.oid, key: `${j}-name`, label: PIECE_LABELS.name,
      sub: `Shared by ${sharedAudience()}`,
      text, reading: oracleStatus[oref.oid]?.readings[`${j}-name`], checkStale: true, compact: true,
    }) : null,
    own || !sharedOk ? renderSlot({
      main: faceMain(card, face, i),
      scope: "printing", id: card.id, key: `${i}-name`,
      label: sharedOk ? `${PIECE_LABELS.name}, this printing only` : PIECE_LABELS.name,
      sub: sharedOk ? "Plays instead of the shared reading" : `This printing only (${card.lang})`,
      text: own?.text ?? text, reading: own, checkStale: true, compact: true,
    }) : null,
  );
}

const PHRASE_SHARED = {
  cost: "Shared by every card with this mana cost",
  type: "Shared by every card with this type line",
  pt: "Shared by every card with this power and toughness",
  loyalty: "Shared by every card with this loyalty",
  defense: "Shared by every card with this defense",
};

function renderPhrase(card, face, i, piece, text) {
  const ref = phraseRefs(card, face)[piece];
  return el("div", { class: "piece" }, renderSlot({
    main: faceMain(card, face, i),
    scope: "phrase", id: ref.lang, key: ref.key, label: PIECE_LABELS[piece],
    sub: PHRASE_SHARED[piece] + (ref.lang !== "en" ? `, in this language (${ref.lang})` : ""),
    text, reading: phraseStatus[ref.lang]?.[ref.key], compact: true,
  }));
}

// Rules text: the shared Oracle reading, and this printing's own wording when it
// differs (another language, or an older printed wording from MTGJSON).
function renderRules(card, face, i, text) {
  const oref = oracleRef(card, face, i);
  const j = oref?.face;
  const sharedKey = `${j}-rules`;
  const shared = oref && oracleStatus[oref.oid]?.readings[sharedKey];
  const ownKey = `${i}-rules`;
  const own = printingStatus.readings[ownKey];
  const en = card.lang === "en";
  const fromScryfall = face.printed_text != null;  // non-English printings only
  const differs = wordingDiffers(card, face, i);   // English, via MTGJSON
  const showOwn = own || !en || differs || !oref || (canEdit() && openOverrides.has(`${card.id}:${i}`));
  // The shared slot is the wrong place to read this printing's physical card.
  const mismatch = differs ? "This printing's wording differs from Oracle." : null;

  return el("div", { class: "piece" },
    oref && en ? renderSlot({
      main: faceMain(card, face, i),
      scope: "oracle",
      id: oref.oid,
      key: sharedKey,
      label: PIECE_LABELS.rules,
      sub: `Current Oracle wording · shared by ${sharedAudience()} unless a printing has its own reading`,
      text: face.oracle_text ?? "",
      reading: shared,
      checkStale: true,
      compact: true,
      note: mismatch && `${mismatch} Read the Oracle text here, and the printed card under “this printing only”.`,
      caution: mismatch && `${mismatch}\n\nThis records the shared Oracle reading, which plays for every printing. To record the printed card, use “this printing only” instead.\n\nRecord the shared reading?`,
    }) : null,
    showOwn ? renderSlot({
      main: faceMain(card, face, i),
      scope: "printing",
      id: card.id,
      key: ownKey,
      label: en ? `${PIECE_LABELS.rules}, this printing only` : PIECE_LABELS.rules,
      sub: [
        `${card.set_name} #${card.collector_number}${en ? "" : ` (${card.lang})`}`,
        fromScryfall ? "printed wording from Scryfall"
          : differs ? "printed wording from MTGJSON, which differs from Oracle"
            : en ? "edit the script to match the printed card" : "Scryfall has no printed text: edit the script to match the card",
        en ? "plays instead of the shared reading" : null,
      ].filter(Boolean).join(" · "),
      text: own?.text ?? (en ? printingScript(card, face, i) : text),
      reading: own,
      editable: true,
      compact: true,
    }) : el("button", {
      type: "button",
      class: "link edit-only",
      onclick: () => { openOverrides.add(`${card.id}:${i}`); renderFaces(); },
    }, "+ Add a reading of this printing's own rules text (when it differs from Oracle)"),
  );
}
function sharedAudience() {
  if (printCount === 1) return "this card's only printing";
  return printCount ? `all ${printCount} printings` : "every printing";
}

// Stable link to whatever this printing plays for a slot (the server picks the
// printing's own reading or the shared one), for sharing and embedding. It
// carries the preferred voice, if one is set.
function playLink(card, key) {
  return el("a", {
    class: "play-link",
    href: `/api/printing/${card.id}/play/${key}${voiceQuery()}`,
    target: "_blank",
    rel: "noopener",
    title: voice
      ? `Direct link to this printing's audio, preferring ${voice}'s takes, for sharing or embedding`
      : "Direct link to this printing's audio, for sharing or embedding",
  }, "🔗 Link");
}

function renderFlavor(card, face, i) {
  const ownKey = `${i}-flavor`;
  const text = flavorScript(face, card, i);
  const { own, shared } = faceFlavor(card, face, i);
  if (!text && !own) return null;
  const fref = flavorRef(card, face, i);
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
      main: faceMain(card, face, i),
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
      main: faceMain(card, face, i),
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

function renderSlot({ scope, id, key, label, sub, text, reading, editable, checkStale, flavor, note, caution, compact, main }) {
  editable = editable && canEdit();
  const slotId = `${scope}-${id}-${key}`;
  const isRec = recording?.slotId === slotId;
  const take = pickTake(reading, main);  // what this page plays for the slot
  const stale = checkStale && take?.text != null && !sameText(take.text, text);
  const credit = take && [
    take.reader && `Read by ${take.reader}`,
    take.license,
    localTime(take.recorded_at),
    reading.takes.length > 1 ? `1 of ${reading.takes.length} takes` : null,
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
  const slot = { slotId, scope, id, key, label, getText, reading, caution };

  return el("div", { class: compact ? "slot compact" : "slot", ...dropTarget(slot) },
    el("div", { class: "slot-head" },
      el("h5", {}, label),
      el("span", { class: reading ? "pill on" : "pill" }, reading ? "Recorded" : "Not recorded"),
    ),
    sub ? el("p", { class: "caption muted" }, sub) : null,
    note ? el("p", { class: "warn edit-only" }, `⚠ ${note}`) : null,
    script,
    stale ? el("p", { class: "warn" }, "⚠ The text has changed since this was recorded. It was recorded from:") : null,
    stale ? el("pre", { class: "script old" }, take.text) : null,
    take ? el("audio", {
      controls: true,
      preload: "metadata",
      "aria-label": `${label}: recording`,
      src: takeUrl(scope, id, key, take),
    }) : null,
    credit ? el("p", { class: "credit muted", title: localTime(take.recorded_at, true) }, credit,
      ...(isFlavorKey(key) ? [" · ", flavorLink(take)] : [])) : null,
    reading ? renderTakes(slot, take) : null,
    el("div", { class: "row edit-only" },
      el("button", {
        type: "button",
        class: isRec ? "recording" : null,
        "data-rec": slotId,
        "aria-pressed": isRec ? "true" : "false",
        onclick: guard(() => toggleRecording(slot)),
      }, isRec ? "■ Stop" : reading ? "● Record another take" : "● Record"),
      el("label", { class: "btn", for: `file-${slotId}`, title: "Or drop an audio file on this reading" }, "Upload…"),
      el("input", {
        id: `file-${slotId}`, type: "file", accept: "audio/*", hidden: true,
        onchange: guard((e) => onFileChosen(e, slot)),
      }),
    ),
  );
}

// Why a take finished below the loudness target (process_audio's "stop").
const QUIET_STOPS = {
  squash: "raising it further would have squashed its loudest sounds",
  cap: "it was recorded very quietly, and the boost is capped so noise doesn't come up too",
};
const STOP_TEXT = {
  target: "reached the target",
  squash: "stopped short rather than squash the loudest sounds",
  cap: "stopped at the +12 dB make-up limit",
  silent: "silent: nothing to level",
  passes: "ran out of tries",
  unlevelled: "as recorded",
};

// How a take's audio was processed, loaded from /info the first time it's opened.
function renderTakeInfo(url) {
  const body = el("div", { class: "take-info-body" });
  const fill = (info) => body.replaceChildren(...takeInfoRows(info, url));
  const load = () => {
    if (!takeInfo.has(url)) {
      takeInfo.set(url, api(`${url}/info`).then(
        (info) => { takeInfo.set(url, info); return info; },
        (e) => { takeInfo.delete(url); throw e; },  // try again next time it's opened
      ));
    }
    const got = takeInfo.get(url);
    if (got instanceof Promise) {
      body.replaceChildren(el("p", { class: "muted" }, "Loading…"));
      got.then(fill, (e) => body.replaceChildren(el("p", { class: "muted" }, `Couldn't load the details: ${e.message}`)));
    } else fill(got);
  };
  const open = openInfo.has(url);
  if (open) load();
  return el("details", {
    class: "take-info",
    open,
    ontoggle: (e) => {
      if (e.target.open) { openInfo.add(url); load(); } else openInfo.delete(url);
    },
  }, el("summary", {}, "Sound details"), body);
}

// "Firefox 133: noise suppression on, echo cancellation on, auto gain off (asked: on); 1 channel, 48 kHz"
function captureText({ browser, requested = {}, applied = {} }) {
  const opts = Object.keys(MIC_OPTIONS).filter((k) => k in applied || k in requested).map((k) => {
    const on = k in applied ? applied[k] : requested[k];
    const asked = k in applied && k in requested && applied[k] !== requested[k] ? ` (asked: ${requested[k] ? "on" : "off"})` : "";
    return `${MIC_NAMES[k]} ${on ? "on" : "off"}${asked}`;
  });
  const fmt = [applied.channelCount && `${applied.channelCount} channel${applied.channelCount > 1 ? "s" : ""}`,
               applied.sampleRate && `${applied.sampleRate / 1000} kHz`].filter(Boolean).join(", ");
  return [browser, [opts.join(", "), fmt].filter(Boolean).join("; ")].filter(Boolean).join(": ");
}

function takeInfoRows(info, url) {
  const p = info.processing;
  const o = info.original;
  const original = o ? el("a", { href: `${url}/original`, download: "" },
    `Download the original (${o.type.toUpperCase()}, ${o.bytes < 1e6 ? `${Math.max(1, Math.round(o.bytes / 1e3))} KB` : `${(o.bytes / 1e6).toFixed(1)} MB`})`) : null;
  if (!p) return [el("p", { class: "muted" }, "Stored as uploaded, without processing.")];
  const db = (v) => `${v > 0 ? "+" : v < 0 ? "−" : ""}${Math.abs(v).toFixed(1)}`;
  const out = p.output ?? {};
  const rows = [];
  const row = (name, ...value) => rows.push(el("dt", {}, name), el("dd", {}, ...value));
  const target = p.settings?.target_lufs ?? -15;
  const levelled = p.options?.level !== false, trimmed = p.options?.trim !== false;  // older takes: both
  row("Loudness", p.loudness == null ? "silent"
    : levelled ? `${db(p.loudness)} LUFS as recorded → ${out.loudness == null ? "silent" : `${db(out.loudness)} LUFS`} (target ${db(target)})`
    : `${db(out.loudness ?? p.loudness)} LUFS, as recorded`);
  if (!levelled) {
    row("Processing", "levelling switched off: no gain, compressor or limiter");
    if (out.true_peak != null) row("Peak", `${db(out.true_peak)} dBTP`);
  } else if (out.true_peak != null) {
    row("Peak", `${db(out.true_peak)} dBTP` + (p.ceiling_db < (p.settings?.ceiling_dbtp ?? -0.1) - 0.01
      ? ` (limiter lowered to ${db(p.ceiling_db)} to stop the MP3 going over)` : ` (limit ${db(p.settings?.ceiling_dbtp ?? -0.1)})`));
  }
  if (levelled && p.loudness != null) {
    const pre = p.loudness + p.gain_db;
    // How much the compressor lowered the loudness (measured before and after it; noise near zero)
    const comp = p.compressed_loudness != null && p.compressed_loudness - pre <= -0.1 ? p.compressed_loudness - pre : null;
    row("Processing", [
      `${db(p.gain_db)} dB to level`,
      comp != null ? `compressor ${db(comp)} dB` : null,
      p.makeup_db ? `${db(p.makeup_db)} dB make-up` : null,
    ].filter(Boolean).join(", "));
  }
  row("Trimmed", !trimmed ? "trimming switched off" : p.trim && p.duration
    ? `${p.trim[0].toFixed(2)} s from the start, ${(p.duration - p.trim[1]).toFixed(2)} s from the end (of ${p.duration.toFixed(1)} s)`
    : "nothing");
  if (info.capture) row("Recorded with", captureText(info.capture));
  if (p.loud_parts != null) {
    row("Voice check", `loudest moments ${db(p.loud_parts)} LUFS` +
      (p.quiet_parts != null ? `, ${(p.loud_parts - p.quiet_parts).toFixed(0)} dB above the quiet parts` : "") +
      (p.blank ? " — no voice found" : ""));
  }
  if (p.passes && levelled) {
    row("Encodes", `${p.passes.length} (${STOP_TEXT[p.stop] ?? p.stop})`);
  }
  if (p.settings) {
    const kbps = (p.settings.mp3.match(/-b:a (\d+)k/) || [])[1];
    row("Made with", [p.settings.ffmpeg && `ffmpeg ${p.settings.ffmpeg}`, kbps && `MP3 ${kbps} kbps mono`, `processing version ${p.version}`].filter(Boolean).join(", "));
  }
  const before = [trimmed && "trimming", levelled && "levelling"].filter(Boolean).join(" and ");
  if (original) row("Original", original, el("span", { class: "muted" }, before ? ` as recorded, before ${before}` : " as recorded"));
  // With the password: switch levelling or trimming for this take, redone from its original.
  const redo = o ? el("div", { class: "row edit-only redo" }, ...Object.entries({ level: "Level the loudness", trim: "Trim the silence" }).map(([k, label]) =>
    el("label", {}, el("input", {
      type: "checkbox", checked: k === "level" ? levelled : trimmed,
      onchange: guard(async (e) => {
        const options = { level: levelled, trim: trimmed, [k]: e.target.checked };
        const boxes = e.target.closest(".redo").querySelectorAll("input");
        boxes.forEach((b) => (b.disabled = true));
        say("Processing the take again…");
        let updated;
        try {
          updated = await api(`${url}/process`, {
            method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(options),
          });
        } catch (err) {
          e.target.checked = !e.target.checked;
          boxes.forEach((b) => (b.disabled = false));
          throw err;
        }
        takeInfo.set(url, updated);
        say(`Take ${options.level ? "levelled" : "left unlevelled"} and ${options.trim ? "trimmed" : "untrimmed"}.`);
        await refreshStatus();
      }),
    }), ` ${label}`))) : null;
  return [el("dl", {}, ...rows), redo];
}

// Every take of a slot: who read it, when, and which one plays. With the
// password, any take can be made the one that plays, or deleted.
function renderTakes(slot, playing) {
  const { reading } = slot;
  const def = defaultTake(reading);
  const n = reading.takes.length;
  return el("details", {
    class: "takes",
    open: openTakes.has(slot.slotId),
    ontoggle: (e) => (e.target.open ? openTakes.add(slot.slotId) : openTakes.delete(slot.slotId)),
  },
    el("summary", {}, n === 1 ? "1 take" : `${n} takes`),
    el("ol", {}, ...reading.takes.map((t) => el("li", { class: t === playing ? "take playing" : "take" },
      el("div", { class: "take-head" },
        el("span", { title: localTime(t.recorded_at, true) }, [t.reader || "Unnamed reader", localTime(t.recorded_at), t.license].filter(Boolean).join(" · ")),
        t === def ? el("span", { class: "badge" }, reading.chosen ? "Chosen" : n > 1 ? "Newest, plays" : "Plays") : null,
        t === playing && t !== def ? el("span", { class: "badge" },
          voice && readerKey(t.reader) === readerKey(voice) ? "Your preferred voice" : "Matches this card's voice") : null,
        t.blank ? el("span", { class: "badge blank", title: "No voice was found in this take, so it doesn't play while there's a take with one. Listen, and delete it if it's empty." }, "No voice?") : null,
        !t.blank && QUIET_STOPS[t.stop] ? el("span", { class: "badge quiet", title: `This take finished below the −15 LUFS target: ${QUIET_STOPS[t.stop]}. A louder, steadier take would match the others better.` }, "Quieter") : null,
      ),
      // The take that plays already has the player above the list.
      t === playing
        ? el("p", { class: "caption muted" }, "Plays above")
        : el("audio", { controls: true, preload: "none", "aria-label": `Take by ${t.reader || "unnamed reader"}`, src: takeUrl(slot.scope, slot.id, slot.key, t) }),
      isFlavorKey(slot.key) && t !== playing ? el("p", { class: "caption" }, flavorLink(t)) : null,
      renderTakeInfo(takeUrl(slot.scope, slot.id, slot.key, t)),
      el("div", { class: "row edit-only" },
        t.take === reading.chosen
          ? el("button", { type: "button", class: "small", onclick: guard(() => chooseTake(slot, null)) }, "Let the newest play")
          : n > 1 ? el("button", { type: "button", class: "small", onclick: guard(() => chooseTake(slot, t)) }, "Use this one") : null,
        el("button", { type: "button", class: "small danger", onclick: guard(() => deleteTake(slot, t)) }, "Delete"),
      ),
    ))),
  );
}

// Flavor slots: shared ("flavor-<hash>") or this printing's own ("<face>-flavor").
function isFlavorKey(key) {
  return key.startsWith("flavor-") || key.endsWith("-flavor");
}

// A take's own flavor page (/flavor/<take>), to share; opens in the page, a modified click in a tab.
function flavorLink(take) {
  return el("a", {
    href: `/flavor/${take.take}`,
    title: "This reading on its own page, with its card: a link to share",
    onclick: (e) => {
      if (e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
      e.preventDefault();
      guard(() => openFlavor(take.take))();
    },
  }, "🔗 Flavor page");
}

// --- recording and uploading -------------------------------------------------------------

function sharedBy(slot) {
  if (slot.scope === "phrase") return "every card with this exact text";
  return slot.key.startsWith("flavor-")
    ? "every printing with this flavor text"
    : "every printing of this card";
}
// New recordings add a take (nothing is replaced), so the only thing to confirm is
// a slot's caution, if it has one.
function confirmCaution(slot) {
  return !slot.caution || confirm(slot.caution);
}

async function uploadReading(slot, blob, filename, text, capture = null) {
  const form = new FormData();
  form.append("audio", blob, filename);
  form.append("text", text);
  form.append("reader", $("reader").value.trim());
  form.append("license", $("license").value.trim());
  if (capture) form.append("capture", JSON.stringify(capture));
  if (current) form.append("printing", current.id);  // which printing a shared reading was read from
  for (const [k, on] of Object.entries(processSettings())) form.append(k, on ? "1" : "0");
  say("Saving take…");
  const saved = await api(`/api/${slot.scope}/${slot.id}/audio/${slot.key}`, { method: "PUT", body: form });
  drafts.delete(slot.slotId);
  if (slot.reading) openTakes.add(slot.slotId);  // show where the new take landed
  if (saved.blank) {
    if (confirm("No voice was found in that take: it sounds blank. Delete it?")) {
      await api(`/api/${slot.scope}/${slot.id}/audio/${slot.key}/${saved.take}`, { method: "DELETE" });
      say("Blank take deleted.");
    } else {
      openTakes.add(slot.slotId);
      say("Take kept, marked “No voice?”. It won't play while there's a take with a voice in it.", true);
    }
  } else {
    say(slot.reading?.chosen
      ? "Take saved. The chosen take still plays; use “Use this one” to switch."
      : "Take saved.");
  }
  if (current) await refreshStatus();
  refreshLists();
}

async function chooseTake(slot, take) {
  await api(`/api/${slot.scope}/${slot.id}/choose/${slot.key}`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ take: take?.take ?? null, by: $("reader").value.trim() }),
  });
  say(take ? `${take.reader ? `${take.reader}'s` : "That"} take now plays.` : "The newest take now plays.");
  await refreshStatus();
}

async function onFileChosen(e, slot) {
  const file = e.target.files[0];
  e.target.value = "";
  if (file) await uploadFile(slot, file);
}

// Drag and drop: with editing unlocked, an audio file dropped on a slot adds a take to it.
const hasFiles = (e) => [...(e.dataTransfer?.types ?? [])].includes("Files");

function dropTarget(slot) {
  const over = (e) => {
    if (!hasFiles(e) || !canEdit()) return;
    e.preventDefault();
    e.stopPropagation();
    e.dataTransfer.dropEffect = "copy";
    e.currentTarget.classList.add("dropping");
  };
  return {
    ondragenter: over,
    ondragover: over,
    ondragleave: (e) => {
      if (!e.currentTarget.contains(e.relatedTarget)) e.currentTarget.classList.remove("dropping");
    },
    ondrop: (e) => {
      if (!hasFiles(e) || !canEdit()) return;
      e.preventDefault();
      e.stopPropagation();
      e.currentTarget.classList.remove("dropping");
      const files = [...e.dataTransfer.files];
      if (!files.length) return;
      if (files.length > 1) say(`Only one file at a time: adding ${files[0].name}.`);
      guard(uploadFile)(slot, files[0]);
    },
  };
}

// A file dropped anywhere else would make the browser open it, leaving the page.
for (const type of ["dragover", "drop"]) {
  window.addEventListener(type, (e) => {
    if (!hasFiles(e)) return;
    e.preventDefault();
    if (type === "drop") {
      say(canEdit() ? "Drop the file on a reading (its box) to add it as a take." : "Unlock editing to upload readings.", true);
    }
  });
}

// An audio file chosen with Upload… or dropped on a slot: adds a take.
async function uploadFile(slot, file) {
  const ext = (file.name.split(".").pop() || "").toLowerCase();
  if (!AUDIO_EXTS.includes(ext)) {
    say(`Unsupported file type .${ext}. Use one of: ${AUDIO_EXTS.join(", ")}`, true);
    return;
  }
  if (!confirmCaution(slot)) return;
  await uploadReading(slot, file, file.name, slot.getText());
}

async function toggleRecording(slot) {
  if (recording) {
    if (recording.slotId === slot.slotId) return stopRecording();
    say("Stop the current recording first.", true);
    return;
  }
  if (!confirmCaution(slot)) return;

  const requested = micSettings();
  const stream = await navigator.mediaDevices.getUserMedia({ audio: requested });
  // What the browser actually applied (it may ignore a request), saved with the take.
  const got = stream.getAudioTracks()[0]?.getSettings?.() ?? {};
  const capture = { browser: browserName(), requested, applied: {} };
  for (const k of [...Object.keys(MIC_OPTIONS), "channelCount", "sampleRate"]) {
    if (got[k] !== undefined) capture.applied[k] = got[k];
  }
  const type = ["audio/webm;codecs=opus", "audio/mp4", "audio/ogg;codecs=opus"]
    .find((t) => MediaRecorder.isTypeSupported(t));
  const rec = new MediaRecorder(stream, type ? { mimeType: type } : undefined);
  const chunks = [];

  rec.ondataavailable = (e) => { if (e.data.size) chunks.push(e.data); };
  rec.onstop = guard(async () => {
    stream.getTracks().forEach((t) => t.stop());
    const mime = (rec.mimeType || type || "audio/webm").split(";")[0];
    const ext = mime.includes("mp4") ? "m4a" : mime.includes("ogg") ? "ogg" : "webm";
    await uploadReading(slot, new Blob(chunks, { type: mime }), `recording.${ext}`, slot.getText(), capture);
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

async function deleteTake(slot, take) {
  const who = take.reader ? `${take.reader}'s take` : "this take";
  const when = take.recorded_at ? ` from ${localTime(take.recorded_at)}` : "";
  const last = slot.reading.takes.length === 1;
  const shared = last && slot.scope !== "printing" ? ` It's the only take, shared by ${sharedBy(slot)}.` : "";
  if (!confirm(`Delete ${who}${when} (${slot.label.toLowerCase()})?${shared}`)) return;
  await api(`/api/${slot.scope}/${slot.id}/audio/${slot.key}/${take.take}`, { method: "DELETE" });
  say("Take deleted.");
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
  await prepareKeys(prints);
  if (current?.id !== card.id) return;
  flavorCounts = new Map();
  for (const p of prints) {
    const keys = new Set(faces(p).map((f, i) => flavorRef(p, f, i)?.key).filter(Boolean));
    keys.forEach((k) => flavorCounts.set(k, (flavorCounts.get(k) ?? 0) + 1));
  }
  if (printingStatus) renderFaces();
  const st = await lookup(prints.map((p) => p.id), [...new Set(prints.flatMap(oracleIds))], phraseKeys(prints));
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

// "0-rules" -> "rules", "1-name" -> "name (face 2)", "flavor-3f9a…" -> "flavor".
function readingName(key) {
  if (key.startsWith("flavor-")) return "flavor";
  const [face, slot] = key.split("-");
  return face === "0" ? slot : `${slot} (face ${Number(face) + 1})`;
}

let libraryItems = [];  // from /api/library, newest first
let libraryReader = localStorage.getItem("libraryReader") ?? "";  // Speaker filter, or ""

async function loadLibrary() {
  libraryItems = await api("/api/library");
  try {
    await resolveMany(libraryItems);
  } catch (e) {
    say(`Couldn't fetch names from Scryfall: ${e.message}`, true);
  }
  renderLibrary();
}

// The library, or with a Speaker chosen, only the cards they recorded takes for,
// listing just their readings.
function renderLibrary() {
  const ul = $("library");
  const who = readerKey(libraryReader);
  const rows = libraryItems.map((item) => {
    const keys = Object.keys(item.readings).filter((k) => !who || item.readings[k].takes.some((t) => readerKey(t.reader) === who));
    const takes = who ? keys.reduce((n, k) => n + item.readings[k].takes.filter((t) => readerKey(t.reader) === who).length, 0) : 0;
    return { item, keys, takes };
  }).filter((r) => !who || r.keys.length);

  // The RSS link follows the filter: everyone's recordings, or one reader's.
  $("feed-link").href = `/feed.xml${who ? `?reader=${encodeURIComponent(libraryReader)}` : ""}`;
  $("feed-link").title = who ? `${libraryReader}'s recordings as an RSS feed` : "Recording activity as an RSS feed";
  $("library-count").textContent = who
    ? `${rows.length} card${rows.length === 1 ? "" : "s"}, ${rows.reduce((n, r) => n + r.takes, 0)} takes (shared phrases aren't listed)`
    : "";
  if (!rows.length) {
    ul.replaceChildren(el("li", { class: "muted" }, who
      ? `No card readings by ${libraryReader} yet.`
      : "Nothing recorded yet. Look up a card to start."));
    return;
  }
  ul.replaceChildren(...rows.map(({ item, keys, takes }) => {
    const oracle = item.scope === "oracle";
    const c = (oracle ? oracleCache : cardCache).get(item.id);
    const names = [...new Set(keys.map(readingName))].join(", ");
    const where = oracle
      ? "Shared readings"
      : c && `${c.set.toUpperCase()} #${c.collector_number} · ${c.lang}`;
    return el("li", {},
      el("button", {
        type: "button",
        onclick: guard(async () => show(c ?? remember(await resolve({ id: item.id })))),
      },
        el("span", { class: "name" }, c ? (oracle ? c.name : displayName(c)) : item.id),
        el("span", { class: "meta" }, [where, names].filter(Boolean).join(" · ")),
        who
          ? readingCountBadge(takes, item.notes, `${takes} take${takes === 1 ? "" : "s"} by ${libraryReader}`)
          : readingCountBadge(keys.length, item.notes),
      ),
    );
  }));
}

function refreshLists() {
  guard(loadLibrary)();
  guard(loadActivity)();
  guard(loadReaders)();
  if (current) loadPrints(current).catch(() => {});
}

// --- recent activity -------------------------------------------------------------------------

// Recording sessions, newest first: one reader's takes on one card, less than an
// hour apart (the same as the RSS feed). Follows the Speaker filter.
const ACTIVITY_PAGE = 8;
let activity = [];
let activityShown = ACTIVITY_PAGE;

async function loadActivity() {
  const who = libraryReader;
  const items = await api(`/api/activity${who ? `?reader=${encodeURIComponent(who)}` : ""}`);
  if (who !== libraryReader) return;  // the filter changed while loading
  activity = items;
  renderActivity();
}

// "just now", "5 minutes ago", "yesterday", "3 days ago", then the date.
function timeAgo(iso) {
  const secs = (new Date(iso) - Date.now()) / 1000;
  const fmt = new Intl.RelativeTimeFormat(undefined, { numeric: "auto" });
  if (secs > -60) return "just now";
  for (const [unit, size] of [["minute", 60], ["hour", 3600], ["day", 86400]]) {
    const next = unit === "minute" ? 3600 : unit === "hour" ? 86400 : 7 * 86400;
    if (-secs < next) return fmt.format(Math.round(secs / size), unit);
  }
  return localTime(iso);
}

// A timestamp (stored in UTC) in the browser's own time zone: "Nov 30, 7:54 PM",
// with the year when it isn't this year. full=true gives the long form with the
// time zone, for tooltips: "Sunday, November 30, 2026 at 7:54:12 PM PST".
function localTime(iso, full = false) {
  if (!iso) return "";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  if (full) return d.toLocaleString(undefined, { dateStyle: "full", timeStyle: "long" });
  const year = d.getFullYear() !== new Date().getFullYear() ? { year: "numeric" } : {};
  return d.toLocaleString(undefined, { month: "short", day: "numeric", hour: "numeric", minute: "2-digit", ...year });
}

function renderActivity() {
  const ul = $("activity");
  if (!activity.length) {
    ul.replaceChildren(el("li", { class: "muted" }, libraryReader ? `No recordings by ${libraryReader} yet.` : "Nothing recorded yet."));
    $("activity-more").hidden = true;
    return;
  }
  ul.replaceChildren(...activity.slice(0, activityShown).map((a) => el("li", {},
    el("button", {
      type: "button",
      disabled: !a.printing,
      title: a.where ?? "",
      onclick: guard(async () => show(cardCache.get(a.printing) ?? remember(await resolve({ id: a.printing })))),
    },
      el("span", { class: "name" }, a.card ?? "Shared phrases"),
      el("span", { class: "meta" }, `${a.reader || "Unnamed reader"} · ${a.what.join(", ")}`),
      el("time", { class: "when muted", datetime: a.end, title: localTime(a.end, true) }, timeAgo(a.end)),
    ),
  )));
  $("activity-more").hidden = activity.length <= activityShown;
}

// --- preferred voice -------------------------------------------------------------------------

// Everyone who has recorded a take, for the Preferred voice menu. A remembered
// voice stays listed even if their takes are gone, so the choice isn't lost.
async function loadReaders() {
  const readers = await api("/api/readers");
  const names = readers.map((r) => r.reader);
  if (voice && !names.some((n) => readerKey(n) === readerKey(voice))) readers.push({ reader: voice, takes: 0 });
  $("voice").replaceChildren(
    el("option", { value: "" }, "Chosen takes"),
    ...readers.map((r) => el("option", {
      value: r.reader,
      selected: readerKey(r.reader) === readerKey(voice),
    }, `${r.reader} (${r.takes} take${r.takes === 1 ? "" : "s"})`)),
  );
  // The flavor shuffle's Voice menu too.
  const flavorSpeakers = readers.filter((r) => r.takes > 0).map((r) => r.reader);
  if (flavorReader && !flavorSpeakers.some((n) => readerKey(n) === readerKey(flavorReader))) flavorSpeakers.push(flavorReader);
  $("flavor-reader").replaceChildren(
    el("option", { value: "" }, "Anyone"),
    ...flavorSpeakers.map((n) => el("option", { value: n, selected: readerKey(n) === readerKey(flavorReader) }, n)),
  );
  // The Library's Speaker filter lists the same people (keeping a remembered one).
  const speakers = readers.filter((r) => r.takes > 0).map((r) => r.reader);
  if (libraryReader && !speakers.some((n) => readerKey(n) === readerKey(libraryReader))) speakers.push(libraryReader);
  $("library-reader").replaceChildren(
    el("option", { value: "" }, "Everyone"),
    ...speakers.map((n) => el("option", { value: n, selected: readerKey(n) === readerKey(libraryReader) }, n)),
  );
}

// --- random flavor text ----------------------------------------------------------------------

// The flavor shuffle (/flavor): a random flavor text reading with its card. "Keep
// playing" moves on to another when one ends. Recently played takes are sent back
// so the server picks something else (see random_flavor in app.py). Each reading has
// its own address, /flavor/<take>, kept in the address bar while it's showing.
let flavorRecent = [];  // take IDs, newest first
let flavorReader = localStorage.getItem("flavorReader") ?? "";
let flavorAuto = localStorage.getItem("flavorAuto") === "1";
let flavorTimer = 0;
const FLAVOR_PAUSE = 1500;  // ms between readings while keeping playing

// Opens the shuffle on a random reading, or on this take (a /flavor/<take> link).
async function openFlavor(take = null) {
  if (!closeCard()) return;
  $("flavor").hidden = false;
  history.replaceState(null, "", take ? `/flavor/${take}` : "/flavor");
  window.scrollTo({ top: 0, behavior: "smooth" });
  if (take) showFlavor(await api(`/api/flavor/${take}`), false);
  else await nextFlavor();
}

function closeFlavor() {
  clearTimeout(flavorTimer);
  if ($("flavor").hidden) return;
  $("flavor").hidden = true;
  $("flavor-audio").pause();
}

async function nextFlavor() {
  clearTimeout(flavorTimer);
  const q = new URLSearchParams();
  if (flavorReader) q.set("reader", flavorReader);
  if (flavorRecent.length) q.set("not", flavorRecent.join(","));
  showFlavor(await api(`/api/flavor/random?${q}`), true);
}

function showFlavor(f, random) {
  if ($("flavor").hidden) return;  // closed while loading
  history.replaceState(null, "", `/flavor/${f.take}`);
  $("flavor-kicker").textContent = random ? "Random flavor text" : "Flavor text";
  flavorRecent = [f.take, ...flavorRecent.filter((t) => t !== f.take)].slice(0, 20);
  const c = f.card;
  $("flavor-img").hidden = !c?.image;
  $("flavor-img").src = c?.image ?? "";
  $("flavor-img").alt = c?.name ?? "";
  $("flavor-img-link").href = c?.scryfall_uri ?? "";
  $("flavor-name").textContent = c?.name ?? "A card Scryfall couldn't find";
  $("flavor-where").textContent = [c?.where, c?.artist && `Illustrated by ${c.artist}`].filter(Boolean).join(" · ");
  $("flavor-text").textContent = f.text ?? "";
  $("flavor-credit").textContent = [f.reader ? `Read by ${f.reader}` : "Unnamed reader", f.license].filter(Boolean).join(" · ");
  $("flavor-card").hidden = !c;
  $("flavor-card").href = c ? `/card/${c.id}` : "/";
  $("flavor-card").dataset.id = c?.id ?? "";
  const audio = $("flavor-audio");
  audio.src = f.audio;
  // Browsers only play by themselves after a click on the page; otherwise, the player waits.
  audio.play().then(() => say(""), () => say("Press play to listen."));
}

$("flavor-open").addEventListener("click", guard(() => openFlavor()));
$("flavor-next").addEventListener("click", guard(nextFlavor));
$("flavor-close").addEventListener("click", goHome);
$("flavor-auto").checked = flavorAuto;
$("flavor-auto").addEventListener("change", (e) => {
  flavorAuto = e.target.checked;
  localStorage.setItem("flavorAuto", flavorAuto ? "1" : "0");
});
$("flavor-reader").addEventListener("change", (e) => {
  flavorReader = e.target.value;
  localStorage.setItem("flavorReader", flavorReader);
  flavorRecent = [];
  guard(nextFlavor)();
});
$("flavor-audio").addEventListener("ended", () => {
  if (flavorAuto && !$("flavor").hidden) flavorTimer = setTimeout(guard(nextFlavor), FLAVOR_PAUSE);
});
$("flavor-copy").addEventListener("click", guard(() => copyLink($("flavor-copy"), location.href)));
// Opens the card in the page, like the Library does; a modified click opens a tab.
$("flavor-card").addEventListener("click", (e) => {
  const id = e.currentTarget.dataset.id;
  if (!id || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
  e.preventDefault();
  guard(async () => show(await resolve({ id })))();
});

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

$("library-reader").addEventListener("change", () => {
  libraryReader = $("library-reader").value;
  if (libraryReader) localStorage.setItem("libraryReader", libraryReader);
  else localStorage.removeItem("libraryReader");
  renderLibrary();
  activityShown = ACTIVITY_PAGE;
  guard(loadActivity)();
});

$("voice").addEventListener("change", () => {
  voice = $("voice").value;
  if (voice) localStorage.setItem("voice", voice);
  else localStorage.removeItem("voice");
  if (current && printingStatus) renderFaces();
});

for (const [k, on] of Object.entries(micSettings())) {
  const box = $(`mic-${k}`);
  box.checked = on;
  box.addEventListener("change", () => {
    localStorage.setItem("mic", JSON.stringify({ ...micSettings(), [k]: box.checked }));
  });
}

for (const [k, on] of Object.entries(processSettings())) {
  const box = $(`process-${k}`);
  box.checked = on;
  box.addEventListener("change", () => {
    localStorage.setItem("process", JSON.stringify({ ...processSettings(), [k]: box.checked }));
  });
}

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

$("random").addEventListener("click", guard(async () => {
  const filter = randomFilter();
  say(filter ? `Picking a random card matching ${filter}…` : "Picking a random card…");
  const card = await randomCard();
  say("");
  await show(card);
}));

// The card's shareable address (/card/<id>), which gets a link preview with the
// card's name and readers. Falls back to showing it when the clipboard isn't
// available (e.g. a plain-HTTP local server).
$("copy-link").addEventListener("click", guard(async () => {
  if (current) await copyLink($("copy-link"), `${location.origin}/card/${current.id}`);
}));

async function copyLink(button, url) {
  try {
    await navigator.clipboard.writeText(url);
  } catch {
    prompt("Copy this link:", url);
    return;
  }
  const label = (button.dataset.label ??= button.textContent);  // a second click mustn't keep "✓ Copied"
  button.textContent = "✓ Copied";
  say(`Link copied: ${url}`);
  setTimeout(() => { button.textContent = label; }, 1500);
}

$("next").addEventListener("click", guard(async () => {
  if (!current) return;
  const button = $("next");
  button.disabled = true;  // a double click would otherwise skip a card
  try {
    say(`Finding the card after ${current.set.toUpperCase()} #${current.collector_number}…`);
    const next = await nextInSet(current);
    if (!next) {
      say(`That's the only card in ${current.set_name}.`);
      return;
    }
    say(next.wrapped ? `That was the last card in ${current.set_name}; back to the first.` : "");
    await show(next.card);
  } finally {
    button.disabled = false;
  }
}));

$("save").addEventListener("click", guard(saveNotes));
$("notes").addEventListener("input", markNotes);
$("notes").addEventListener("keydown", (e) => {
  if ((e.metaKey || e.ctrlKey) && e.key === "s") {
    e.preventDefault();
    guard(saveNotes)();
  }
});
$("refresh").addEventListener("click", () => { guard(loadLibrary)(); guard(loadActivity)(); });
$("activity-more").addEventListener("click", () => { activityShown += ACTIVITY_PAGE; renderActivity(); });

// Backup: the server hands out a short-lived link, so the browser downloads the zip
// straight to disk (a plain link can't carry the password).
$("backup-download").addEventListener("click", guard(async () => {
  const { url } = await api("/api/backup/link");
  location.href = url;  // served as an attachment, so the page stays
  say("Backup download started.");
}));

$("restore-file").addEventListener("change", guard(async () => {
  const input = $("restore-file");
  const file = input.files[0];
  input.value = "";  // so choosing the same file again fires change
  if (!file) return;
  const mode = $("restore-mode").value;
  const what = mode === "replace"
    ? `Replace ALL readings, originals and notes with the contents of ${file.name}? Anything not in the backup is deleted.`
    : `Add the readings, originals and notes from ${file.name} that aren't here yet? Nothing here is overwritten.`;
  if (!confirm(what)) return;
  say(`Restoring ${file.name}…`);
  const r = await api(`/api/backup?mode=${mode}`, {
    method: "PUT",
    headers: { "Content-Type": "application/zip" },
    body: file,
  });
  say(`Restored (${r.mode}): ${r.added} files added, ${r.skipped} already here, ${r.removed} removed.`);
  guard(loadLibrary)();
  guard(loadActivity)();
  if (current) guard(refreshStatus)();
}));
// Keep the list current while the page is open, and its "5 minutes ago"s true.
setInterval(() => { if (document.visibilityState === "visible") guard(loadActivity)(); }, 60_000);

// Closes the open card, if there is one. False if that would lose a recording
// or unsaved notes.
function closeCard() {
  if (!current) return true;
  if (recording) {
    say("Stop the current recording first.", true);
    return false;
  }
  if (notesDirty() && !confirm("Discard unsaved notes?")) return false;
  current = null;
  printingStatus = null;
  printCount = null;
  savedNotes = "";
  $("notes").value = "";
  openTakes.clear();
  openOverrides.clear();
  $("card").hidden = true;
  $("faces").replaceChildren();
  $("prints-section").hidden = true;
  $("prints").replaceChildren();
  return true;
}

// The title goes back to the start: no card open, take lists collapsed, scrolled
// to the top. In-page, so the library and settings don't reload; a modified click
// (new tab, etc.) follows the link as usual.
function goHome() {
  if (!closeCard()) return;
  closeFlavor();
  history.replaceState(null, "", "/");
  say("");
  window.scrollTo({ top: 0, behavior: "smooth" });
  $("q").focus({ preventScroll: true });
}

$("home").addEventListener("click", (e) => {
  if (e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
  e.preventDefault();
  goHome();
});
// One thing plays at a time: starting any player pauses the rest, which keep
// their place. "play" doesn't bubble, so this listens on the way down.
document.addEventListener("play", (e) => {
  for (const a of document.querySelectorAll("audio")) if (a !== e.target) a.pause();
}, true);
window.addEventListener("beforeunload", (e) => {
  if (notesDirty() || recording) e.preventDefault();
});

guard(loadSettings)();
guard(loadLibrary)();
guard(loadActivity)();
guard(loadReaders)();
// /card/<id>, or an older #<id> link.
const initial = (location.pathname.match(/^\/card\/([^/]+)$/)?.[1] ?? location.hash.slice(1)).match(UUID_EXACT);
if (initial) guard(async () => show(await resolve({ id: initial[0].toLowerCase() })))();
else if (location.pathname === "/flavor") guard(() => openFlavor())();
else if (location.pathname.startsWith("/flavor/")) guard(() => openFlavor(location.pathname.slice(8)))();
