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

### Backup and restore

With editing unlocked, the page's footer has **Download backup** and
**Restore**. A backup is not the public **Download every reading**: it holds
everything needed to rebuild `data/`, which is every take with its original
upload, the chosen takes, and notes. It leaves out `data/cache`, which is
rebuilt as needed. It keeps each file's exact modification time, so the
Library and the feed keep their order after a restore.

Restoring checks the whole archive before it changes anything, then either:

- **merges** (the default): adds the files that are missing and never
  overwrites, so restoring the same backup twice is harmless, or
- **replaces**: makes the readings, originals and notes exactly the backup's,
  deleting anything that isn't in it.

The same from the command line, which is handy for copying the live site's
readings into a development copy:

```sh
docker exec mtg_audio flask --app app backup - > backup.zip            # on the server
curl -H "Authorization: Bearer $PASSWORD" -o backup.zip https://<host>/backup.zip   # or over HTTPS
.venv/bin/flask --app app restore backup.zip --dry-run                  # say what would change
.venv/bin/flask --app app restore backup.zip                            # merge
.venv/bin/flask --app app restore backup.zip --replace                  # replace
docker exec -i mtg_audio flask --app app restore - < backup.zip        # into the container
```

A restore through the page uploads the whole backup in one request, so your
reverse proxy has to allow a request body that large (in nginx,
`client_max_body_size`). The app itself accepts up to
`MTG_AUDIO_MAX_RESTORE_BYTES` (20 GiB). For very large backups, use the
command line.

Every take is levelled and trimmed when it's saved (see
[Levels and silence](#levels-and-silence)). To process takes saved before that
existed, or while ffmpeg was unavailable, run:

```sh
docker exec mtg_audio flask --app app normalize --dry-run   # measure, and say what would change
docker exec mtg_audio flask --app app normalize
```

It works from each take's original, keeps file modification times (so the
Library's order doesn't change), and flags very quiet takes worth
re-recording and blank ones worth deleting. It's safe to run again: processed takes are skipped. After
changing the processing settings in `app.py`, bump `PROCESS_VERSION` and run it
again, or pass `--force` to reprocess everything from the originals.

To move flavor readings made before flavor readings were shared, run:

```sh
docker exec mtg_audio flask --app app share-flavor --dry-run   # show what would move
docker exec mtg_audio flask --app app share-flavor
```

A take moves only if it was recorded from the printing's current flavor
text. It joins any takes already in the shared slot. The rest stay as
printing-only takes.

To change a reader's name on everything they've recorded (and on the takes
they chose), run:

```sh
docker exec mtg_audio flask --app app rename-reader "Sean" "Sean Lane" --dry-run
docker exec mtg_audio flask --app app rename-reader "Sean" "Sean Lane"
```

The old name matches regardless of case and spacing. If the new name already
has takes, the two merge. Each renamed take keeps its original credit in
`renamed_from`. Links with `?reader=` and browsers that remembered the old
name in a menu fall back to the usual takes.

