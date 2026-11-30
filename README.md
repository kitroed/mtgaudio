# MTG Card Readings

A small local tool for recording spoken readings of Magic: The Gathering cards.
It's meant to be an audio resource for people who would rather hear a card than
read it. Card text and flavor text are recorded separately, so listeners can
hear the rules on their own or the flavor on its own.

- **Card text** is recorded once per card and shared by every printing. It's
  keyed by Scryfall's [`oracle_id`](https://scryfall.com/docs/api/cards), which
  identifies the card itself across all its printings.
- **A printing's own wording**, for an older wording or another language, can
  be recorded separately and plays instead of the shared reading for that
  printing.
- **Flavor text** differs between printings, so it's recorded per printing and
  keyed by the Scryfall ID (one printing in one language).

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

## Recording

1. Find a printing by pasting any of these into the search box:
   - a Scryfall URL, such as `https://scryfall.com/card/dom/1/karn-scion-of-urza`
   - a set code and collector number, with an optional language: `dom 1`, `war 1★ ja`, `plst XLN-123`
   - a Scryfall ID
   - a card name (fuzzy matched): `karn scion`
2. Each face of the card has a **Card text** block and, if the printing has
   flavor text, a **Flavor text** block.
   - **Shared by all printings:** the current Oracle wording (name, mana
     cost, type line, rules text, then P/T, loyalty or defense). Recording it
     covers every printing of the card.
   - **This printing only:** shown automatically when the printed card
     doesn't match Oracle. Non-English printings use the printed text from
     Scryfall. English printings use the printed text from
     [MTGJSON](https://mtgjson.com) (its `originalText`, which comes from
     Gatherer), because Scryfall only stores Oracle wording for English cards.
     A printing whose only difference is a self-reference doesn't count as
     different. Since Oracle's 2024 update, Oracle text says "this creature"
     where most older cards print the card's name. If neither has it, click **+ Add a reading of this printing's own
     wording**, edit the script to match the physical card, and record.
   - **Flavor text:** always this printing only.

   When this printing's wording differs from Oracle, or it isn't in English,
   the shared block says so and asks you to confirm before recording into it,
   so a reading of the physical card doesn't end up shared by every printing.
3. Press **Record** (your browser asks for the microphone) or **Upload** an
   existing file (mp3, m4a, ogg, opus, webm, wav or flac). The server converts
   everything to MP3 (mono, 96 kbps) so links and embeds play on any device.
   It keeps the original file alongside. Running locally without ffmpeg, files
   are stored as uploaded.

Double-faced, split, adventure and similar cards get a block for each face.

Each reading saves the exact text that was read. If the Oracle wording or the
flavor text later changes, for example after an erratum, the page warns you
and shows the old wording so you can re-record. Printing-specific readings
aren't checked this way, because a printed card's wording never changes.

Set **Reader credit** and **License** once; the browser remembers them. They're
stored with every reading you make, because CC BY attribution needs the
reader's name.

The **Printings** row shows every printing of the card with how many of its
readings are covered, such as `🎧 1/2` or `✓ 2/2`. An English printing's card
text counts as covered by the shared reading. Other languages need a reading in
their own language to count as covered. The **Library** lists everything you've
recorded. Pages are deep-linkable as `http://127.0.0.1:5050/#<scryfall-id>`.

## Storage

```
data/oracle/a/b/<oracle_id>/           shared by every printing
    0-text.mp3                         card text, current Oracle wording
    0-text.source.webm                 the original recording, before MP3 conversion
    0-text.json                        {"text", "reader", "license", "recorded_at"}
    1-text.mp3                         second face (multi-face cards)

data/printings/c/d/<scryfall_id>/      one printing
    0-text.mp3                         optional: this printing's own wording
    0-text.json
    0-flavor.mp3                       this printing's flavor text
    0-flavor.source.m4a
    0-flavor.json
    notes.md                           optional notes (pronunciations, retakes, …)
```

The `.source.*` files are the originals as recorded or uploaded. They're only
there so a reading can be re-encoded later without losing more quality, and
the app never serves them. An upload that's already MP3 is stored as is, with
no source file.

Folders are sharded by the first two characters of the ID, the way Scryfall's
image CDN does it. A reading key is `<face>-<slot>`: `face` is the index into
Scryfall's `card_faces` (always `0` for single-faced cards), and `slot` is
`text` or `flavor`. Oracle folders only hold `text`. Reversible cards are the
exception: each face has its own `oracle_id`, so each face's shared reading is
`0-text` under that face's `oracle_id`.

Every name is URL- and filesystem-safe. Back up `data/` and you have everything.

### Which reading plays for a printing

For face `i` of a printing:

- **Card text:** `printings/<scryfall_id>/<i>-text` if it exists, otherwise
  `oracle/<oracle_id>/<i>-text`.
- **Flavor text:** `printings/<scryfall_id>/<i>-flavor`.

The server applies this rule for you:

```
/api/printing/<scryfall_id>/play/0-text      card text this printing plays
/api/printing/<scryfall_id>/play/0-flavor    its flavor text
```

Each URL redirects (302) to the actual audio file, or returns 404 if nothing
is recorded yet. To find a printing's `oracle_id`, the server asks Scryfall
once per printing and remembers the answer. It's the link the page's
**🔗 Link** buttons use.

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

`<scope>` is `printing` (with a Scryfall ID) or `oracle` (with an `oracle_id`).

| Method | Path | |
|---|---|---|
| GET | `/api/<scope>/<id>` | `{scope, id, notes, readings: {"0-text": {audio, text, reader, license, recorded_at}, …}}` |
| POST | `/api/lookup` | body `{"ids": [...], "oracle_ids": [...]}` → `{"printings": {id: status}, "oracle": {oracle_id: status}}` |
| GET | `/api/library` | every printing and Oracle card with readings or notes, newest first |
| GET | `/api/<scope>/<id>/audio/<key>` | the audio file; supports Range requests, so players can seek |
| GET | `/api/printing/<id>/printed?set=<code>` | an English printing's printed wording from MTGJSON: `{"faces": [{"text", "type"}, …]}` |
| GET | `/api/printing/<id>/play/<key>` | 302 to the audio this printing plays: its own reading, else the shared Oracle one (card text only) |
| PUT | `/api/<scope>/<id>/audio/<key>` | multipart form with `audio` (file), `text`, `reader`, `license`; replaces any existing reading |
| DELETE | `/api/<scope>/<id>/audio/<key>` | removes the reading and its metadata |
| GET / PUT | `/api/<scope>/<id>/notes` | raw Markdown; PUT with a blank body deletes the notes |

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
