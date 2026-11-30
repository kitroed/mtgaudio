# MTG Card Readings

A small local tool for recording spoken readings of Magic: The Gathering cards.
It's meant to be an audio resource for people who would rather hear a card than
read it.

A card's text is recorded in pieces: **name**, **mana cost**, **type line**,
**rules text**, and **power/toughness**, **loyalty** or **defense**. The server
joins them into one recording of the whole card, and each piece can also be
played on its own. **Flavor text** is recorded separately, so listeners can
hear the rules on their own or the flavor on its own.

- **Name and rules text** are recorded once per card and shared by every
  printing. They're keyed by Scryfall's
  [`oracle_id`](https://scryfall.com/docs/api/cards), which identifies the card
  itself across all its printings. A printing in another language, or with an
  older wording, gets its own readings, which play instead.
- **Mana cost, type line and stats** repeat across thousands of cards
  (`{1}{G}`, `Creature — Elf Druid`, `2/2`). Each exact text is recorded once
  per language and shared by every card that has it.
- **Flavor text** isn't part of Oracle and can differ between printings, but
  reprints often reuse it. A flavor reading is shared by every printing of the
  card whose flavor text is the same, matched by the text itself. A printing
  can also have its own flavor reading.

Recordings are released under **CC BY-NC 4.0** by default. See
[Licensing](#licensing).

## Run

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python app.py          # http://127.0.0.1:5050
```

Environment variables:

| Variable | Default | |
|---|---|---|
| `PORT` | `5050` | |
| `MTG_AUDIO_DATA` | `./data` | where readings are stored |
| `MTG_AUDIO_LICENSE` | `CC BY-NC 4.0` | license recorded for new readings, unless the page overrides it |
| `DEBUG` | unset | `1` turns on Flask's reloader |

Run this way, the server listens on `127.0.0.1` only. Unless you set
`MTG_AUDIO_WRITE_TOKEN`, it doesn't ask for a password.

## Deploying

The app runs as one Docker container (see `Dockerfile` and
`docker-compose.yml`, which uses gunicorn) behind a reverse proxy for HTTPS.
Browsers only allow microphone recording on HTTPS pages, or on `localhost`.

1. Copy `deploy.sh.example` to `deploy.sh`, set `HOST` and `REMOTE_DIR`, and
   run `sh deploy.sh`. It rsyncs the source to the server and runs
   `docker compose up -d --build` there.
2. On the first deploy it creates `data/` and a `.env` containing a random
   `MTG_AUDIO_WRITE_TOKEN` (mode 600). Both exist only on the server, and the
   rsync excludes them, so redeploys never touch your readings or the
   password. The container refuses to start without the password.
3. Point a reverse proxy at the container's host port (8087 in
   `docker-compose.yml`) over plain HTTP, and serve HTTPS from the proxy.

**Who can do what:** anyone can browse and listen. Recording, uploading,
deleting and notes need the write password, which you enter once on the page
with **Unlock editing**. It's sent as `Authorization: Bearer <password>`. To
change it, edit `.env` on the server and run `docker compose up -d`.

Back up `data/` on the server. Everything else can be redeployed.

To convert readings saved before MP3 conversion existed (or saved while
ffmpeg was unavailable), run:

```sh
docker exec mtg_audio flask --app app transcode
```

It's safe to run again: readings that are already MP3 are skipped.

To move flavor readings made before flavor readings were shared, run:

```sh
docker exec mtg_audio flask --app app share-flavor --dry-run   # show what would move
docker exec mtg_audio flask --app app share-flavor
```

A reading moves only if it was recorded from the printing's current flavor
text and nothing is in the shared slot yet. The rest stay as printing-only
readings.

## Recording

1. Find a printing by pasting any of these into the search box:
   - a Scryfall URL, such as `https://scryfall.com/card/dom/1/karn-scion-of-urza`
   - a set code and collector number, with an optional language: `dom 1`, `war 1★ ja`, `plst XLN-123`
   - a Scryfall ID
   - a card name (fuzzy matched): `karn scion`

   Or press **🎲 Random** for a random paper card (no tokens, art cards or
   joke sets) that still needs readings. To narrow it down, type a Scryfall
   search with a filter first, such as `t:creature set:dom` or `cmc<3`.

   With a card showing, **Next in set →** moves to the next card by
   collector number, in Scryfall's set order and the same language, so you
   can work through a set card by card. After the last card it wraps around
   to the first.
2. Each face of the card has a **Card text** block and, if the printing has
   flavor text, a **Flavor text** block. The Card text block starts with a
   **Whole card** player, which plays the same audio as the face's
   `/play/<face>-text` link (see
   [Which reading plays](#which-reading-plays-for-a-printing)). Below it is a
   slot for each piece the face has:
   - **Name:** shared by every printing in English. Other languages record
     the printed name for that printing.
   - **Mana cost, Type line, Power/toughness, Loyalty, Defense:** shared by
     every card with the exact same text in the printing's language, so many
     of these are already recorded when you open a card. Mana costs appear as
     symbols (`{2}{U}{U}`); read them however sounds natural ("two, blue,
     blue").
   - **Rules text:** the current Oracle wording, shared by every printing. A
     **this printing only** slot appears automatically when the printed card
     doesn't match Oracle. Non-English printings use the printed text from
     Scryfall. English printings use the printed text from
     [MTGJSON](https://mtgjson.com) (its `originalText`, which comes from
     Gatherer), because Scryfall only stores Oracle wording for English cards.
     A printing whose only difference is a self-reference doesn't count as
     different. Since Oracle's 2024 update, Oracle text says "this creature"
     where most older cards print the card's name. If neither source has the
     printed wording, click **+ Add a reading of this printing's own rules
     text**, edit the script to match the physical card, and record. When an
     English printing's wording differs from Oracle, the shared slot says so
     and asks you to confirm before recording into it, so a reading of the
     physical card doesn't end up shared by every printing.
   - **Shared flavor text:** plays for every printing of the card with the
     same flavor text, including reprints released later. The caption says how
     many printings share it. **+ Add a reading of the flavor text for this
     printing only** records one that plays for this printing alone.
   - **Whole card:** readings of the whole card in one take, made before
     pieces existed. They appear only if one exists, and play until every
     piece is recorded.
3. Press **Record** (your browser asks for the microphone) or **Upload** an
   existing file (mp3, m4a, ogg, opus, webm, wav or flac). The server converts
   everything to MP3 (mono, 96 kbps) so links and embeds play on any device.
   It keeps the original file alongside. Running locally without ffmpeg, files
   are stored as uploaded.

Double-faced, split, adventure and similar cards get a block for each face.

Each reading saves the exact text that was read. If the Oracle wording later
changes, for example after an erratum, the page warns you and shows the old
wording so you can re-record. Printing-specific rules readings aren't checked
this way, because a printed card's wording never changes. Shared flavor and
phrase readings don't need the check, because they're found by their text. If
the text changes, the card just shows as needing a new reading.

Set **Reader credit** and **License** once; the browser remembers them. They're
stored with every reading you make, because CC BY attribution needs the
reader's name.

The **Printings** row shows every printing of the card with how many of its
readings are covered, such as `🎧 1/2` or `✓ 2/2`. Each face's card text
counts as covered when all its pieces are recorded, or when a whole-card
reading exists. Flavor text counts as covered by a shared reading of the same
text. A non-English printing needs readings in its own language for its card
text to count as covered. The **Library** lists every card with readings
(shared phrases aren't listed). Pages are deep-linkable as
`http://127.0.0.1:5050/#<scryfall-id>`.

## Storage

```
data/oracle/a/b/<oracle_id>/           shared by every printing
    0-name.mp3                         name
    0-name.source.webm                 the original recording, before MP3 conversion
    0-name.json                        {"text", "reader", "license", "recorded_at"}
    0-rules.mp3                        rules text, current Oracle wording
    1-name.mp3, 1-rules.mp3            second face (multi-face cards)
    flavor-3f9a1c2b7d04.mp3            a flavor text, shared by every printing that has it
    0-text.mp3                         the whole card in one take (from before pieces)

data/printings/c/d/<scryfall_id>/      one printing
    0-name.mp3, 0-rules.mp3            optional: this printing's own wording
    0-flavor.mp3                       optional: this printing's own flavor reading
    0-text.mp3                         optional: the whole card in one take
    notes.md                           optional notes (pronunciations, retakes, …)

data/phrases/<lang>/<kind>/3f/         shared by every card with the same text
    cost-3f9a1c2b7d04.mp3              kind is cost, type, pt, loyalty or defense
    cost-3f9a1c2b7d04.json

data/cache/joined/<id>.mp3             whole cards joined from their pieces
```

Every reading has a `.json` with its text and credits, and may have a
`.source.*` file. The `.source.*` files are the originals as recorded or
uploaded. They're only there so a reading can be re-encoded later without
losing more quality, and the app never serves them. An upload that's already
MP3 is stored as is, with no source file.

Card folders are sharded by the first two characters of the ID, the way
Scryfall's image CDN does it. A card reading's key is `<face>-<slot>`: `face`
is the index into Scryfall's `card_faces` (always `0` for single-faced cards),
and `slot` is `name`, `rules`, `flavor` or `text` (whole card). Reversible
cards are the exception: each face has its own `oracle_id`, so each face's
shared readings use face `0` under that face's `oracle_id`.

Shared flavor and phrase keys are the kind (`flavor`, `cost`, `type`, `pt`,
`loyalty`, `defense`) plus the first 12 hex characters of the SHA-256 of the
normalized text. Normalizing turns runs of whitespace and line breaks into a
single space, turns curly quotes and long dashes into plain ones, and trims
the ends. Any card can work out the key from its own text, so matches need no
lookup table. The server rejects an upload whose text doesn't hash to its key.
Flavor keys sit in the card's `oracle_id` folder, so the same quote on two
different cards stays separate. Phrases sit under the language they're spoken
in, sharded by the first two hex characters. The text hashed is exactly what
the page shows: the mana cost as symbols (`{1}{G}`), the type line, `2/2`,
`Loyalty: 3` or `Defense: 5`.

`data/cache` only holds joined audio, which is rebuilt on demand, so it's safe
to delete. Every name is URL- and filesystem-safe. Back up `data/` and you
have everything.

### Which reading plays for a printing

For face `i` of a printing:

- **Name, rules text:** `printings/<scryfall_id>/<i>-<piece>` if it exists,
  otherwise (English printings only) `oracle/<oracle_id>/<i>-<piece>`.
- **Mana cost, type line, P/T, loyalty, defense:**
  `phrases/<lang>/<kind>/…/<kind>-<hash of the text>`, in the printing's
  language.
- **Flavor text:** `printings/<scryfall_id>/<i>-flavor` if it exists,
  otherwise `oracle/<oracle_id>/flavor-<hash of face i's flavor text>`.
- **The whole card:** once every piece the face has is recorded, the pieces
  are joined in reading order with a short pause between them. Until then, a
  whole-card reading in one take: the printing's own, else the Oracle card's.
  A printing's own whole-card reading also wins over complete pieces whose
  rules text is the shared Oracle one, because it's in the printing's own
  wording.

The server applies these rules for you:

```
/api/printing/<scryfall_id>/play/0-text      the whole card
/api/printing/<scryfall_id>/play/0-name      one piece: name, cost, type, rules, pt, loyalty, defense
/api/printing/<scryfall_id>/play/0-flavor    its flavor text
```

Each URL redirects (302) to the actual audio file, or returns 404 if nothing
is recorded yet. For the whole card, it redirects to
`/api/joined/<id>`, a file named by a hash of the pieces that went into it.
Re-recording a piece produces a new file, so joined files can be cached
forever. To find a printing's `oracle_id` and texts, the server asks Scryfall
once per printing and remembers the answer until it restarts. The page's
**🔗 Link** buttons use these URLs.

## Linking and embedding

Every audio URL is public, and you can link to it or embed it directly:

```html
<audio controls preload="none"
       src="https://mtgaudio.example/api/printing/<scryfall_id>/play/0-text"></audio>
```

- **`/play/` URLs** follow the rule above, so they keep working if a
  printing-specific reading is added later. Direct file URLs
  (`/api/<scope>/<id>/audio/<key>`) always point at that exact reading.
- **Same URL after re-recording:** a new take is served at the same URL, so
  links never need updating.
- **Seeking works:** responses support Range requests.
- **Credit the reader:** CC BY requires it. The reader name and license for
  each reading are in the JSON at `/api/<scope>/<id>`.

## API

`<scope>` is `printing` (with a Scryfall ID), `oracle` (with an `oracle_id`) or
`phrase` (with a language code such as `en`). `<key>` is `0-name`, `0-rules`,
`0-flavor` or `0-text` for a printing; `0-name`, `0-rules`, `0-text` or
`flavor-<hash>` for an Oracle card; and `<kind>-<hash>` for a phrase.

| Method | Path | |
|---|---|---|
| GET | `/api/<scope>/<id>` | `{scope, id, notes, readings: {"0-rules": {audio, text, reader, license, recorded_at}, …}}` (printing and oracle only) |
| POST | `/api/lookup` | body `{"ids": [...], "oracle_ids": [...], "phrases": {"en": [keys]}}` → `{"printings": {id: status}, "oracle": {oracle_id: status}, "phrases": {"en": {key: reading}}}` (only recorded phrases) |
| GET | `/api/library` | every printing and Oracle card with readings or notes, newest first |
| GET | `/api/<scope>/<id>/audio/<key>` | the audio file; supports Range requests, so players can seek |
| GET | `/api/printing/<id>/printed?set=<code>` | an English printing's printed wording from MTGJSON: `{"faces": [{"text", "type"}, …]}` |
| GET | `/api/printing/<id>/play/<face>-<slot>` | 302 to the audio this printing plays: `text` (whole card), a piece, or `flavor` |
| GET | `/api/joined/<id>` | a whole card joined from its pieces (immutable) |
| PUT | `/api/<scope>/<id>/audio/<key>` | multipart form with `audio` (file), `text`, `reader`, `license`; replaces any existing reading. For hashed keys, `text` must hash to the key |
| DELETE | `/api/<scope>/<id>/audio/<key>` | removes the reading and its metadata |
| GET / PUT | `/api/<scope>/<id>/notes` | raw Markdown; PUT with a blank body deletes the notes (printing and oracle only) |

The read routes send CORS headers for `https://scryfall.com`, so a userscript
running on Scryfall (which knows both IDs for the card on screen) could look up
and play readings. Writes use PUT and DELETE, and the server never approves
those for other origins, so other sites can't change your files.

## Licensing

This project has three layers, each under its own terms:

- **The code** (this repository) is under the [MIT License](LICENSE). It
  covers the software only, not the recordings or the card text.
- **Your recordings.** A CC BY-NC 4.0 license covers your performance: the
  audio you record. It doesn't change who owns the words being read.
- **Card text.** Card names, rules text and flavor text are © Wizards of the
  Coast. Publishing readings of them relies on Wizards'
  [Fan Content Policy](https://company.wizards.com/en/legal/fancontentpolicy).
  That policy requires the content to be free to access, and it requires a
  notice like: *"MTG Card Readings is unofficial Fan Content permitted under
  the Fan Content Policy. Not approved/endorsed by Wizards. Portions of the
  materials used are property of Wizards of the Coast. ©Wizards of the Coast
  LLC."* CC BY-NC is compatible with this because both rule out commercial
  use, but check the current policy before you publish.
- **Scryfall data.** Card data comes from the
  [Scryfall API](https://scryfall.com/docs/api). Their terms ask you not to
  paywall it and not to imply Scryfall endorses your project.
- **MTGJSON data.** The printed wording of English printings comes from
  [MTGJSON](https://mtgjson.com). The server downloads one set file the first
  time a card from that set is viewed, and keeps only the printed wording in
  memory.