Shared flavor readings now record the printing they were read from, so the
[flavor shuffle](#random-flavor-text) shows that card. To fill this in for takes
saved before that, run:

```sh
docker exec mtg_audio flask --app app flavor-printings --dry-run   # show what would be set
docker exec mtg_audio flask --app app flavor-printings
```

Each take gets the first printing whose flavor text matches it: the earliest
English one, otherwise the earliest in any language. It keeps file
modification times and leaves alone takes that already have a printing, so
it's safe to run again.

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
   [Which reading plays](#which-reading-plays-for-a-printing)). When the face
   has a flavor reading, tick **+ flavor** to hear the flavor text after the
   card text (`/play/<face>-all`); the browser remembers the choice, and the
   🔗 Link follows it. Below the player is a slot for each piece the face has:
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
3. Press **Record** (your browser asks for the microphone) or **Upload** an
   existing file (mp3, m4a, ogg, opus, webm, wav or flac, up to 50 MB), or
   drag the file onto the reading's box and drop it there. The
   server levels and trims it (see [Levels and silence](#levels-and-silence))
   and converts it to MP3 (mono, 128 kbps) so links and embeds play on any
   device. It keeps the original file alongside. Running locally without
   ffmpeg, files are stored as uploaded.

### Levels and silence

Readers, rooms and microphones differ, so every take is processed when it's
saved, so pieces sound alike alone and joined into a whole card. The page
records with the browser's noise suppression and echo cancellation but
without its automatic gain control, which turns a quiet microphone up while
the reader speaks, so a take (and any hum in it) gets louder as it goes.
With the password, **Recording settings** next to the reader credit turns each of
the three on or off for this browser. What the browser actually applied is
saved with the take (`"capture"`: the browser, what was asked for and what
was applied, with channels and sample rate) and shown in its Sound details.

- **High-passed** at 80 Hz, which takes out mains hum and rumble; speech
  loses about 0.3 dB.
- **Trimmed:** silence at the start and end is cut, keeping 0.15 s before the
  speech and 0.25 s after, so the pauses between joined pieces are even.
  Silence is judged after levelling to −18 LUFS, and only above 150 Hz: some
  recordings open with a low rumble that dies away before the first word, and
  it's cut with the silence, as is any burst shorter than 0.1 s at least
  0.2 s from the speech (a mouse click, a bump; a consonant sits closer to
  its word). If less than 0.3 s of sound is found (or
  a noisy recording never goes quiet), nothing is trimmed. A cut edge fades
  in over 0.1 s, or out over 0.15 s, inside the silence kept there.
- **Levelled** to −18 LUFS with one gain for the whole take. Boosts stop at
  +20 dB, so a near-silent take doesn't turn into loud hiss.
- **Lightly compressed:** a fast 3:1 compressor above −12 dBFS takes about
  3 dB off the loudest syllables.
- **Brought up to −15 LUFS**, with a limiter at −0.1 dBFS that's only there
  to stop clipping. The finished MP3 is measured, and the take is re-encoded
  if it missed the loudness by more than 0.3 LU (with the gain corrected), or
  if the encoder pushed a peak over −0.1 dBTP (with the limiter lowered by as
  much, for that take only).
- **Checked for a voice:** a take is marked **blank** if it's silent, or its
  loudest moments stay under −50 LUFS and rise less than 20 dB above its
  quiet parts (or stay under −70 whatever their shape). Loudness alone can't
  tell: with a quiet microphone and the browser's noise suppression, speech
  can measure −53 to −66, as quiet as an empty room, but it rises 26 dB or
  more above the near-silence between words; a recording with nobody
  speaking measured −55 and only 17 dB above its floor. A blank take never plays while
  the slot has a take with a voice in it, and it's left out of the activity
  feed. Right after recording one, the page offers to delete it; otherwise it
  shows "No voice?" in the takes list.

Readers who master their own recordings can switch **Level the loudness** and
**Trim the silence** off under Recording settings (both on by default; saved
in this browser, and used for uploaded files too). Without levelling, the
take is only made mono and encoded as MP3: no high-pass, gain, compressor or
limiter, so it plays as loud as it was recorded. Without trimming, nothing is
cut. It's still measured and checked for a voice. The upload's form fields
are `level` and `trim`, `0` to switch one off. The choice is saved with the
take (`"options"` under `"processing"`), and `flask normalize` keeps it when
it reprocesses the take. With the password, the same two switches in a
take's **Sound details** redo that take from its original, keeping the take.

What was done is saved with the take, under `"processing"` (and served at
`/api/<scope>/<id>/audio/<key>/<take>/info`): its measured loudness, the
levelling gain, its loudness after the compressor, the make-up gain, the
limiter's ceiling, what was trimmed, its original length, how loud its loud
and quiet parts are, whether it's blank, and the finished file's loudness and true peak
(`"output"`). `"passes"` lists each encode's make-up gain, ceiling and result;
`"stop"` says why they ended: `target`, `squash` (more gain would only have
gone into the limiter, so it backed off), `cap` (make-up gain at its +12 dB
limit), `silent`, `passes` (ran out of tries), or `unlevelled` (levelling
was switched off: one encode, as recorded). `"settings"` records the
settings used, including the ffmpeg version. The original upload is always
kept, so processing can be redone with different settings.

In the takes list, **Sound details** under each take shows this record:
loudness as recorded and finished, peak, the gains, what was trimmed, the
voice check, how many encodes it took and why it stopped, and a link to
download the original upload, untrimmed and unlevelled. A take that stopped
below the target (`squash` or `cap`) is marked **Quieter**; a louder, steadier
take would match the others better. The status and lookup responses carry
each take's `"stop"`, for that badge.

### Takes and voices

Recording into a slot that already has a reading adds another **take**;
nothing is replaced. Several people can read the same slot, and one person
can try again. Each slot plays one take: the **chosen** one if someone picked
it, otherwise the newest. Under a slot's player, **N takes** lists every take
with its reader, when it was recorded, and how its sound was processed. Times are stored in UTC and shown in
your browser's time zone; hover one for the full date, time and zone. With the password, **Use this one** makes a take
the one that plays, **Let the newest play** undoes that, and **Delete**
removes one take. Recording a new take doesn't change a choice someone has
made, so a chosen take keeps playing until someone picks another.

On a card, takes follow the card's **main voice**: whoever reads the rules
text that plays (or, before that's recorded, the name). Every slot on the
card, including shared phrases like the mana cost and type line and the
flavor text, plays the main voice's take when they've recorded one, even where
another take was chosen, so the card sounds like one person. Slots they
haven't recorded play their chosen (or newest) take. The take list marks a
take picked this way "Matches this card's voice". The same shared phrase can
therefore play in different voices on different cards.

The **Whole card** player joins the pieces in one voice when it can: if one
reader has recorded every piece, all of that reader's takes are used, trying
the main voice first. Otherwise the main voice reads every piece they've
recorded and the gaps are filled in by others.

**Preferred voice**, at the top of the page, is for listeners and needs no
password. Pick a reader, and every slot they've recorded plays their take,
including in the whole card, which then uses their voice wherever they read
every piece. Slots they haven't recorded play as usual. The browser remembers
the choice, and the page's **🔗 Link** buttons include it (`?reader=Name`).

Double-faced, split, adventure and similar cards get a block for each face.

Each reading saves the exact text that was read. If the Oracle wording later
changes, for example after an erratum, the page warns you and shows the old
wording so you can re-record. Printing-specific rules readings aren't checked
this way, because a printed card's wording never changes. Shared flavor and
phrase readings don't need the check, because they're found by their text. If
the text changes, the card just shows as needing a new reading.

Set **Reader credit** and **License** once; the browser remembers them. They're
stored with every take you make, because CC BY attribution needs the reader's
name. The reader credit is also how takes are grouped into voices, so use the
same name each time (case and spacing don't matter).

The **Printings** row shows every printing of the card with how many of its
readings are covered, such as `🎧 1/2` or `✓ 2/2`. Each face's card text
counts as covered when all its pieces are recorded. Flavor text counts as covered by a shared reading of the same
text. A non-English printing needs readings in its own language for its card
text to count as covered.

**Recent activity** lists recording sessions, newest first: who recorded what
on which card, and when ("Bloodhunter Bat · Sean Lane · name, mana cost, type
line, rules text (2 takes) · 12 minutes ago"). It's the same list as the
[activity feed](#activity-feed), refreshes every minute while the page is
open, and opens a card when clicked. Below it, the **Library** lists every card
with readings, most recently changed first (shared phrases aren't listed). The
**Speaker** menu narrows both to one reader: their sessions, and the cards they
recorded takes for with just their readings and a count of their takes. Each printing has its own page at `/card/<scryfall-id>`, which is what
the address bar shows while a card is open (older `/#<scryfall-id>` links
still work).

## Storage

```
data/oracle/a/b/<oracle_id>/           shared by every printing
    0-name/                            name
    0-rules/                           rules text, current Oracle wording
    1-name/, 1-rules/                  second face (multi-face cards)
    flavor-3f9a1c2b7d04/               a flavor text, shared by every printing that has it

data/printings/c/d/<scryfall_id>/      one printing
    0-name/, 0-rules/                  optional: this printing's own wording
    0-flavor/                          optional: this printing's own flavor reading
    notes.md                           optional notes (pronunciations, retakes, …)

data/phrases/<lang>/<kind>/3f/         shared by every card with the same text
    cost-3f9a1c2b7d04/                 kind is cost, type, pt, loyalty or defense

each slot folder (0-name/ and so on):
    20261130-201512-a1b2.mp3           a take; its ID is the UTC time it was recorded
                                       plus a random suffix, so IDs sort oldest first
    20261130-201512-a1b2.json          {"text", "reader", "license", "recorded_at", …}
    20261130-201512-a1b2.source.webm   the original recording, before MP3 conversion
    chosen.json                        optional: {"take", "by", "at"}, the take that plays

data/cache/joined/<id>.mp3             whole cards joined from their pieces
```

Every take has a `.json` with its text, credits and how it was processed (and,
for a shared reading, the `printing` it was read from), and a `.source.*`
file: the original as recorded or uploaded. Originals are kept so a take can
be processed again without losing quality; Sound details offers each one as a
download. A slot folder disappears when its
last take is deleted.

Card folders are sharded by the first two characters of the ID, the way
Scryfall's image CDN does it. A card reading's key is `<face>-<slot>`: `face`
is the index into Scryfall's `card_faces` (always `0` for single-faced cards),
and `slot` is `name`, `rules` or `flavor`. Reversible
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
  are joined in reading order with a short pause between them. Until then,
  there's no whole card.
- **The whole card with its flavor text:** the whole card as above, a
  one-second pause, then the flavor text. The flavor take is the preferred
  reader's if there is one, otherwise the card's main voice's, otherwise the
  flavor slot's usual take. If either
  part isn't recorded yet, it plays just the other.

Within the slot that plays, the take is the preferred reader's if a
`?reader=` is given and they recorded one, else the card's main voice's, else
the chosen take, else the newest, passing over blank takes (no voice found)
unless every take is blank. Joined whole cards use one voice where they can (see
[Takes and voices](#takes-and-voices)).

The server applies these rules for you:

```
/api/printing/<scryfall_id>/play/0-text      the whole card
/api/printing/<scryfall_id>/play/0-all       the whole card, then its flavor text
/api/printing/<scryfall_id>/play/0-name      one piece: name, cost, type, rules, pt, loyalty, defense
/api/printing/<scryfall_id>/play/0-flavor    its flavor text
```

Add `?reader=Name` to any of them to prefer that reader's takes. Each URL
redirects (302) to the take that plays (`/api/<scope>/<id>/audio/<key>/<take>`),
or returns 404 if nothing is recorded yet. For the whole card (with or without flavor), it redirects to
`/api/joined/<id>`, a file named by a hash of the takes that went into it. A
different take produces a new file, so joined files can be cached forever. To find a printing's `oracle_id` and texts, the server asks Scryfall
once per printing and remembers the answer until it restarts. The page's
**🔗 Link** buttons use these URLs.

## Linking and embedding

To share a card, press **📋 Copy link** next to its Scryfall link, or copy the
address bar while it's open: `/card/<scryfall-id>`.
Discord, Slack and other apps that show link previews get the card's name,
who reads it, what's recorded, its set and number, and the card image, e.g.
"Krenko, Mob Boss · Read by Dylan Kreibaum · Card text and flavor text ·
Foundations (FDN) #204". The readers named are the ones you hear by default
(see [Which reading plays](#which-reading-plays-for-a-printing)). Previews are
built by the server, because these apps don't run the page's JavaScript; old
`/#<id>` links open the card but get only the site's generic preview. Apps
cache previews, so a link shared before more was recorded may keep its old
description.

Every audio URL is public, and you can link to it or embed it directly:

```html
<audio controls preload="none"
       src="https://mtgaudio.example/api/printing/<scryfall_id>/play/0-text"></audio>
```

- **`/play/` URLs** follow the rules above, so they keep working if a
  printing-specific reading is added later, and play whichever take is
  chosen. `/api/<scope>/<id>/audio/<key>` plays a slot's chosen (or newest)
  take, and `/api/<scope>/<id>/audio/<key>/<take>` always plays that exact
  take.
- **Same URL after new takes:** `/play/` and slot URLs play the new take once
  it's the one that plays, so links never need updating.
- **Seeking works:** responses support Range requests.
- **Credit the reader:** CC BY requires it. The reader name and license for
  each take are in the JSON at `/api/<scope>/<id>`.

## Random flavor text

**🎭 Flavor** (next to 🎲 Random) opens the flavor shuffle at `/flavor`: a
random flavor text reading, with the card it's from shown large, the flavor
text, the reader and the illustrator. **Another →** picks a new one;
**Keep playing** moves on by itself when a reading ends; **Voice** plays only
one reader's. It picks from takes, not flavor texts, so a text that several
people read comes up once for each reading. It skips the last 20 it played
while there's anything else, and readings with no voice in them.

The card is the printing the reading was made from: a printing's own flavor
reading is that printing; a shared one is the printing it was read from (see
`flavor-printings` under [Deploying](#deploying)). For a two-faced card, the
image is the face with that flavor text. If Scryfall can't be reached, the
reading still plays, without the card.

Browsers only start playing by themselves after a click on the page, so
opening `/flavor` directly waits for **Play**; after that, Keep playing carries
on unattended.

## Activity feed

`/feed.xml` is an RSS feed of recent recordings, newest first, and
`/feed.xml?reader=Name` is one reader's. The **RSS** link by the Recent
activity heading follows the Speaker filter. There's one item per reader per
card, for example:

> **Krenko, Mob Boss — Dylan Kreibaum**
> Dylan Kreibaum recorded the name, mana cost, type line, rules text,
> power/toughness and flavor text for Krenko, Mob Boss (Foundations (FDN) #204).

Each item links to the card's `/card/` page and shows the card image. Shared
phrases (mana cost, type line, P/T, …) count toward a card that has that text
and was read by the same reader within the hour; any that don't fit one get a
"Shared phrases" item.

An item appears once 15 minutes have passed since its last take (`FEED_QUIET`
in `app.py`), so it's complete when it first shows up. Its ID is the reader
and the card, so when that reader comes back to the card later, records more
or deletes takes, the item updates instead of becoming a new one: a bot that
posts each new item, such as MonitoRSS in Discord, posts each reader's reading
of a card once. The feed holds the 50 most recent items. Recent activity on
the page lists each recording session as it happens.

Any feed reader can follow it. To post new recordings in a Discord channel,
point a feed bot such as MonitoRSS at it; each post's link gets the card's
preview.

## Download

`/download.zip`, linked at the bottom of the page, is every reading in one zip
(about 17 MB): each take's MP3 and its `.json`, each slot's `chosen.json`, in
the same folders as `data/`, plus:

- `README.txt`: what's inside, the folder layout, licensing and the Fan
  Content notice.
- `CREDITS.csv`: one row per take, with the card, the piece, the reader, the
  license, when it was recorded, the exact text, its file and its card page.

Original uploads, notes (which need the password) and the cache are left out.
The zip is built the first time it's asked for after a take is added,
deleted, reprocessed or chosen, kept in `data/cache/export/`, and served with
Range requests so a broken download can resume. Card names come from
Scryfall; if it can't be reached, the zip is built without them and built
again once it can.

## API

`<scope>` is `printing` (with a Scryfall ID), `oracle` (with an `oracle_id`) or
`phrase` (with a language code such as `en`). `<key>` is `0-name`, `0-rules`
or `0-flavor` for a printing; `0-name`, `0-rules` or `flavor-<hash>` for an
Oracle card; and `<kind>-<hash>` for a phrase.

| Method | Path | |
|---|---|---|
| GET | `/api/<scope>/<id>` | `{scope, id, notes, readings: {"0-rules": slot, …}}` (printing and oracle only). A slot is the take that plays by default (`take, audio, text, reader, license, recorded_at`) plus `chosen` (a take ID or null) and `takes` (every take, newest first) |
| POST | `/api/lookup` | body `{"ids": [...], "oracle_ids": [...], "phrases": {"en": [keys]}}` → `{"printings": {id: status}, "oracle": {oracle_id: status}, "phrases": {"en": {key: reading}}}` (only recorded phrases) |
| GET | `/api/library` | every printing and Oracle card with readings or notes, newest first |
| GET | `/download.zip` | every reading as MP3, with its details, `CREDITS.csv` and a README |
| GET | `/feed.xml` | RSS feed of recent recordings, one item per reader per card; `?reader=Name` for one reader's |
| GET | `/api/activity` | the same sessions as JSON, newest first: `[{id, card, where, image, printing, reader, what, takes, start, end}]`; `?reader=Name` for one reader's |
| GET | `/api/flavor/random` | a random flavor take: the take's details, `audio` (its URL) and `card` (`{id, name, where, artist, image, scryfall_uri}`, or null). `?reader=Name` for one reader's; `?not=<take>,…` (just played, newest first) to skip those while others are left |
| GET | `/api/readers` | everyone who has recorded a take, most takes first: `[{"reader", "takes"}]` |
| GET | `/api/<scope>/<id>/audio/<key>` | the take that plays (`?reader=Name` to prefer a reader); supports Range requests, so players can seek |
| GET | `/api/<scope>/<id>/audio/<key>/<take>` | one take |
| GET | `/api/<scope>/<id>/audio/<key>/<take>/info` | one take's details, with how it was processed (`processing`), how the browser recorded it (`capture`, or null) and its original upload's `type` and `bytes` (`original`, or null) |
| GET | `/api/<scope>/<id>/audio/<key>/<take>/original` | one take's original upload, as a download |
| GET | `/api/printing/<id>/printed?set=<code>` | an English printing's printed wording from MTGJSON: `{"faces": [{"text", "type"}, …]}` |
| GET | `/api/printing/<id>/play/<face>-<slot>` | 302 to the audio this printing plays: `text` (whole card), `all` (whole card, then flavor text), a piece, or `flavor`. `?reader=Name` prefers that reader's takes |
| GET | `/api/joined/<id>` | a whole card joined from its pieces (immutable) |
| PUT | `/api/<scope>/<id>/audio/<key>` | multipart form with `audio` (file), `text`, `reader`, `license`, and optionally `capture` (JSON: how the browser recorded it) `printing` (the Scryfall ID it was read from, kept for shared readings), and `level` and `trim` (`0` to switch that step off); adds a take and returns the status plus `take`, the new take's ID. For hashed keys, `text` must hash to the key |
| PUT | `/api/<scope>/<id>/audio/<key>/<take>/process` | JSON `{"level": bool, "trim": bool}`: processes the take again from its original with those steps on or off; returns its info, as `/info` does |
| PUT | `/api/<scope>/<id>/choose/<key>` | JSON `{"take": ID, "by": name}` makes that take the one that plays; `{"take": null}` lets the newest play |
| DELETE | `/api/<scope>/<id>/audio/<key>/<take>` | removes one take (and the choice, if it was the chosen one) |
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
