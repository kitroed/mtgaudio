"""Audio readings of Magic card text, keyed by Scryfall IDs.

A card's text is recorded in pieces: name, mana cost, type line, rules text,
and power/toughness, loyalty or defense. Flavor text is recorded separately.
Three scopes, each holding "slots" (one per thing to read):

    data/oracle/a/b/<oracle_id>/      shared by every printing of a card
        0-name/                       name (English)
        0-rules/                      rules text in current Oracle wording
        1-name/, 1-rules/             second face, for multi-face cards
        flavor-3f9a1c2b7d04/          a flavor text, shared by every printing
                                      that has it (key = hash of the text)

    data/printings/c/d/<scryfall_id>/ one printing (set + number + language)
        0-name/, 0-rules/             optional: this printing's own wording
                                      (other languages, older wordings)
        0-flavor/                     optional: this printing's own flavor reading
        notes.md                      optional free-form notes

    data/phrases/<lang>/<kind>/3f/<kind>-3f9a1c2b7d04/
                                      mana cost, type line, P/T, loyalty or defense,
                                      shared by every card with that exact text in
                                      that language (key = kind + hash of the text)

Each slot folder holds takes, possibly by different readers:

        20261130-201512-a1b2.mp3      a take (ID = UTC time recorded + random suffix)
        20261130-201512-a1b2.json     what was read, who read it, license, when
        20261130-201512-a1b2.source.webm   the upload, before conversion to MP3
        chosen.json                   optional: {"take": ID}, the take that plays

A slot plays its chosen take, else its newest. Takes with no voice in them ("blank":
see level_and_trim) are passed over unless every take is blank. A listener can prefer a reader
(?reader=Name on play and audio links): their take wins wherever they recorded one.
On a card, every slot (shared phrases and flavor included) then prefers the card's
main voice, the reader of its rules text, so the card sounds like one person.

Card-scope keys are "<face>-<slot>": face is the index into Scryfall's
card_faces (0 for single-faced cards). Hashed keys (flavor and phrases) come
from text_key().

Resolving what to play for face i of a printing (face_refs):
    each piece = printing "<i>-<piece>", else oracle "<i>-<piece>" (English only);
                 phrases: phrase "<kind>-<hash>" in the printing's language
    flavor     = printing "<i>-flavor", else oracle "flavor-<hash>"
    whole card ("<i>-text") = the pieces joined, once every piece is recorded
                 (in one voice where possible; see one_voice)
    card + flavor ("<i>-all") = the whole card, a longer pause, then the flavor text
"""

import csv
import hashlib
import hmac
import html
import io
import json
import os
import random
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from functools import lru_cache
from pathlib import Path

import click
from flask import Flask, Response, abort, redirect, request, send_from_directory, url_for
from werkzeug.exceptions import HTTPException
from werkzeug.middleware.proxy_fix import ProxyFix

ROOT = Path(__file__).resolve().parent
DATA = Path(os.environ.get("MTG_AUDIO_DATA", ROOT / "data")).resolve()
DEFAULT_LICENSE = os.environ.get("MTG_AUDIO_LICENSE", "CC BY-NC 4.0")

# Password for anything that changes data (and for reading notes). Unset means
# open, which is only meant for running locally on 127.0.0.1.
WRITE_TOKEN = os.environ.get("MTG_AUDIO_WRITE_TOKEN", "")
if os.environ.get("MTG_AUDIO_REQUIRE_TOKEN") and not WRITE_TOKEN:
    sys.exit("MTG_AUDIO_WRITE_TOKEN must be set (MTG_AUDIO_REQUIRE_TOKEN is on)")

SCOPE_DIRS = {"printing": "printings", "oracle": "oracle", "phrase": "phrases"}
CARD_SCOPES = ("printing", "oracle")
SCOPE = "<any(printing, oracle, phrase):scope>"
CARD_SCOPE = "<any(printing, oracle):scope>"
# Pieces of a card's text, in reading order. Name and rules are per card; the
# rest repeat across many cards, so they're "phrases", shared by exact text.
PIECES = ("name", "cost", "type", "rules", "pt", "loyalty", "defense")
PHRASE_KINDS = ("cost", "type", "pt", "loyalty", "defense")
KEY_RES = {
    "printing": re.compile(r"[0-9]-(?:name|rules|flavor)"),
    "oracle": re.compile(r"[0-9]-(?:name|rules)|flavor-[0-9a-f]{12}"),
    "phrase": re.compile(rf"(?:{'|'.join(PHRASE_KINDS)})-[0-9a-f]{{12}}"),
}
KEY_HINTS = {
    "printing": '"0-name", "0-rules" or "0-flavor"',
    "oracle": '"0-name", "0-rules" or "flavor-<12 hex>"',
    "phrase": '"<cost|type|pt|loyalty|defense>-<12 hex>"',
}
HASHED_KEY_RE = re.compile(r"([a-z]+)-([0-9a-f]{12})")  # key derived from the text read
LANG_RE = re.compile(r"[a-z]{2,3}")  # Scryfall language codes: en, ja, zhs, …
TAKE_RE = re.compile(r"[0-9]{8}-[0-9]{6}-[0-9a-f]{4}")  # 20261130-201512-a1b2
CHOSEN = "chosen.json"
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
AUDIO_TYPES = {
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".mp4": "audio/mp4",
    ".ogg": "audio/ogg",
    ".opus": "audio/ogg",
    ".webm": "audio/webm",
    ".wav": "audio/wav",
    ".flac": "audio/flac",
}
META_LIMITS = {"text": 20_000, "reader": 200, "license": 100, "capture": 2000}

# Readings are converted to MP3 so links and embeds play everywhere (webm and
# ogg don't, on some devices). The upload is kept as <take>.source.<ext> so it can
# be re-encoded later. Without ffmpeg (e.g. running locally), uploads are stored
# as they are.
FFMPEG = shutil.which("ffmpeg")
MP3_ARGS = ["-vn", "-ac", "1", "-ar", "44100", "-c:a", "libmp3lame", "-b:a", "128k"]  # mono speech; at 96k the encoder pushed peaks up to 0.9 dB past the limiter
FFMPEG_TIMEOUT = 300
MAX_UPLOAD_BYTES = 50 * 1024 * 1024
MAX_NOTES_BYTES = 1024 * 1024
MAX_LOOKUP_IDS = 1000

# Read-only requests (GET, and POST /api/lookup) may come from scryfall.com, e.g.
# a future userscript. Writes use PUT/DELETE, which need a CORS preflight we never
# approve, so other sites can't change your files.
CORS_ORIGIN = "https://scryfall.com"

app = Flask(__name__, static_folder=str(ROOT / "static"), static_url_path="/static")
# Behind the HTTPS proxy: take the scheme and host it says the visitor used, so
# absolute URLs (the RSS feed's links) come out as https://<public host>/….
app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1, x_host=1)
app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_BYTES
# Make browsers revalidate the page and its JS/CSS, so a redeploy takes effect on reload.
app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 0


# --- helpers -----------------------------------------------------------------

def valid_id(sid: str) -> str:
    """Normalize and validate a Scryfall or Oracle ID. This is what keeps paths safe."""
    sid = sid.lower()
    if not UUID_RE.fullmatch(sid):
        abort(400, description="not a Scryfall UUID")
    return sid


def valid_sid(scope: str, sid: str) -> str:
    """A card scope's ID is a UUID; a phrase scope's is the language it's spoken in."""
    if scope != "phrase":
        return valid_id(sid)
    sid = sid.lower()
    if not LANG_RE.fullmatch(sid):
        abort(400, description="not a Scryfall language code")
    return sid


def valid_key(scope: str, key: str) -> str:
    if not KEY_RES[scope].fullmatch(key):
        abort(400, description=f"{scope} reading must look like {KEY_HINTS[scope]}")
    return key


# Shared flavor readings and phrases are keyed by a hash of their text, so every
# card with the same text finds the same reading. Normalizing first means line
# breaks, spacing and quote/dash styles don't matter. Mirrors textKey() in
# static/app.js; change both together.
TEXT_SPACE_RE = re.compile(r"[ \t\r\n\u00a0]+")
TEXT_CHARS = str.maketrans({"\u2014": "-", "\u2013": "-", "\u201c": '"', "\u201d": '"', "\u2018": "'", "\u2019": "'"})


def text_key(kind: str, text: str) -> str:
    norm = TEXT_SPACE_RE.sub(" ", unicodedata.normalize("NFC", text).translate(TEXT_CHARS)).strip(" ")
    return f"{kind}-" + hashlib.sha256(norm.encode("utf-8")).hexdigest()[:12]


def flavor_key(text: str) -> str:
    return text_key("flavor", text)


def scope_dir(scope: str, sid: str) -> Path:
    """A card's folder (printing or oracle scope)."""
    return DATA / SCOPE_DIRS[scope] / sid[0] / sid[1] / sid


def reading_dir(scope: str, sid: str, key: str) -> Path:
    """The folder a reading's files live in.

    Phrases are sharded by language, kind and hash: phrases/en/cost/3f/cost-3f9a….mp3
    """
    if scope == "phrase":
        kind, digest = key.split("-")
        return DATA / SCOPE_DIRS[scope] / sid / kind / digest[:2]
    return scope_dir(scope, sid)


def audio_files(folder: Path, key: str) -> list[Path]:
    return [p for ext in AUDIO_TYPES if (p := folder / f"{key}{ext}").is_file()]


def read_meta(path: Path) -> dict:
    try:
        meta = json.loads(path.read_text(encoding="utf-8"))
        return meta if isinstance(meta, dict) else {}
    except (OSError, ValueError):
        return {}


def reader_key(name: str) -> str:
    """How reader names are matched: case and spacing don't matter."""
    return " ".join(name.split()).casefold()


@dataclass(frozen=True)
class Take:
    """One recording in a slot."""
    id: str
    path: Path  # the audio
    meta: dict

    @property
    def reader(self) -> str:
        return reader_key(self.meta.get("reader") or "")

    @property
    def blank(self) -> bool:
        """No voice found in it (see level_and_trim): it never plays over a take with one."""
        return bool((self.meta.get("processing") or {}).get("blank"))

    def info(self) -> dict:
        return {
            "take": self.id,
            "audio": self.path.name,
            "text": self.meta.get("text"),
            "reader": self.meta.get("reader"),
            "license": self.meta.get("license"),
            "recorded_at": self.meta.get("recorded_at"),
            "blank": self.blank,
            "stop": (self.meta.get("processing") or {}).get("stop"),  # see process_audio
        }


@dataclass(frozen=True)
class Slot:
    """The takes recorded for one thing to read, and which one plays."""
    takes: tuple[Take, ...]  # newest first, never empty
    chosen: str | None       # a take ID in takes, or None

    def playable(self) -> tuple[Take, ...]:
        """The takes that can play: those with a voice in them, or all of them if none has."""
        return tuple(t for t in self.takes if not t.blank) or self.takes

    def default(self) -> Take:
        """What plays for listeners without a preferred reader: chosen, else newest (of playable())."""
        takes = self.playable()
        return next((t for t in takes if t.id == self.chosen), takes[0])

    def by(self, reader: str) -> Take | None:
        """This reader's take (reader_key form): the chosen one if it's theirs, else their newest (of playable())."""
        mine = [t for t in self.playable() if reader and t.reader == reader]
        return next((t for t in mine if t.id == self.chosen), mine[0] if mine else None)

    def pick(self, reader: str = "", main: str = "") -> Take:
        """The preferred reader's take, else the card's main voice's (see face_main_voice), else default()."""
        return self.by(reader) or self.by(main) or self.default()

    def readers(self) -> set[str]:
        return {t.reader for t in self.takes}

    def info(self) -> dict:
        """The default take's details at the top level, plus every take."""
        return {**self.default().info(), "chosen": self.chosen, "takes": [t.info() for t in self.takes]}


def slot_dir(scope: str, sid: str, key: str) -> Path:
    return reading_dir(scope, sid, key) / key


def load_slot(folder: Path) -> Slot | None:
    """A slot's takes, or None when it has none."""
    takes: dict[str, Take] = {}
    if folder.is_dir():
        for path in sorted(folder.iterdir()):
            if path.suffix in AUDIO_TYPES and TAKE_RE.fullmatch(path.stem) and path.stem not in takes:
                takes[path.stem] = Take(path.stem, path, read_meta(folder / f"{path.stem}.json"))
    if not takes:
        return None
    chosen = read_meta(folder / CHOSEN).get("take")
    return Slot(tuple(sorted(takes.values(), key=lambda t: t.id, reverse=True)),
                chosen if chosen in takes else None)


def status(scope: str, sid: str) -> dict:
    """Every slot with takes in a card's folder (printing or oracle scope)."""
    folder = scope_dir(scope, sid)
    readings = {}
    if folder.is_dir():
        for path in sorted(folder.iterdir()):
            if path.is_dir() and KEY_RES[scope].fullmatch(path.name) and (slot := load_slot(path)):
                readings[path.name] = slot.info()
    return {"scope": scope, "id": sid, "notes": (folder / "notes.md").is_file(), "readings": readings}


def scope_status(scope: str, sid: str, key: str) -> dict:
    """What a write returns: the card's status, or for a phrase, that phrase."""
    if scope == "phrase":
        return {"scope": scope, "id": sid, "readings": phrase_status(sid, [key])}
    return status(scope, sid)


def phrase_status(lang: str, keys: list[str]) -> dict:
    """The recorded ones among some phrase slots: {key: slot info}."""
    found = {}
    for key in keys:
        if slot := load_slot(slot_dir("phrase", lang, key)):
            found[key] = slot.info()
    return found


def atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
    try:
        os.fchmod(fd, 0o644)  # mkstemp makes files 0600; readings aren't secret
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def source_files(folder: Path, key: str) -> list[Path]:
    return [p for ext in AUDIO_TYPES if (p := folder / f"{key}.source{ext}").is_file()]


# Every take is levelled and trimmed as it's saved, so pieces by different readers
# and microphones sound alike, alone or joined. Bump PROCESS_VERSION when this
# changes; `flask normalize` reprocesses older takes from their originals.
# A reader who levels their own recordings can switch levelling off, and trimming,
# per take (PROCESS_OPTIONS): the take is then only made mono and encoded as MP3.
#
# The chain: mono, trim the silence, level to PRE_LUFS, a light compressor that takes
# a few dB off the loudest syllables, then make-up gain to TARGET_LUFS and a limiter
# that only stops clipping. The finished MP3 is measured, and the make-up gain (and,
# if the encoder pushed a peak over the ceiling, the limiter) corrected and the take
# re-encoded until it lands on the target.
PROCESS_VERSION = 7
PROCESS_OPTIONS = ("level", "trim")  # steps a take can switch off; both on unless it does
TARGET_LUFS = -15.0       # finished loudness
CEILING_DBTP = -0.1       # finished peak: the limiter is there to stop clipping, not to add loudness
PRE_LUFS = -18.0          # level going into the compressor, so its threshold means the same for every take
MAX_GAIN_DB = 20.0        # most the levelling boosts, so a near-silent take doesn't become loud hiss
MAX_MAKEUP_DB = 12.0      # most the make-up gain adds on top
COMPRESSOR = "acompressor=threshold=0.2512:ratio=3:attack=2:release=80:knee=4:detection=peak"  # -12 dBFS, 3:1
LOUDNESS_TOLERANCE = 0.3  # LU either side of the target that's close enough
MAX_PASSES = 5            # encodes to try reaching it
MIN_RESPONSE = 0.5        # if a boost raises the loudness by less than this share of it,
                          # the limiter is absorbing the rest: stop rather than squash
SILENCE_DB = -45          # at PRE_LUFS, quieter than this counts as silence
# Speech is found in this band only: some recordings open with low rumble (40-150 Hz)
# that dies away before the first word, and has next to nothing above it.
SPEECH_BAND = "highpass=f=150,highpass=f=150"
KEEP_BEFORE, KEEP_AFTER = 0.15, 0.25  # seconds of silence kept around the speech
FADE_IN, FADE_OUT = 0.1, 0.15         # seconds faded at a trimmed edge, inside the silence kept there,
                                      # so what's left of any room noise doesn't start or stop abruptly
MIN_SPEECH = 0.3          # find less sound than this and nothing is trimmed
CLICK_MAX = 0.1           # a burst of sound shorter than this, at least CLICK_GAP from any longer
CLICK_GAP = 0.2           # one, is a click or bump, not speech (a consonant sits closer to its
                          # word): it isn't where speech starts or ends, so it's cut with the silence
# A take with no voice in it is flagged "blank". Loudness alone can't tell: a quiet microphone
# with the browser's noise suppression gives speech as quiet as an empty room's hiss (loud parts
# -53 to -66 LUFS), but speech rises well above its own floor (26 dB or more) and hiss doesn't
# (a blank take: 17 dB). So a take is blank if it's quiet and flat, or quieter still.
NO_VOICE_LUFS = -50.0     # loud parts quieter than this, and
VOICE_RISE_DB = 20.0      # less than this above the quiet parts: no voice
NOTHING_LUFS = -70.0      # loud parts quieter than this: no voice, whatever their shape
MONO = "aresample=48000,aformat=channel_layouts=mono"  # measure what's played: mono
HIGHPASS = "highpass=f=80,highpass=f=80"  # takes out mains hum (50/60 Hz) and rumble; speech loses ~0.3 dB


@lru_cache(maxsize=None)
def ffmpeg_version() -> str | None:
    if not FFMPEG:
        return None
    out = subprocess.run([FFMPEG, "-version"], capture_output=True, timeout=30).stdout.decode(errors="replace")
    return m[1] if (m := re.match(r"ffmpeg version (\S+)", out)) else None


def process_settings() -> dict:
    """The settings a take is processed with, saved with it so it's clear later what was done."""
    return {
        "ffmpeg": ffmpeg_version(), "highpass": HIGHPASS, "target_lufs": TARGET_LUFS, "ceiling_dbtp": CEILING_DBTP,
        "pre_lufs": PRE_LUFS, "max_gain_db": MAX_GAIN_DB, "max_makeup_db": MAX_MAKEUP_DB,
        "compressor": COMPRESSOR, "tolerance_lu": LOUDNESS_TOLERANCE, "max_passes": MAX_PASSES,
        "min_response": MIN_RESPONSE, "silence_db": SILENCE_DB, "speech_band": SPEECH_BAND,
        "keep": [KEEP_BEFORE, KEEP_AFTER], "fade": [FADE_IN, FADE_OUT],
        "min_speech": MIN_SPEECH, "click_max": CLICK_MAX, "click_gap": CLICK_GAP, "no_voice_lufs": NO_VOICE_LUFS,
        "voice_rise_db": VOICE_RISE_DB, "nothing_lufs": NOTHING_LUFS, "mp3": " ".join(MP3_ARGS),
    }


def ffmpeg_log(src: Path, graph: str) -> str:
    """Run src through a filter graph, discarding the audio; returns ffmpeg's log."""
    return subprocess.run(
        [FFMPEG, "-nostdin", "-hide_banner", "-i", str(src), "-af", graph, "-f", "null", "-"],
        check=True, capture_output=True, timeout=FFMPEG_TIMEOUT,
    ).stderr.decode(errors="replace")


def measure_loudness(src: Path, chain: str = "") -> tuple[float | None, float | None, float | None, float | None]:
    """src's integrated loudness in LUFS (None if silent), true peak in dBTP, and how
    loud its loud and quiet parts are (the 95th and 10th percentiles of its momentary
    loudness, in LUFS; None if there's nothing to measure), after an optional filter chain."""
    log = ffmpeg_log(src, f"{MONO},{chain + ',' if chain else ''}ebur128=peak=true")
    log, summary = log.rsplit("Summary:", 1) if "Summary:" in log else (log, "")
    i = re.search(r"I:\s+(-?[\d.]+) LUFS", summary)
    tp = re.search(r"Peak:\s+(-?[\d.]+|-inf) dBFS", summary)
    loudness = float(i[1]) if i and float(i[1]) > -69.9 else None  # ebur128 says -70 for silence
    # ebur128 logs the momentary loudness every 0.1 s; -120 and below means nothing yet
    momentary = sorted(v for m in re.findall(r"\bM:\s*(-?[\d.]+)", log) if (v := float(m)) > -120)
    loud_parts = round(momentary[int(len(momentary) * 0.95)], 1) if momentary else None
    quiet_parts = round(momentary[int(len(momentary) * 0.10)], 1) if momentary else None
    return loudness, round(float(tp[1]), 2) if tp else None, loud_parts, quiet_parts


def level_and_trim(src: Path) -> dict:
    """How to process a take: its loudness, the levelling gain, and where its sound starts and ends.

    {"version", "loudness" (LUFS, or None if silent), "loud_parts" and "quiet_parts"
    (see measure_loudness), "blank" (no voice in it: see NO_VOICE_LUFS),
    "gain_db" (to PRE_LUFS), "trim": [start, end] in seconds, or None if nothing is
    trimmed, "duration"}. Raises CalledProcessError or TimeoutExpired on audio ffmpeg can't read.
    """
    loudness, _, loud_parts, quiet_parts = measure_loudness(src)
    blank = loudness is None or loud_parts is None or loud_parts < NOTHING_LUFS or (
        loud_parts < NO_VOICE_LUFS and loud_parts - quiet_parts < VOICE_RISE_DB)
    gain = round(min(PRE_LUFS - loudness, MAX_GAIN_DB), 2) if loudness is not None else 0.0

    log = ffmpeg_log(src, f"{MONO},volume={gain}dB,{SPEECH_BAND},silencedetect=noise={SILENCE_DB}dB:d=0.1")
    times = re.findall(r"time=(\d+):(\d+):([\d.]+)", log)
    duration = int(times[-1][0]) * 3600 + int(times[-1][1]) * 60 + float(times[-1][2]) if times else None
    starts = [float(x) for x in re.findall(r"silence_start: (-?[\d.]+)", log)]
    ends = [float(x) for x in re.findall(r"silence_end: (-?[\d.]+)", log)]
    trim = None
    if duration:
        quiet = sorted((a, ends[n] if n < len(ends) else duration) for n, a in enumerate(starts))
        sounds, at = [], 0.0  # the runs of sound between the silences
        for a, b in quiet:
            if a > at:
                sounds.append((at, a))
            at = max(at, b)
        if at < duration:
            sounds.append((at, duration))
        long = [(a, b) for a, b in sounds if b - a >= CLICK_MAX]
        if long:
            sounds = [(a, b) for a, b in sounds
                      if min(max(c - b, a - d, 0.0) for c, d in long) < CLICK_GAP]
        sound_from, sound_to = (sounds[0][0], sounds[-1][1]) if sounds else (0.0, 0.0)
        if sound_to - sound_from >= MIN_SPEECH:
            start, end = max(0.0, sound_from - KEEP_BEFORE), min(duration, sound_to + KEEP_AFTER)
            if start > 0.01 or end < duration - 0.01:
                trim = [round(start, 3), round(end, 3)]
    return {"version": PROCESS_VERSION, "loudness": loudness, "loud_parts": loud_parts,
            "quiet_parts": quiet_parts, "blank": blank,
            "gain_db": gain, "trim": trim, "duration": round(duration, 3) if duration else None}


def limiter(ceiling_db: float) -> str:
    """A limiter at this ceiling, run at 4x the sample rate so it catches peaks between samples."""
    return f"aresample=192000,alimiter=limit={10 ** (ceiling_db / 20):.4f}:level=0,aresample=48000"


def process_audio(data: bytes, ext: str, workdir: Path, options: dict | None = None) -> tuple[bytes, dict]:
    """Level, trim, compress and encode a take as MP3 (see PROCESS_VERSION).

    options ({"level": bool, "trim": bool}, both True if left out) switches steps
    off. Without levelling the take is encoded once as recorded, made mono but
    otherwise unchanged: no high-pass, gain, compressor or limiter ("stop":
    "unlevelled"). Without trimming, "trim" is None. It's still measured, and
    checked for a voice, either way.

    Returns (mp3, info): level_and_trim()'s info plus "compressed_loudness" (after
    the compressor, before make-up gain), "makeup_db", "ceiling_db" (the limiter's),
    "output": {"loudness", "true_peak"} of the finished MP3, "passes" (each encode's
    make-up gain, ceiling and result), "stop" (why the passes ended: "target",
    "squash" (more gain would only have gone into the limiter), "cap" (at
    MAX_MAKEUP_DB), "silent", or "passes" (ran out)) and "settings" (process_settings()).
    Raises CalledProcessError/TimeoutExpired on bad input.
    """
    options = {k: bool((options or {}).get(k, True)) for k in PROCESS_OPTIONS}
    with tempfile.TemporaryDirectory(dir=workdir, prefix=".tmp-") as tmp:
        src, out = Path(tmp) / f"in{ext}", Path(tmp) / "out.mp3"
        src.write_bytes(data)
        info = level_and_trim(src)
        info["options"] = options
        if not options["trim"]:
            info["trim"] = None
        if not options["level"]:
            info["gain_db"] = 0.0
        trim = ""
        if info["trim"]:
            start, end = info["trim"]
            trim = f"atrim=start={start}:end={end},asetpts=PTS-STARTPTS,"
            # Fade only an edge that was cut: only there is all of KEEP_BEFORE/AFTER silence.
            if start > 0.01:
                trim += f"afade=t=in:d={FADE_IN},"
            if info["duration"] and end < info["duration"] - 0.01:
                trim += f"afade=t=out:st={end - start - FADE_OUT:.3f}:d={FADE_OUT},"
        if not options["level"]:
            subprocess.run(
                [FFMPEG, "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-i", str(src),
                 "-af", f"{MONO},{trim}anull", *MP3_ARGS, str(out)],
                check=True, capture_output=True, timeout=FFMPEG_TIMEOUT,
            )
            loudness, peak, *_ = measure_loudness(out)
            info.update(compressed_loudness=None, makeup_db=0.0, ceiling_db=None,
                        output={"loudness": loudness, "true_peak": peak},
                        passes=[{"makeup_db": 0.0, "ceiling_db": None, "loudness": loudness, "true_peak": peak}],
                        stop="unlevelled", settings=process_settings())
            return out.read_bytes(), info
        chain = f"{MONO},{HIGHPASS},{trim}volume={info['gain_db']}dB"
        sound = info["loudness"] is not None
        makeup, ceiling, compressed = 0.0, CEILING_DBTP, None
        if sound:
            chain += f",{COMPRESSOR}"
            compressed, *_ = measure_loudness(src, chain)
            makeup = min(TARGET_LUFS - compressed, MAX_MAKEUP_DB) if compressed is not None else 0.0
        passes = []    # {"makeup_db", "ceiling_db", "loudness", "true_peak"}, each encode
        settled = None  # why the loudness is as close as it'll get: "squash" or "cap"
        stop = "passes"
        for _ in range(MAX_PASSES):
            subprocess.run(
                [FFMPEG, "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-i", str(src),
                 "-af", f"{chain},volume={makeup:.2f}dB,{limiter(ceiling)}", *MP3_ARGS, str(out)],
                check=True, capture_output=True, timeout=FFMPEG_TIMEOUT,
            )
            loudness, peak, *_ = measure_loudness(out)
            passes.append({"makeup_db": round(makeup, 2), "ceiling_db": round(ceiling, 2),
                           "loudness": loudness, "true_peak": peak})
            silent = not sound or loudness is None
            loud_ok = settled or silent or abs(TARGET_LUFS - loudness) <= LOUDNESS_TOLERANCE
            peak_ok = peak is None or peak <= CEILING_DBTP + 0.05
            if loud_ok and peak_ok:
                stop = settled or ("silent" if silent else "target")
                break
            if not peak_ok:
                ceiling -= peak - CEILING_DBTP  # the encoder overshot: lower the limiter by as much
            if loud_ok:
                continue
            slope = 1.0  # loudness gained per dB of make-up gain
            if len(passes) >= 2 and (dm := passes[-1]["makeup_db"] - passes[-2]["makeup_db"]):
                slope = (passes[-1]["loudness"] - passes[-2]["loudness"]) / dm
            if loudness < TARGET_LUFS and slope < MIN_RESPONSE:
                makeup, settled = passes[-2]["makeup_db"], "squash"  # back off to the last gain that mostly got through
            elif loudness < TARGET_LUFS and makeup >= MAX_MAKEUP_DB:
                settled = "cap"
                if peak_ok:
                    stop = settled
                    break
            else:
                # The limiter absorbs part of any boost, so step by the measured response.
                makeup = min(makeup + (TARGET_LUFS - loudness) / max(slope, MIN_RESPONSE), MAX_MAKEUP_DB)
        info["compressed_loudness"] = compressed
        info["makeup_db"] = round(makeup, 2)
        info["ceiling_db"] = round(ceiling, 2)
        info["output"] = {"loudness": loudness, "true_peak": peak}
        info["passes"] = passes
        info["stop"] = stop
        info["settings"] = process_settings()
        return out.read_bytes(), info


def store_audio(folder: Path, key: str, data: bytes, ext: str, options: dict | None = None) -> dict | None:
    """Save a take: levelled and trimmed MP3 when ffmpeg is available, keeping the
    upload as <key>.source.<ext>, and drop older formats. Returns the processing
    info (see process_audio, which options goes to), or None without ffmpeg (stored as uploaded).
    """
    folder.mkdir(parents=True, exist_ok=True)
    source = info = None
    if FFMPEG:
        mp3, info = process_audio(data, ext, folder, options)  # first, so bad input fails before anything changes
        source = folder / f"{key}.source{ext}"
        atomic_write(source, data)
        data, ext = mp3, ".mp3"
    atomic_write(folder / f"{key}{ext}", data)
    for old in audio_files(folder, key):
        if old.suffix != ext:
            old.unlink(missing_ok=True)
    for old in source_files(folder, key):
        if old != source:
            old.unlink(missing_ok=True)
    return info


def prune(folder: Path) -> None:
    """Remove an empty folder, and the empty folders above it, up to its scope's folder."""
    path = folder
    while path.parent != DATA and DATA in path.parents:
        try:
            path.rmdir()
        except OSError:
            return
        path = path.parent


def new_take_id(when: datetime) -> str:
    return when.astimezone(timezone.utc).strftime("%Y%m%d-%H%M%S-") + secrets.token_hex(2)


def reader_param() -> str:
    """The listener's preferred reader (?reader=), in reader_key form."""
    reader = request.args.get("reader", "")
    if len(reader) > META_LIMITS["reader"]:
        abort(400, description="reader is too long")
    return reader_key(reader)


MIC_KEYS = ("noiseSuppression", "echoCancellation", "autoGainControl")


def capture_settings(raw: str) -> dict | None:
    """How the browser recorded a take, as the page sends it (JSON): {"browser", "requested":
    {MIC_KEYS: bool}, "applied": {MIC_KEYS: bool, "channelCount", "sampleRate"}}. Anything
    else is dropped; None if there's nothing usable (an uploaded file has none)."""
    try:
        data = json.loads(raw) if raw else None
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    out = {}
    if isinstance(b := data.get("browser"), str) and b.strip():
        out["browser"] = " ".join(b.split())[:40]
    for part, extra in (("requested", ()), ("applied", ("channelCount", "sampleRate"))):
        given = data.get(part) if isinstance(data.get(part), dict) else {}
        kept = {k: given[k] for k in MIC_KEYS if isinstance(given.get(k), bool)}
        kept.update({k: given[k] for k in extra if type(given.get(k)) is int and 0 < given[k] <= 384_000})
        if kept:
            out[part] = kept
    return out or None


def form_field(name: str) -> str:
    value = request.form.get(name, "")
    if len(value) > META_LIMITS[name]:
        abort(400, description=f"{name} is too long")
    return value


def normalize_newlines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def keys_list(keys) -> list[str]:
    if not isinstance(keys, list) or not all(isinstance(k, str) for k in keys):
        abort(400, description="phrases must map a language to a list of keys")
    return keys


def id_list(body: dict, field: str) -> list[str]:
    ids = body.get(field, [])
    if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
        abort(400, description=f"{field} must be a list of strings")
    return [valid_id(i) for i in ids]


# --- pages -------------------------------------------------------------------

STATIC = Path(app.static_folder)
VERSIONED_ASSETS = ("app.js", "style.css")


SITE = "MTG Card Readings"
SITE_DESCRIPTION = "Spoken readings of Magic cards, recorded piece by piece and shared across printings."
THEME_COLOR = "#3451c7"  # --accent in style.css; Discord uses it for the preview's edge


def page(title: str = SITE, description: str = SITE_DESCRIPTION, image: str | None = None) -> Response:
    """The page, with link-preview tags and ?v=<content hash> on its JS and CSS.

    Proxies like Nginx Proxy Manager ("Cache Assets") cache .js/.css for a long
    time regardless of our headers; a new URL per version makes redeploys show
    up on the next reload. Discord, Slack and the like read the og: tags without
    running any JavaScript, so a card's preview has to come from the server.
    """
    doc = (STATIC / "index.html").read_text(encoding="utf-8")
    for name in VERSIONED_ASSETS:
        digest = hashlib.sha256((STATIC / name).read_bytes()).hexdigest()[:12]
        doc = doc.replace(f'"/static/{name}"', f'"/static/{name}?v={digest}"')
    tags = [("og:site_name", SITE), ("og:type", "website"), ("og:title", title), ("og:description", description)]
    if image:
        tags.append(("og:image", image))
    meta = "".join(f'  <meta property="{k}" content="{html.escape(v)}">\n' for k, v in tags)
    meta += f'  <meta name="theme-color" content="{THEME_COLOR}">\n'
    if title != SITE:
        doc = doc.replace(f"<title>{SITE}</title>", f"<title>{html.escape(title)} · {SITE}</title>", 1)
    doc = doc.replace("</head>", meta + "</head>", 1)
    resp = Response(doc, mimetype="text/html")
    resp.headers["Cache-Control"] = "no-cache"
    return resp


@app.get("/")
def index():
    return page()


def names_list(names: list[str]) -> str:
    """"A", "A and B", "A, B and C"."""
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"


def card_preview(sid: str) -> dict | None:
    """A printing's link preview: its name, who reads it, what's recorded, its image.

    The readers are the ones you hear by default: whoever reads each face's card
    text and flavor text (see card_and_flavor). None if Scryfall can't be reached.
    """
    try:
        summary, refs = printing_info(sid)
    except (urllib.error.URLError, TimeoutError, ValueError):
        return None
    readers: dict[str, str] = {}
    has_text = has_flavor = False
    for face in refs:
        has_text |= bool(card_text(face))
        has_flavor |= find_slot(face["flavor"]) is not None
        for _, take in card_and_flavor(face)[0]:
            if name := " ".join((take.meta.get("reader") or "").split()):
                readers.setdefault(reader_key(name), name)
    recorded = {(True, True): "Card text and flavor text", (True, False): "Card text",
                (False, True): "Flavor text", (False, False): "Not recorded yet"}[has_text, has_flavor]
    parts = [f"Read by {names_list(list(readers.values()))}" if readers else None, recorded, summary["where"]]
    return {"title": summary["name"], "description": " · ".join(filter(None, parts)), "image": summary["image"]}


@app.get("/flavor")
def flavor_page():
    """The page, opened on the flavor shuffle."""
    return page("Random flavor text", "Flavor text from Magic cards, read aloud. A random one each time.")


@app.get("/flavor/<tid>")
def flavor_take_page(tid):
    """The page, opened on one flavor reading, with a link preview for it."""
    found = TAKE_RE.fullmatch(tid) and find_flavor_take(tid)
    if not found:
        return flavor_page()
    f = flavor_info(*found)
    c = f["card"] or {}
    text = " ".join((f.get("text") or "").split())
    credit = f"Read by {f['reader']}" if f.get("reader") else "Flavor text, read aloud"
    return page(f"{c.get('name') or 'Flavor text'}: flavor text",
                " · ".join(filter(None, [text or None, credit, c.get("where")])),
                c.get("image"))


@app.get("/card/<sid>")
def card_page(sid):
    """The page, opened on one printing, with a link preview for it."""
    preview = card_preview(valid_id(sid))
    return page(**preview) if preview else page()


@app.get("/api/config")
def config():
    return {"default_license": DEFAULT_LICENSE, "password_required": bool(WRITE_TOKEN)}


# --- auth --------------------------------------------------------------------

def authorized() -> bool:
    if not WRITE_TOKEN:
        return True
    scheme, _, given = request.headers.get("Authorization", "").partition(" ")
    return scheme.lower() == "bearer" and hmac.compare_digest(given.encode(), WRITE_TOKEN.encode())


@app.before_request
def require_password():
    """Writes (PUT/DELETE) and notes need the password; listening is public."""
    path = request.path
    if not path.startswith("/api/"):
        return
    protected = request.method in ("PUT", "DELETE") or (request.method == "GET" and path.endswith("/notes"))
    if protected and not authorized():
        abort(401, description="password required")


@app.get("/api/auth")
def check_auth():
    if not authorized():
        abort(401, description="wrong password")
    return {"ok": True}


# --- status ------------------------------------------------------------------

@app.get(f"/api/{CARD_SCOPE}/<sid>")
def get_status(scope, sid):
    return status(scope, valid_id(sid))


@app.post("/api/lookup")
def lookup():
    """Body: {"ids": [scryfall ids], "oracle_ids": [oracle ids], "phrases": {lang: [keys]}}.

    Returns {"printings": {id: status}, "oracle": {oracle_id: status},
    "phrases": {lang: {key: reading}}}, where phrases lists only recorded ones.
    """
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        abort(400, description='expected {"ids": [...], "oracle_ids": [...], "phrases": {...}}')
    ids, oracle_ids = id_list(body, "ids"), id_list(body, "oracle_ids")
    phrases = body.get("phrases", {})
    if not isinstance(phrases, dict):
        abort(400, description="phrases must map a language to a list of keys")
    phrases = {valid_sid("phrase", lang): [valid_key("phrase", k) for k in keys_list(keys)]
               for lang, keys in phrases.items()}
    if len(ids) + len(oracle_ids) + sum(map(len, phrases.values())) > MAX_LOOKUP_IDS:
        abort(400, description=f"at most {MAX_LOOKUP_IDS} ids and phrases per lookup")
    return {
        "printings": {sid: status("printing", sid) for sid in ids},
        "oracle": {oid: status("oracle", oid) for oid in oracle_ids},
        "phrases": {lang: phrase_status(lang, keys) for lang, keys in phrases.items()},
    }


@app.get("/api/library")
def library():
    """Every printing and Oracle card with readings or notes, newest first."""
    items = []
    for scope in CARD_SCOPES:
        for folder in (DATA / SCOPE_DIRS[scope]).glob("*/*/*"):
            if not folder.is_dir() or not UUID_RE.fullmatch(folder.name):
                continue
            s = status(scope, folder.name)
            if not s["readings"] and not s["notes"]:
                continue
            files = [p for p in folder.rglob("*") if p.is_file() and not p.name.startswith(".")]
            s["updated"] = max(p.stat().st_mtime for p in files)
            items.append(s)
    items.sort(key=lambda i: i["updated"], reverse=True)
    return items


@app.get("/api/readers")
def readers():
    """Everyone who has recorded a take, most takes first: [{"reader": name, "takes": n}]."""
    counts: dict[str, list] = {}  # reader_key -> [display name, count]
    for dirname in SCOPE_DIRS.values():
        for meta_path in (DATA / dirname).rglob("*.json"):
            if not TAKE_RE.fullmatch(meta_path.stem):
                continue
            name = " ".join((read_meta(meta_path).get("reader") or "").split())
            if name:
                counts.setdefault(reader_key(name), [name, 0])[1] += 1
    ranked = sorted(counts.values(), key=lambda c: (-c[1], c[0].casefold()))
    return [{"reader": name, "takes": n} for name, n in ranked]


# --- readings ----------------------------------------------------------------

def send_take(take: Take):
    # conditional=True gives Range requests, so players can seek (and Safari plays).
    return send_from_directory(take.path.parent, take.path.name,
                               mimetype=AUDIO_TYPES[take.path.suffix], conditional=True, max_age=0)


def valid_take(take: str) -> str:
    if not TAKE_RE.fullmatch(take):
        abort(400, description="take must look like 20261130-201512-a1b2")
    return take


@app.get(f"/api/{SCOPE}/<sid>/audio/<key>")
def get_audio(scope, sid, key):
    """The take a slot plays: ?reader='s if they recorded one, else chosen, else newest."""
    sid, key = valid_sid(scope, sid), valid_key(scope, key)
    slot = load_slot(slot_dir(scope, sid, key))
    if not slot:
        abort(404, description="no reading recorded")
    return send_take(slot.pick(reader_param()))


def find_take(scope: str, sid: str, key: str, take: str) -> Take:
    sid, key, take = valid_sid(scope, sid), valid_key(scope, key), valid_take(take)
    slot = load_slot(slot_dir(scope, sid, key))
    found = next((t for t in slot.takes if t.id == take), None) if slot else None
    if not found:
        abort(404, description="no such take")
    return found


def original_of(take: Take) -> Path | None:
    """The take's upload as it came in, before processing (kept as <take>.source.<ext>)."""
    sources = source_files(take.path.parent, take.id)
    return sources[0] if sources else None


@app.get(f"/api/{SCOPE}/<sid>/audio/<key>/<take>")
def get_take(scope, sid, key, take):
    return send_take(find_take(scope, sid, key, take))


@app.get(f"/api/{SCOPE}/<sid>/audio/<key>/<take>/info")
def get_take_info(scope, sid, key, take):
    """A take's details, with how its audio was processed ("processing", see process_audio),
    how the browser recorded it ("capture", see capture_settings, or None) and its
    original upload ("original": {"type", "bytes"}, or None if none was kept)."""
    found = find_take(scope, sid, key, take)
    original = original_of(found)
    return {**found.info(), "processing": found.meta.get("processing"), "capture": found.meta.get("capture"),
            "original": {"type": original.suffix[1:], "bytes": original.stat().st_size} if original else None}


@app.get(f"/api/{SCOPE}/<sid>/audio/<key>/<take>/original")
def get_take_original(scope, sid, key, take):
    """The take as it was uploaded, before trimming and levelling, as a download."""
    found = find_take(scope, sid, key, take)
    original = original_of(found)
    if not original:
        abort(404, description="no original was kept for this take")
    reader = " ".join((found.meta.get("reader") or "unnamed reader").split())
    return send_from_directory(original.parent, original.name, mimetype=AUDIO_TYPES[original.suffix],
                               conditional=True, max_age=0, as_attachment=True,
                               download_name=f"{reader} - {key} - {found.id} (original){original.suffix}")


@app.put(f"/api/{SCOPE}/<sid>/audio/<key>/<take>/process")
def reprocess_take(scope, sid, key, take):
    """JSON body {"level": bool, "trim": bool}: process the take again from its
    original with those steps on or off (see process_audio). Returns its /info."""
    found = find_take(scope, sid, key, take)
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or not all(isinstance(body.get(k), bool) for k in PROCESS_OPTIONS):
        abort(400, description='expected {"level": true|false, "trim": true|false}')
    if not FFMPEG:
        abort(503, description="audio processing isn't available on this server")
    original = original_of(found)
    if not original:
        abort(404, description="no original was kept for this take")
    try:
        info = store_audio(found.path.parent, found.id, original.read_bytes(), original.suffix,
                           {k: body[k] for k in PROCESS_OPTIONS})
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        abort(500, description="couldn't process this take's original")
    meta = {**found.meta, "processing": info}
    atomic_write(found.path.parent / f"{found.id}.json", json.dumps(meta, ensure_ascii=False, indent=2).encode("utf-8"))
    return get_take_info(scope, sid, key, take)


@app.put(f"/api/{SCOPE}/<sid>/audio/<key>")
def put_audio(scope, sid, key):
    """Multipart form: audio (file), text (what was read), reader, license, and
    level and trim: "0" to switch that step off (see process_audio).

    Adds a take to the slot; earlier takes are kept. It plays once it's the
    newest, unless another take is chosen. Hashed keys (shared flavor and
    phrases) must match the text: they're how other cards find the reading.
    Returns the scope's status, plus "take": the new take's ID.
    """
    sid, key = valid_sid(scope, sid), valid_key(scope, key)
    upload = request.files.get("audio")
    if upload is None:
        abort(400, description='expected a multipart form with an "audio" file')
    ext = Path(upload.filename or "").suffix.lower()
    if ext not in AUDIO_TYPES:
        abort(400, description=f"audio must be one of: {', '.join(e[1:] for e in AUDIO_TYPES)}")
    data = upload.read()
    if not data:
        abort(400, description="audio file is empty")
    now = datetime.now(timezone.utc)
    meta = {
        # Browsers send multipart text fields with CRLF line endings; store plain \n
        # so the text matches Scryfall's and the page's change check.
        "text": normalize_newlines(form_field("text")),
        "reader": " ".join(form_field("reader").split()),
        "license": form_field("license").strip() or DEFAULT_LICENSE,
        "recorded_at": now.isoformat(timespec="seconds"),
    }
    if capture := capture_settings(form_field("capture")):
        meta["capture"] = capture
    # For a shared reading, the printing it was read from (see random_flavor).
    if scope != "printing" and UUID_RE.fullmatch(printing := request.form.get("printing", "").lower()):
        meta["printing"] = printing

    if (m := HASHED_KEY_RE.fullmatch(key)) and text_key(m[1], meta["text"]) != key:
        abort(400, description="the text doesn't match this reading's key")

    folder, take = slot_dir(scope, sid, key), new_take_id(now)
    try:
        options = {k: request.form.get(k, "1").strip().lower() not in ("0", "false", "off") for k in PROCESS_OPTIONS}
        if processing := store_audio(folder, take, data, ext, options):
            meta["processing"] = processing
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
        stderr = getattr(e, "stderr", b"") or b""
        app.logger.warning("ffmpeg failed for %s/%s/%s: %s", scope, sid, key, stderr.decode(errors="replace")[-500:])
        prune(folder)
        abort(400, description="couldn't read that audio file")
    atomic_write(folder / f"{take}.json", json.dumps(meta, ensure_ascii=False, indent=2).encode("utf-8"))
    return {**scope_status(scope, sid, key), "take": take, "blank": bool((processing or {}).get("blank"))}


@app.put(f"/api/{SCOPE}/<sid>/choose/<key>")
def choose_take(scope, sid, key):
    """JSON body {"take": ID, "by": name}: the take that plays for this slot.

    {"take": null} clears the choice, so the newest take plays.
    """
    sid, key = valid_sid(scope, sid), valid_key(scope, key)
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or not (body.get("take") is None or isinstance(body.get("take"), str)):
        abort(400, description='expected {"take": "<take id>"} or {"take": null}')
    folder = slot_dir(scope, sid, key)
    slot = load_slot(folder)
    if not slot:
        abort(404, description="no reading recorded")
    if body["take"] is None:
        (folder / CHOSEN).unlink(missing_ok=True)
    else:
        take = valid_take(body["take"])
        if not any(t.id == take for t in slot.takes):
            abort(404, description="no such take")
        by = body.get("by") if isinstance(body.get("by"), str) else ""
        chosen = {"take": take, "by": " ".join(by.split())[:META_LIMITS["reader"]],
                  "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        atomic_write(folder / CHOSEN, json.dumps(chosen, ensure_ascii=False, indent=2).encode("utf-8"))
    return scope_status(scope, sid, key)


@app.delete(f"/api/{SCOPE}/<sid>/audio/<key>/<take>")
def delete_take(scope, sid, key, take):
    sid, key, take = valid_sid(scope, sid), valid_key(scope, key), valid_take(take)
    folder = slot_dir(scope, sid, key)
    for path in audio_files(folder, take) + source_files(folder, take):
        path.unlink(missing_ok=True)
    (folder / f"{take}.json").unlink(missing_ok=True)
    if read_meta(folder / CHOSEN).get("take") == take or not load_slot(folder):
        (folder / CHOSEN).unlink(missing_ok=True)
    prune(folder)
    return scope_status(scope, sid, key)


SCRYFALL_API = "https://api.scryfall.com"


def fetch_json(url: str, timeout: float, body: dict | None = None) -> dict:
    """GET a JSON URL, or POST body as JSON."""
    headers = {"User-Agent": "mtg_audio/1.0", "Accept": "application/json"}
    data = None
    if body is not None:
        data, headers["Content-Type"] = json.dumps(body).encode(), "application/json"
    req = urllib.request.Request(url, data=data, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.load(resp)


def fetch_card(sid: str) -> dict:
    """One printing's data from Scryfall."""
    return fetch_json(f"{SCRYFALL_API}/cards/{sid}", timeout=10)


def face_texts(card: dict, face: dict) -> dict[str, str]:
    """The text of each piece a face has, in reading order.

    Non-English printings use their printed name, type line and rules text.
    Mirrors pieceTexts() in static/app.js; the phrase keys depend on it.
    """
    printed = card.get("lang", "en") != "en"

    def pick(printed_field, field):
        value = face.get(printed_field) if printed else None
        return value if value is not None else face.get(field)

    texts = {
        "name": pick("printed_name", "name"),
        "cost": face.get("mana_cost"),
        "type": pick("printed_type_line", "type_line"),
        "rules": pick("printed_text", "oracle_text"),
    }
    if face.get("power") is not None:
        texts["pt"] = f"{face['power']}/{face.get('toughness')}"
    if face.get("loyalty") is not None:
        texts["loyalty"] = f"Loyalty: {face['loyalty']}"
    if face.get("defense") is not None:
        texts["defense"] = f"Defense: {face['defense']}"
    return {piece: text for piece, text in texts.items() if text}


Ref = tuple[str, str, str]  # (scope, id, key)


def face_refs(card: dict) -> list[dict]:
    """For each face of a printing, where each of its readings could be, best first.

    {"pieces": [(piece, [ref, …]), …] in reading order, "flavor": [ref, …]}.
    A printing's own reading comes before the shared one.
    Name and rules text fall back to the Oracle card only for English printings;
    phrases are looked up in the printing's language. On reversible cards each
    face is its own Oracle card, so its shared readings use face index 0 under
    that face's oracle_id. Mirrors oracleRef() and friends in static/app.js.
    """
    sid, lang = card["id"], card.get("lang", "en")
    card_oid = card.get("oracle_id")
    out = []
    for i, face in enumerate(card.get("card_faces") or [card]):
        face_oid = face.get("oracle_id") if face is not card else None
        oid, j = (face_oid, 0) if face_oid and face_oid != card_oid else (card_oid, i)
        if not (oid and UUID_RE.fullmatch(oid)):
            oid = None

        def own_then_oracle(slot: str, oracle_ok: bool = True) -> list[Ref]:
            refs = [("printing", sid, f"{i}-{slot}")]
            if oid and oracle_ok:
                refs.append(("oracle", oid, f"{j}-{slot}"))
            return refs

        pieces = []
        for piece, text in face_texts(card, face).items():
            if piece in PHRASE_KINDS:
                pieces.append((piece, [("phrase", lang, text_key(piece, text))]))
            else:
                pieces.append((piece, own_then_oracle(piece, oracle_ok=lang == "en")))
        flavor = face.get("flavor_text") or (card.get("flavor_text") if i == 0 else None)
        out.append({
            "pieces": pieces,
            "flavor": [("printing", sid, f"{i}-flavor")] + ([("oracle", oid, flavor_key(flavor))] if oid and flavor else []),
        })
    return out


def find_slot(refs: list[Ref]) -> tuple[Ref, Slot] | None:
    """The first of these slots that has takes."""
    for ref in refs:
        if slot := load_slot(slot_dir(*ref)):
            return ref, slot
    return None


def card_summary(card: dict) -> dict:
    """What a link preview says about a printing: its name, where it's from, its image."""
    faces = card.get("card_faces") or [card]
    lang = card.get("lang", "en")
    printed = card.get("printed_name") or " // ".join(f["printed_name"] for f in faces if f.get("printed_name"))
    where = f"{card.get('set_name')} ({card.get('set', '').upper()}) #{card.get('collector_number')}"
    return {
        "name": f"{printed} ({card['name']})" if printed and lang != "en" else card["name"],
        "where": where if lang == "en" else f"{where} · {lang}",
        "image": (card.get("image_uris") or faces[0].get("image_uris") or {}).get("normal"),
    }


@lru_cache(maxsize=4096)
def printing_info(sid: str) -> tuple[dict, tuple[dict, ...]]:
    """What we need from Scryfall about a printing: card_summary() and face_refs().

    Cached for the life of the process (a redeploy clears it); failures raise, so
    they aren't cached.
    """
    card = fetch_card(sid)
    return card_summary(card), tuple(face_refs(card))


def printing_refs(sid: str) -> tuple[dict, ...]:
    return printing_info(sid)[1]


PLAY_KEY_RE = re.compile(rf"([0-9])-(text|all|flavor|{'|'.join(PIECES)})")

# Whole-card audio joined from the pieces, cached by what went into it. The name
# changes whenever a different take goes into it, so the files never change and
# can be cached forever; old ones are just left behind (data/cache is safe to delete).
JOINED = DATA / "cache" / "joined"
JOINED_RE = re.compile(r"[0-9a-f]{24}")
JOIN_GAP = 0.4    # seconds of silence between pieces
FLAVOR_GAP = 1.0  # a longer pause before the flavor text


def joined_audio(paths: list[Path], gaps: list[float]) -> str:
    """Join audio files into one MP3, with gaps[n] seconds of silence after file n. Returns its ID."""
    signature = [[str(p.relative_to(DATA)), p.stat().st_mtime_ns, p.stat().st_size] for p in paths]
    digest = hashlib.sha256(json.dumps([gaps, MP3_ARGS, signature]).encode()).hexdigest()[:24]
    out = JOINED / f"{digest}.mp3"
    if out.is_file():
        return digest
    JOINED.mkdir(parents=True, exist_ok=True)
    inputs, chains = [], []
    for n, path in enumerate(paths):
        inputs += ["-i", str(path)]
        pad = f",apad=pad_dur={gaps[n]}" if n < len(paths) - 1 else ""
        chains.append(f"[{n}:a]aresample=44100,aformat=channel_layouts=mono{pad}[a{n}]")
    graph = ";".join(chains) + ";" + "".join(f"[a{n}]" for n in range(len(paths))) + f"concat=n={len(paths)}:v=0:a=1[out]"
    with tempfile.TemporaryDirectory(dir=JOINED, prefix=".tmp-") as tmp:
        tmp_out = Path(tmp) / "out.mp3"
        subprocess.run(
            [FFMPEG, "-nostdin", "-hide_banner", "-loglevel", "error", "-y", *inputs,
             "-filter_complex", graph, "-map", "[out]", *MP3_ARGS, str(tmp_out)],
            check=True, capture_output=True, timeout=FFMPEG_TIMEOUT,
        )
        tmp_out.chmod(0o644)
        os.replace(tmp_out, out)  # atomic, so concurrent requests can't see half a file
    return digest


def main_voice(slots: dict[str, Slot]) -> str:
    """Whose voice a card's text is mainly in: the reader of the rules text that plays,
    else of the name, else of the first recorded piece. slots holds recorded pieces only."""
    slot = slots.get("rules") or slots.get("name") or next(iter(slots.values()))
    return slot.default().reader


def face_main_voice(refs: dict) -> str:
    """main_voice() of a face's recorded pieces, else "". Every slot of the face
    prefers this reader's take (after the listener's preferred reader), so shared
    clips match the card."""
    hits = {piece: hit[1] for piece, cands in refs["pieces"] if (hit := find_slot(cands))}
    return main_voice(hits) if hits else ""


def one_voice(slots: dict[str, Slot], reader: str = "") -> list[Take]:
    """A take for each piece, all by one reader when someone has recorded every piece.

    Tries the preferred reader first, then the main voice (see main_voice), then
    the readers of the other pieces that play, then anyone. If no one has read
    every piece, each piece plays the preferred reader's take, else the main
    voice's, else its usual one, so the voices mix as little as they can.
    """
    main = main_voice(slots)
    order = [reader, main] + [s.default().reader for s in slots.values()]
    order += sorted({t.reader for s in slots.values() for t in s.takes})
    for voice in dict.fromkeys(order):  # unique, in order
        if voice and all(s.by(voice) for s in slots.values()):
            return [s.by(voice) for s in slots.values()]
    return [s.pick(reader, main) for s in slots.values()]


Item = tuple[Ref, Take]  # a take, and the slot it's in


def card_text(refs: dict, reader: str = "") -> list[Item]:
    """What a face's card text plays, in order: every piece (see one_voice), once
    every piece is recorded; until then, nothing."""
    hits = {piece: find_slot(cands) for piece, cands in refs["pieces"]}
    if not (hits and all(hits.values())):
        return []
    takes = one_voice({piece: hit[1] for piece, hit in hits.items()}, reader)
    return [(hit[0], take) for hit, take in zip(hits.values(), takes)]


def card_and_flavor(refs: dict, reader: str = "") -> tuple[list[Item], list[float]]:
    """The card text, then the flavor text after a longer pause: (items, gaps).

    The flavor take is the preferred reader's if they recorded one, else the
    card's main voice's (see face_main_voice), else the slot's usual take.
    Either part may be missing; then it's just the other.
    """
    items = card_text(refs, reader)
    gaps = [JOIN_GAP] * max(len(items) - 1, 0)
    if hit := find_slot(refs["flavor"]):
        ref, slot = hit
        if items:
            gaps.append(FLAVOR_GAP)
        items.append((ref, slot.pick(reader, face_main_voice(refs))))
    return items, gaps


@app.get("/api/joined/<digest>")
def get_joined(digest):
    if not JOINED_RE.fullmatch(digest) or not (JOINED / f"{digest}.mp3").is_file():
        abort(404, description="no such joined audio")
    return send_from_directory(JOINED, f"{digest}.mp3", mimetype="audio/mpeg", conditional=True, max_age=31536000)


def take_redirect(ref: Ref, take: Take):
    scope, rid, rkey = ref
    return redirect(url_for("get_take", scope=scope, sid=rid, key=rkey, take=take.id))


def play_items(items: list[Item], gaps: list[float]):
    """Redirect to one take, or to these takes joined."""
    if not items:
        abort(404, description="no reading recorded")
    if len(items) == 1:
        return take_redirect(*items[0])
    if not FFMPEG:
        abort(503, description="joining readings needs ffmpeg")
    try:
        return redirect(url_for("get_joined", digest=joined_audio([take.path for _, take in items], gaps)))
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as e:
        stderr = getattr(e, "stderr", b"") or b""
        app.logger.warning("joining takes failed: %s %s", e, stderr.decode(errors="replace")[-500:])
    abort(503, description="couldn't join the readings")


@app.get("/api/printing/<sid>/play/<key>")
def play(sid, key):
    """Redirect to the audio a printing actually plays, for linking and embedding.

    key is "<face>-<slot>": "text" for the whole card, its pieces joined (see card_text), "all" for
    the whole card then its flavor text (see card_and_flavor), "flavor", or one piece
    ("name", "cost", "type", "rules", "pt", "loyalty", "defense").
    The printing's own reading wins; otherwise the shared one. Within a slot,
    ?reader=<name> prefers that reader's take; then the card's main voice's (see
    face_main_voice); then the chosen, else the newest.
    """
    sid, reader = valid_id(sid), reader_param()
    if not (m := PLAY_KEY_RE.fullmatch(key)):
        abort(400, description=f'play key must look like "0-text", "0-all", "0-flavor" or "0-<{"|".join(PIECES)}>"')
    face, slot = int(m[1]), m[2]
    if slot not in ("text", "all") and KEY_RES["printing"].fullmatch(key):
        own = ("printing", sid, key)
        # With one reader, the card's main voice can't change which take plays: no Scryfall needed.
        if (hit := find_slot([own])) and len(hit[1].readers()) <= 1:
            return take_redirect(own, hit[1].pick(reader))
    try:
        refs = printing_refs(sid)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            abort(404, description="Scryfall doesn't know that printing")
        abort(502, description=f"Scryfall lookup failed (HTTP {e.code})")
    except (urllib.error.URLError, TimeoutError, ValueError):
        abort(502, description="Scryfall lookup failed")
    if face >= len(refs):
        abort(404, description="the printing has no such face")
    if slot == "text":
        items = card_text(refs[face], reader)
        return play_items(items, [JOIN_GAP] * max(len(items) - 1, 0))
    if slot == "all":
        return play_items(*card_and_flavor(refs[face], reader))
    candidates = {"flavor": refs[face]["flavor"], **dict(refs[face]["pieces"])}
    if hit := find_slot(candidates.get(slot, [])):
        return take_redirect(hit[0], hit[1].pick(reader, face_main_voice(refs[face])))
    abort(404, description="no reading recorded")


# Scryfall only has printed wording for non-English printings. MTGJSON has it for
# English ones too ("originalText", from Gatherer), in one static file per set.
MTGJSON_API = "https://mtgjson.com/api/v5"
SET_CODE_RE = re.compile(r"[a-z0-9]{2,8}")


@lru_cache(maxsize=64)
def printed_wording(set_code: str) -> dict[str, list[dict]]:
    """Scryfall ID -> printed wording of each face, for one set, from MTGJSON.

    Only the few fields we need are kept, so caching a set is cheap even when its
    file is large. Failures raise, so they aren't cached.
    """
    code = set_code.upper()
    try:
        data = fetch_json(f"{MTGJSON_API}/{code}.json", timeout=30)
    except urllib.error.HTTPError as e:
        if e.code != 404:
            raise
        # Set codes that are reserved file names on Windows (CON) get a trailing "_".
        data = fetch_json(f"{MTGJSON_API}/{code}_.json", timeout=30)
    faces: dict[str, list[tuple[str, dict]]] = {}
    for card in data.get("data", {}).get("cards", []):
        sid = card.get("identifiers", {}).get("scryfallId")
        if not sid:
            continue
        text, type_line = card.get("originalText"), card.get("originalType")
        if text:
            # MTGJSON's Gatherer text has a literal backslash-r before many line breaks
            # (e.g. "Flying\\r\nExalted"), which made identical wording look different.
            text = normalize_newlines(text.replace("\\r", ""))
        if text and " // " in text:
            text = None  # split and Room cards: both halves in one string, not per face
        if type_line:
            type_line = type_line.replace("\u2013", "\u2014")  # Gatherer's en dash; Scryfall uses em
        faces.setdefault(sid, []).append((card.get("side") or "a", {"text": text, "type": type_line}))
    return {sid: [f for _, f in sorted(fs, key=lambda s: s[0])] for sid, fs in faces.items()}


@app.get("/api/printing/<sid>/printed")
def get_printed(sid):
    """The printed (not Oracle) wording of an English printing: {"faces": [{text, type}, ...]}.

    Takes ?set=<Scryfall set code>, which the page already knows.
    """
    sid = valid_id(sid)
    set_code = request.args.get("set", "").lower()
    if not SET_CODE_RE.fullmatch(set_code):
        abort(400, description="expected ?set=<set code>")
    try:
        wording = printed_wording(set_code)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            abort(404, description="MTGJSON doesn't have that set")
        abort(502, description=f"MTGJSON lookup failed (HTTP {e.code})")
    except (urllib.error.URLError, TimeoutError, ValueError):
        abort(502, description="MTGJSON lookup failed")
    faces = wording.get(sid)
    if not faces:
        abort(404, description="MTGJSON doesn't have that printing")
    return {"faces": faces}, {"Cache-Control": "public, max-age=86400"}


def take_files(folder: Path, take: str) -> list[Path]:
    """A take's audio, source and details files."""
    return audio_files(folder, take) + source_files(folder, take) + [p for p in [folder / f"{take}.json"] if p.is_file()]


def slot_folders(scope: str):
    """Every slot folder in a scope. Card and phrase slots are both four levels down."""
    for folder in sorted((DATA / SCOPE_DIRS[scope]).glob("*/*/*/*")):
        if folder.is_dir() and KEY_RES[scope].fullmatch(folder.name):
            yield folder


@app.cli.command("normalize")
@click.option("--dry-run", is_flag=True, help="Only measure, and say what would change.")
@click.option("--force", is_flag=True, help="Also reprocess takes already done with this version.")
def normalize_takes(dry_run, force):
    """Level, trim and convert to MP3 every take not yet processed (see level_and_trim).

    Works from each take's original upload (<take>.source.*), or, for takes saved
    without one, from its MP3, which is kept as the original first. Files keep
    their modification times, so the Library's order doesn't change; joined
    whole cards are rebuilt on demand.
    Run in the container: docker exec mtg_audio flask --app app normalize
    """
    if not FFMPEG:
        sys.exit("ffmpeg not found")
    done = skipped = failed = 0
    for scope in SCOPE_DIRS:
        for folder in slot_folders(scope):
            slot = load_slot(folder)
            for take in slot.takes if slot else ():
                if not force and (take.meta.get("processing") or {}).get("version") == PROCESS_VERSION:
                    skipped += 1
                    continue
                sources = source_files(folder, take.id)
                original = sources[0] if sources else take.path
                where = take.path.relative_to(DATA)
                options = (take.meta.get("processing") or {}).get("options") or {}  # as the reader chose
                try:
                    if dry_run:
                        info = level_and_trim(original)
                        if options.get("trim") is False:
                            info["trim"] = None
                    else:
                        meta_path = folder / f"{take.id}.json"
                        stamps = {p: p.stat() for p in (take.path, meta_path) if p.is_file()}
                        info = store_audio(folder, take.id, original.read_bytes(), original.suffix, options)
                        meta = {**take.meta, "processing": info}
                        atomic_write(meta_path, json.dumps(meta, ensure_ascii=False, indent=2).encode("utf-8"))
                        for old, st in stamps.items():
                            path = meta_path if old == meta_path else folder / f"{take.id}.mp3"
                            os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
                except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as e:
                    failed += 1
                    print(f"FAILED       {where}: {e}")
                    continue
                done += 1
                loud = f"{info['loudness']:6.1f} LUFS" if info["loudness"] is not None else "    silent"
                cut = (f"trim {info['trim'][0]:.2f}s from the start, {info['duration'] - info['trim'][1]:.2f}s from the end"
                       if info["trim"] and info["duration"] else "no trim")
                warn = ("  << no voice found: delete it?" if info["blank"] else
                        "  << very quiet: listen to this one" if info["loudness"] < -40 else "")
                gain = "not levelled" if options.get("level") is False else f"gain {info['gain_db']:+5.1f} dB"
                result = ""
                if out := info.get("output"):  # not on a dry run
                    gain += "" if info["stop"] == "unlevelled" else f" + {info['makeup_db']:.1f}"
                    result = f" -> {out['loudness']:.1f} LUFS" if out["loudness"] is not None else " -> silent"
                    if out["true_peak"] is not None:
                        result += f", peak {out['true_peak']:+.1f} dBTP"
                    if info["stop"] not in ("target", "silent", "unlevelled"):
                        result += f" ({info['stop']}, {len(info['passes'])} passes)"
                print(f"{'would process' if dry_run else 'processed   '} {where}: {loud}, {gain}, {cut}{result}{warn}")
    if done and not dry_run:
        shutil.rmtree(JOINED, ignore_errors=True)  # cached whole cards used the old files
    print(f"{done} {'to process' if dry_run else 'processed'}, {skipped} already done, {failed} failed")


@app.cli.command("share-flavor")
@click.option("--dry-run", is_flag=True, help="Only say what would move.")
def share_flavor(dry_run):
    """Move printings' flavor takes to the shared slot for their flavor text.

    For readings made before flavor readings were shared. A take moves only if it
    was recorded from the printing's current flavor text; it joins any takes
    already in the shared slot. The rest stay as printing-specific readings.
    Run in the container: docker exec mtg_audio flask --app app share-flavor
    """
    for folder in list(slot_folders("printing")):
        if not re.fullmatch(r"[0-9]-flavor", folder.name) or not (slot := load_slot(folder)):
            continue
        sid, key = folder.parent.name, folder.name
        try:
            refs = printing_refs(sid)
        except (urllib.error.URLError, TimeoutError, ValueError) as e:
            print(f"SKIPPED   {sid}: Scryfall lookup failed ({e})")
            continue
        face = int(key[0])
        shared = [r for r in refs[face]["flavor"] if r[0] == "oracle"] if face < len(refs) else []
        for take in slot.takes:
            where = f"printing {sid} {key} take {take.id}"
            if not shared:
                print(f"kept      {where}: Scryfall has no flavor text there")
            elif flavor_key(take.meta.get("text") or "") != shared[0][2]:
                print(f"kept      {where}: recorded from different text than the current flavor text")
            else:
                dest = slot_dir(*shared[0])
                print(f"{'would move' if dry_run else 'moved    '} {where} -> oracle {shared[0][1]} {shared[0][2]}")
                if dry_run:
                    continue
                dest.mkdir(parents=True, exist_ok=True)
                for path in take_files(folder, take.id):
                    os.replace(path, dest / path.name)
        if not dry_run:
            remaining = load_slot(folder)
            if not remaining or not remaining.chosen:  # the chosen take moved
                (folder / CHOSEN).unlink(missing_ok=True)
            prune(folder)


@app.cli.command("rename-reader")
@click.argument("old")
@click.argument("new")
@click.option("--dry-run", is_flag=True, help="Only say what would change.")
def rename_reader(old, new, dry_run):
    """Change a reader's name on every take they recorded, and on takes they chose.

    OLD matches ignoring case and spacing. If NEW already has takes, the two
    merge. Each renamed take keeps its first name in "renamed_from", and files
    keep their modification times, so the Library's order doesn't change.
    Run in the container: docker exec mtg_audio flask --app app rename-reader "Old" "New"
    """
    new = " ".join(new.split())
    if not reader_key(old) or not new:
        sys.exit("both names are needed")
    if len(new) > META_LIMITS["reader"]:
        sys.exit("the new name is too long")
    counts = {"reader": 0, "by": 0}
    for scope in SCOPE_DIRS:
        for folder in slot_folders(scope):
            for path in sorted(folder.glob("*.json")):
                field = "by" if path.name == CHOSEN else "reader" if TAKE_RE.fullmatch(path.stem) else None
                meta = read_meta(path) if field else {}
                name = meta.get(field) or ""
                if not field or reader_key(name) != reader_key(old) or name == new:
                    continue
                counts[field] += 1
                print(f"{'would rename' if dry_run else 'renamed    '} {path.relative_to(DATA)} ({field}): {name!r} -> {new!r}")
                if dry_run:
                    continue
                if field == "reader":
                    meta.setdefault("renamed_from", name)  # the original credit, through any later renames
                meta[field] = new
                st = path.stat()
                atomic_write(path, json.dumps(meta, ensure_ascii=False, indent=2).encode("utf-8"))
                os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
    verb = "to rename" if dry_run else "renamed"
    print(f"{counts['reader']} take{'s' * (counts['reader'] != 1)} and {counts['by']} choice{'s' * (counts['by'] != 1)} {verb}")


# --- activity feed -----------------------------------------------------------

FEED_ITEMS = 50
SESSION_GAP = timedelta(hours=1)  # takes closer together than this are one session
# The RSS feed leaves an item out until it's been this long since its last take, so
# a bot that posts each new item once (MonitoRSS in Discord) posts it complete.
FEED_QUIET = timedelta(minutes=15)
# What each slot is called in the feed, in reading order.
SLOT_LABELS = {"name": "name", "cost": "mana cost", "type": "type line", "rules": "rules text",
               "pt": "power/toughness", "loyalty": "loyalty", "defense": "defense",
               "flavor": "flavor text"}


@dataclass(frozen=True)
class Activity:
    """One take, as the feed sees it."""
    scope: str
    sid: str       # printing or Oracle ID, or a phrase's language
    key: str
    take: str
    reader: str    # as written on the take
    when: datetime
    printing: str | None = None  # the printing it was read from, if known


def all_activity(reader: str = "") -> list[Activity]:
    """Every take (only the reader's, given one in reader_key form), oldest first."""
    out = []
    for scope in SCOPE_DIRS:
        for folder in slot_folders(scope):
            # phrases/<lang>/<kind>/<xx>/<key>; cards: <scope>/a/b/<id>/<key>
            sid = folder.parents[2].name if scope == "phrase" else folder.parent.name
            for meta_path in folder.glob("*.json"):
                take = meta_path.stem
                if not TAKE_RE.fullmatch(take) or not audio_files(folder, take):
                    continue
                meta = read_meta(meta_path)
                if (meta.get("processing") or {}).get("blank"):
                    continue  # nothing was read
                name = " ".join((meta.get("reader") or "").split())
                if reader and reader_key(name) != reader:
                    continue
                try:
                    when = datetime.fromisoformat(meta["recorded_at"])
                except (KeyError, TypeError, ValueError):
                    continue
                printing = sid if scope == "printing" else meta.get("printing")
                if not (isinstance(printing, str) and UUID_RE.fullmatch(printing)):
                    printing = None
                out.append(Activity(scope, sid, folder.name, take, name, when, printing))
    return sorted(out, key=lambda a: a.when)


# Printing or Oracle ID -> {"id": a printing, "oracle_id", "summary": card_summary(),
# "phrases": the card's phrase keys}, or None if Scryfall doesn't know it. Filled in by lookup_cards; kept until restart.
CARD_INFO: dict[str, dict | None] = {}


def lookup_cards(ids: set[str], oracle_ids: set[str]) -> None:
    """Fetch what the feed needs about cards it hasn't seen, 75 at a time (Scryfall's limit).

    Failures leave the cards unknown; the feed then shows their IDs.
    """
    wanted = [{"id": i} for i in sorted(ids) if i not in CARD_INFO]
    wanted += [{"oracle_id": o} for o in sorted(oracle_ids) if o not in CARD_INFO]
    for n in range(0, len(wanted), 75):
        if n:
            time.sleep(0.1)  # be polite to Scryfall
        try:
            data = fetch_json(f"{SCRYFALL_API}/cards/collection", timeout=15, body={"identifiers": wanted[n:n + 75]})
        except (urllib.error.URLError, TimeoutError, ValueError) as e:
            app.logger.warning("Scryfall collection lookup failed: %s", e)
            return
        for card in data.get("data", []):
            phrases = {text_key(kind, text) for face in (card.get("card_faces") or [card])
                       for kind, text in face_texts(card, face).items() if kind in PHRASE_KINDS}
            info = {"id": card["id"], "oracle_id": card.get("oracle_id"), "summary": card_summary(card), "phrases": phrases}
            CARD_INFO[card["id"]] = info
            # Reversible cards have an oracle_id per face, not one for the card.
            for oid in [card.get("oracle_id")] + [f.get("oracle_id") for f in card.get("card_faces", [])]:
                if oid:
                    CARD_INFO.setdefault(oid, info)
        for missing in data.get("not_found", []):
            CARD_INFO.setdefault(missing.get("id") or missing.get("oracle_id"), None)


def slot_of(key: str) -> tuple[int, str]:
    """"0-rules" -> (0, "rules"), "1-name" -> (1, "name"), "flavor-3f9a…" -> (0, "flavor")."""
    head, _, rest = key.partition("-")
    return (int(head), rest) if head.isdigit() else (0, head)


def slot_label(face: int, slot: str) -> str:
    """(0, "rules") -> "rules text", (1, "name") -> "name (face 2)"."""
    label = SLOT_LABELS.get(slot, slot)
    return label if face == 0 else f"{label} (face {face + 1})"


def sessions(activity: list[Activity]) -> list[dict]:
    """Group takes into sessions: one reader, one card, takes less than SESSION_GAP apart.

    Shared phrases (mana cost, type line, …) join the nearest session in time, within
    SESSION_GAP, of the same reader on a card that has that text; otherwise they
    form their own.
    """
    def card_of(a: Activity) -> str:
        info = CARD_INFO.get(a.sid)
        return info["oracle_id"] if info and info.get("oracle_id") else a.sid

    found: list[dict] = []
    latest: dict[tuple[str, str], dict] = {}
    phrases = []
    for a in activity:
        if a.scope == "phrase":
            phrases.append(a)
            continue
        group = (reader_key(a.reader), card_of(a))
        s = latest.get(group)
        if s and a.when - s["end"] <= SESSION_GAP:
            s["takes"].append(a)
            s["end"] = a.when
        else:
            s = latest[group] = {"reader": a.reader, "card": group[1], "takes": [a], "start": a.when, "end": a.when}
            found.append(s)
    for a in phrases:
        near = [s for s in found if reader_key(s["reader"]) == reader_key(a.reader)
                and s["start"] - SESSION_GAP <= a.when <= s["end"] + SESSION_GAP
                and a.key in (CARD_INFO.get(s["card"]) or {}).get("phrases", ())]
        if near:
            s = min(near, key=lambda s: min(abs(a.when - s["start"]), abs(a.when - s["end"])))
            s["takes"].append(a)
            s["start"], s["end"] = min(s["start"], a.when), max(s["end"], a.when)
            continue
        group = (reader_key(a.reader), f"phrases:{a.sid}")
        s = latest.get(group)
        if s and a.when - s["end"] <= SESSION_GAP:
            s["takes"].append(a)
            s["end"] = a.when
        else:
            s = latest[group] = {"reader": a.reader, "card": None, "takes": [a], "start": a.when, "end": a.when}
            found.append(s)
    return found


def looked_up_activity(reader: str = "") -> list[Activity]:
    """all_activity, with the cards it mentions looked up (see lookup_cards)."""
    activity = all_activity(reader)
    lookup_cards({a.printing for a in activity if a.printing}, {a.sid for a in activity if a.scope == "oracle"})
    return activity


def recent_sessions(reader: str = "", limit: int = FEED_ITEMS) -> list[dict]:
    """The most recent sessions (only the reader's, given one in reader_key form), newest first."""
    return sorted(sessions(looked_up_activity(reader)), key=lambda s: s["end"], reverse=True)[:limit]


def feed_readings(reader: str = "", limit: int = FEED_ITEMS) -> list[tuple[str, dict]]:
    """The feed's items, newest first: (guid, session_view), one per reader per card.

    All of a reader's sessions on a card make one item, whose guid is the reader and
    the card, so a bot posts each reader's reading of a card once, however it's added
    to or trimmed later. (Shared phrases that join no card's session make one item
    per reader and language.) An item appears once FEED_QUIET has passed since its
    last take. Cards Scryfall couldn't be asked about are left out until it can:
    until then their takes can't be grouped by card.
    """
    readings: dict[tuple[str, str], dict] = {}
    for s in sorted(sessions(looked_up_activity(reader)), key=lambda s: s["start"]):
        key = (reader_key(s["reader"]), s["card"] or f"phrases:{s['takes'][0].sid}")
        if key in readings:
            readings[key]["takes"] += s["takes"]
            readings[key]["end"] = s["end"]
        else:
            readings[key] = {**s, "takes": list(s["takes"])}
    cutoff = datetime.now(timezone.utc) - FEED_QUIET
    out = [(f"mtg-audio:{who}:{card}", session_view(r)) for (who, card), r in readings.items()
           if r["end"] <= cutoff and all(a.scope == "phrase" or a.sid in CARD_INFO for a in r["takes"])]
    return sorted(out, key=lambda e: e[1]["end"], reverse=True)[:limit]


def session_view(s: dict) -> dict:
    """What the feed and the page say about a session.

    "card" is the card's name and "printing" a printing to open, both None for a
    session of shared phrases only; "what" lists what was recorded, in reading order.
    The printing is the one the latest take was read from, so the page opens on the
    flavor text that was read; for takes saved before the page said which, any
    printing of the card.
    """
    takes = s["takes"]
    counts: dict[tuple[int, str], int] = {}
    for a in takes:
        counts[slot_of(a.key)] = counts.get(slot_of(a.key), 0) + 1
    order = list(SLOT_LABELS)
    what = [slot_label(*fs) + (f" ({n} takes)" if n > 1 else "")
            for fs, n in sorted(counts.items(), key=lambda i: (i[0][0], order.index(i[0][1]) if i[0][1] in order else 99))]
    first = min(takes, key=lambda a: a.when)
    view = {
        "id": f"{first.scope}:{first.sid}:{first.key}:{first.take}",  # stays the same as the session grows
        "reader": s["reader"],
        "what": what,
        "takes": len(takes),
        "start": s["start"].isoformat(),
        "end": s["end"].isoformat(),
        "card": None, "where": None, "image": None, "printing": None,
    }
    if s["card"] is not None:
        printing = next((a.printing for a in sorted(takes, key=lambda a: a.when, reverse=True)
                         if a.scope != "phrase" and a.printing and CARD_INFO.get(a.printing)), None)
        info = CARD_INFO.get(printing or first.sid) or CARD_INFO.get(s["card"])
        summary = info["summary"] if info else {"name": s["card"], "where": None, "image": None}
        view.update(card=summary["name"], where=summary["where"], image=summary["image"],
                    printing=printing or (info["id"] if info else None))
    return view


def feed_item(guid: str, v: dict, base: str) -> str:
    """One reading (a session_view) as an RSS <item>."""
    reader = v["reader"] or "An unnamed reader"
    what = names_list(v["what"])
    if v["card"] is None:
        title = f"Shared phrases — {reader}"
        text = f"{reader} recorded {what}, shared by every card with the same text."
    else:
        title = f"{v['card']} — {reader}"
        where = f" ({v['where']})" if v["where"] else ""
        text = f"{reader} recorded the {what} for {v['card']}{where}."
    link = f"{base}/card/{v['printing']}" if v["printing"] else f"{base}/"
    body = f"<p>{html.escape(text)}</p>" + (f'<p><img src="{html.escape(v["image"])}" alt="" width="244"></p>' if v["image"] else "")
    return "".join([
        "<item>",
        f"<title>{html.escape(title)}</title>",
        f"<link>{html.escape(link)}</link>",
        f'<guid isPermaLink="false">{html.escape(guid)}</guid>',
        f"<pubDate>{format_datetime(datetime.fromisoformat(v['end']).astimezone(timezone.utc))}</pubDate>",
        f"<category>{html.escape(reader)}</category>",
        f"<description>{html.escape(body)}</description>",
        "</item>",
    ])


@app.get("/feed.xml")
def feed():
    """RSS: each reader's recordings of a card, newest first. ?reader=Name for one reader's.

    See feed_readings: one item per reader per card, which appears once the first
    session has been quiet a while and then grows. The page's Recent activity
    (/api/activity) shows each session, straight away.
    """
    reader = reader_param()
    items = feed_readings(reader)
    recent = [v for _, v in items]
    base = request.host_url.rstrip("/")
    who = next((v["reader"] for v in recent if v["reader"]), request.args.get("reader", "").strip()) if reader else ""
    title = f"{SITE}: {who}" if reader else f"{SITE}: new recordings"
    self_url = f"{base}/feed.xml" + (f"?reader={urllib.parse.quote(request.args.get('reader', '').strip())}" if reader else "")
    xml = "".join([
        '<?xml version="1.0" encoding="utf-8"?>\n',
        '<rss version="2.0" xmlns:atom="http://www.w3.org/2005/Atom"><channel>',
        f"<title>{html.escape(title)}</title>",
        f"<link>{html.escape(base)}/</link>",
        f"<description>{html.escape(SITE_DESCRIPTION)}</description>",
        f'<atom:link href="{html.escape(self_url)}" rel="self" type="application/rss+xml"/>',
        "<language>en</language>",
        f"<lastBuildDate>{format_datetime(datetime.fromisoformat(recent[0]['end']).astimezone(timezone.utc))}</lastBuildDate>" if recent else "",
        *(feed_item(guid, v, base) for guid, v in items),
        "</channel></rss>\n",
    ])
    resp = Response(xml, mimetype="application/rss+xml")
    resp.headers["Cache-Control"] = "public, max-age=300"
    resp.set_etag(hashlib.sha256(xml.encode()).hexdigest()[:32])
    return resp.make_conditional(request)


@app.get("/api/activity")
def activity():
    """The feed's recent sessions as JSON, newest first: [session_view, …]. ?reader=Name for one reader's."""
    return [session_view(s) for s in recent_sessions(reader_param())], {"Cache-Control": "no-cache"}


# --- download ----------------------------------------------------------------

EXPORT = DATA / "cache" / "export"
EXPORT_VERSION = 2           # bump when what goes in the zip changes
EXPORT_NAME = "mtg-card-readings"
FAN_CONTENT_NOTICE = (f"{SITE} is unofficial Fan Content permitted under the Fan Content Policy. "
                      "Not approved/endorsed by Wizards. Portions of the materials used are property "
                      "of Wizards of the Coast. ©Wizards of the Coast LLC.")
EXPORT_README = """{site}
{rule}

Spoken readings of Magic: The Gathering card text, from {base}/
Readings as of {date}: {takes} takes by {readers} readers.

What's here
-----------
CREDITS.csv lists every take: the card, what was read, who read it, the
license, when it was recorded, the exact text, and its file.

The folders follow the site's own layout. Each slot folder holds one thing to
read, and one or more takes of it, by the same or different readers:

    oracle/a/b/<oracle_id>/<key>/      shared by every printing of a card
        0-name, 0-rules                name and rules text (1-name, 1-rules: second face)
        flavor-<hash>                  a flavor text, shared by every printing with it
    printings/c/d/<scryfall_id>/<key>/ one printing's own wording or flavor text
    phrases/<lang>/<kind>/<xx>/<key>/  mana cost, type line, power/toughness, loyalty
                                       or defense, shared by every card with that text

    <take>.mp3     the recording (take = UTC time recorded + a random suffix)
    <take>.json    what was read ("text"), who read it ("reader"), "license",
                   "recorded_at", and how the audio was processed ("processing")
    chosen.json    if present, {{"take": ...}}: the take the site plays for that
                   slot; otherwise it plays the newest. Takes marked "blank" in
                   "processing" had no voice found in them.

IDs are Scryfall's: https://scryfall.com/docs/api

Licensing
---------
Each recording is licensed by its reader under the license in its .json and
CREDITS.csv ({default} unless it says otherwise). That license covers the
reader's performance, the audio, not the words read. Credit the readers when
you use their recordings.

{notice}

Card data from Scryfall (https://scryfall.com), which isn't affiliated with
this project.
"""


def export_files() -> list[Path]:
    """What the download holds: each take's MP3 and its .json, and each slot's
    chosen.json. Not the original uploads, and not notes, which are private."""
    files = []
    for scope in SCOPE_DIRS:
        for folder in slot_folders(scope):
            for mp3 in sorted(folder.glob("*.mp3")):
                if TAKE_RE.fullmatch(mp3.stem):
                    files += [mp3] + [j for j in [folder / f"{mp3.stem}.json"] if j.is_file()]
            if (folder / CHOSEN).is_file():
                files.append(folder / CHOSEN)
    return files


def export_scope(slot: Path) -> str:
    """The scope a slot folder is in: data/<scope's folder>/…"""
    top = slot.relative_to(DATA).parts[0]
    return next(scope for scope, d in SCOPE_DIRS.items() if d == top)


def export_credits(files: list[Path], base: str) -> tuple[str, int, int]:
    """CREDITS.csv for these files: one row per take. Returns (csv, takes, readers)."""
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["card", "piece", "reader", "license", "recorded_at", "text", "file", "page"])
    readers = set()
    rows = 0
    for mp3 in (f for f in files if f.suffix == ".mp3"):
        folder = mp3.parent
        scope = export_scope(folder)
        meta = read_meta(folder / f"{mp3.stem}.json")
        card = page_url = ""
        if scope != "phrase":
            info = CARD_INFO.get(folder.parent.name)
            if info:
                card, page_url = info["summary"]["name"], f"{base}/card/{info['id']}"
        reader = " ".join((meta.get("reader") or "").split())
        readers.add(reader_key(reader))
        w.writerow([card, slot_label(*slot_of(folder.name)), reader, meta.get("license") or DEFAULT_LICENSE,
                    meta.get("recorded_at") or "", meta.get("text") or "",
                    f"{EXPORT_NAME}/{mp3.relative_to(DATA)}", page_url])
        rows += 1
    return out.getvalue(), rows, len(readers - {""})


@app.get("/download.zip")
def download():
    """Every reading as MP3, with its details, CREDITS.csv and a README, in one zip.

    Built the first time it's asked for after the readings change, then served
    from cache/export (with Range, so a broken download can resume). Original
    uploads and notes aren't included.
    """
    files = export_files()
    if not files:
        abort(404, description="nothing recorded yet")
    cards = {"printing": set(), "oracle": set()}
    for p in files:
        if (scope := export_scope(p.parent)) in cards:
            cards[scope].add(p.parent.parent.name)
    lookup_cards(cards["printing"], cards["oracle"])
    named = all(c in CARD_INFO for c in cards["printing"] | cards["oracle"])  # if Scryfall was down, build again once it's back
    stats = [(str(p.relative_to(DATA)), p.stat().st_mtime_ns, p.stat().st_size) for p in files]
    base = request.host_url.rstrip("/")
    digest = hashlib.sha256(json.dumps([EXPORT_VERSION, base, named, stats]).encode()).hexdigest()[:24]
    out = EXPORT / f"{digest}.zip"
    latest = datetime.fromtimestamp(max(m for _, m, _ in stats) / 1e9, timezone.utc)
    if not out.is_file():
        EXPORT.mkdir(parents=True, exist_ok=True)
        credits, takes, readers = export_credits(files, base)
        readme = EXPORT_README.format(site=SITE, rule="=" * len(SITE), base=base, date=latest.strftime("%Y-%m-%d"),
                                      takes=takes, readers=readers, default=DEFAULT_LICENSE, notice=FAN_CONTENT_NOTICE)
        fd, tmp = tempfile.mkstemp(dir=EXPORT, prefix=".tmp-", suffix=".zip")
        try:
            with os.fdopen(fd, "wb") as f, zipfile.ZipFile(f, "w") as z:
                z.writestr(f"{EXPORT_NAME}/README.txt", readme, compress_type=zipfile.ZIP_DEFLATED)
                z.writestr(f"{EXPORT_NAME}/CREDITS.csv", credits, compress_type=zipfile.ZIP_DEFLATED)
                for p in files:  # MP3s are compressed already
                    z.write(p, f"{EXPORT_NAME}/{p.relative_to(DATA)}",
                            compress_type=zipfile.ZIP_STORED if p.suffix == ".mp3" else zipfile.ZIP_DEFLATED)
            os.replace(tmp, out)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
        for old in EXPORT.glob("*.zip"):
            if old != out:
                old.unlink(missing_ok=True)
    return send_from_directory(EXPORT, out.name, mimetype="application/zip", conditional=True, max_age=0,
                               as_attachment=True, download_name=f"{EXPORT_NAME}-{latest:%Y-%m-%d}.zip")


# --- backup and restore -------------------------------------------------------
#
# Distinct from /download.zip: a backup is for people with the write password, and
# holds everything needed to rebuild data/: every take with its original upload,
# chosen.json and notes. data/cache isn't included (it's rebuilt as needed).
#
#     BACKUP.json        {"format", "version", "created_at", "files": {path: {"mtime_ns", "size"}}}
#     data/<path>        each file, at its path under data/
#
# The manifest keeps exact modification times, which zip can't (the Library and the
# feed order by them). Restoring checks every path, unpacks into a staging folder
# (so a bad archive changes nothing), then either merges (adds files that are
# missing, never overwrites) or replaces (data/ becomes exactly the backup).

BACKUP_FORMAT = "mtg-card-readings-backup"
BACKUP_VERSION = 1
BACKUP_MANIFEST = "BACKUP.json"
BACKUP_PREFIX = "data/"
BACKUP_LINK_SECONDS = 300
BACKUP_PART_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
BACKUP_CHUNK = 1024 * 1024
MAX_RESTORE_BYTES = int(os.environ.get("MTG_AUDIO_MAX_RESTORE_BYTES", 20 * 1024**3))  # 20 GiB
STORED_TYPES = set(AUDIO_TYPES)  # compressed already


def backup_files() -> list[Path]:
    """Every file a backup holds: the scope folders' regular files, minus half-written temp files."""
    files = []
    for top in SCOPE_DIRS.values():
        root = DATA / top
        if root.is_dir():
            files += sorted(p for p in root.rglob("*")
                            if p.is_file() and not p.is_symlink()
                            and all(BACKUP_PART_RE.fullmatch(part) for part in p.relative_to(DATA).parts))
    return files


def backup_path(rel: str) -> Path | None:
    """Where a backed-up file goes under data/, or None if the path isn't one a backup can hold."""
    parts = rel.split("/")
    if len(parts) < 2 or parts[0] not in SCOPE_DIRS.values() or not all(BACKUP_PART_RE.fullmatch(p) for p in parts):
        return None
    return DATA.joinpath(*parts)


class _Chunks:
    """A write-only file for zipfile that hands back what's been written so far."""

    def __init__(self):
        self.buf = bytearray()

    def write(self, b) -> int:
        self.buf += b
        return len(b)

    def flush(self) -> None:
        pass

    def take(self) -> bytes:
        out = bytes(self.buf)
        self.buf.clear()
        return out


def backup_stream(files: list[Path]):
    """The backup zip, generated piece by piece (nothing is built on disk)."""
    stats = {str(p.relative_to(DATA)): p.stat() for p in files}
    manifest = {
        "format": BACKUP_FORMAT,
        "version": BACKUP_VERSION,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "files": {rel: {"mtime_ns": s.st_mtime_ns, "size": s.st_size} for rel, s in stats.items()},
    }
    out = _Chunks()
    with zipfile.ZipFile(out, "w") as z:  # out can't seek, so zipfile writes data descriptors
        z.writestr(BACKUP_MANIFEST, json.dumps(manifest, indent=1), compress_type=zipfile.ZIP_DEFLATED)
        yield out.take()
        for p in files:
            rel = str(p.relative_to(DATA))
            info = zipfile.ZipInfo(BACKUP_PREFIX + rel, time.gmtime(stats[rel].st_mtime)[:6])
            info.compress_type = zipfile.ZIP_STORED if p.suffix in STORED_TYPES else zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            try:
                with p.open("rb") as src, z.open(info, "w", force_zip64=stats[rel].st_size > 2**31) as dst:
                    while chunk := src.read(BACKUP_CHUNK):
                        dst.write(chunk)
                        yield out.take()
            except FileNotFoundError:  # deleted since the listing; its manifest entry is ignored on restore
                continue
            yield out.take()
    yield out.take()


def backup_ticket(expires: int) -> str:
    sig = hmac.new(WRITE_TOKEN.encode(), f"backup:{expires}".encode(), hashlib.sha256).hexdigest()
    return f"{expires}.{sig}"


def valid_backup_ticket(ticket: str) -> bool:
    expires, _, _ = ticket.partition(".")
    return (expires.isdigit() and int(expires) >= time.time()
            and hmac.compare_digest(ticket.encode(), backup_ticket(int(expires)).encode()))


@app.get("/api/backup/link")
def backup_link():
    """A link to /backup.zip that works for a few minutes without the password, so the
    browser can download it as a file (a plain link can't send the Authorization header)."""
    if not authorized():
        abort(401, description="password required")
    ticket = backup_ticket(int(time.time()) + BACKUP_LINK_SECONDS)
    return {"url": f"/backup.zip?ticket={ticket}"}, {"Cache-Control": "no-store"}


@app.get("/backup.zip")
def backup():
    """Everything in data/ but the cache, for restoring with PUT /api/backup or `flask restore`.
    Needs the password (Authorization: Bearer …) or a ticket from /api/backup/link."""
    if not (authorized() or valid_backup_ticket(request.args.get("ticket", ""))):
        abort(401, description="password required")
    name = f"{BACKUP_FORMAT}-{datetime.now(timezone.utc):%Y%m%d-%H%M%S}.zip"
    resp = Response(backup_stream(backup_files()), mimetype="application/zip")
    resp.headers["Content-Disposition"] = f'attachment; filename="{name}"'
    resp.headers["Cache-Control"] = "no-store"
    return resp


class BackupError(ValueError):
    pass


def restore_backup(archive: Path, replace: bool = False, dry_run: bool = False) -> dict:
    """Restore a backup zip into data/. Returns counts: added, skipped (merge: already
    there), removed (replace: files that weren't in the backup). Raises BackupError if
    the archive isn't a usable backup, before anything is changed."""
    try:
        z = zipfile.ZipFile(archive)
    except (zipfile.BadZipFile, OSError) as e:
        raise BackupError(f"not a zip file: {e}") from None
    with z:
        try:
            manifest = json.loads(z.read(BACKUP_MANIFEST))
        except (KeyError, ValueError):
            raise BackupError(f"no {BACKUP_MANIFEST}: not a backup made by this app") from None
        if not isinstance(manifest, dict) or manifest.get("format") != BACKUP_FORMAT:
            raise BackupError(f"{BACKUP_MANIFEST} isn't a {BACKUP_FORMAT} manifest")
        if not isinstance(manifest.get("version"), int) or manifest["version"] > BACKUP_VERSION:
            raise BackupError(f"backup format version {manifest.get('version')!r} is newer than this app understands")
        mtimes = {rel: f.get("mtime_ns") for rel, f in (manifest.get("files") or {}).items() if isinstance(f, dict)}
        members: dict[str, zipfile.ZipInfo] = {}
        for info in z.infolist():
            if info.filename == BACKUP_MANIFEST or info.is_dir():
                continue
            rel = info.filename.removeprefix(BACKUP_PREFIX)
            if not info.filename.startswith(BACKUP_PREFIX) or backup_path(rel) is None:
                raise BackupError(f"unexpected path in backup: {info.filename!r}")
            if rel in members:
                raise BackupError(f"path appears twice in backup: {info.filename!r}")
            members[rel] = info

        incoming = set(members)
        existing = {str(p.relative_to(DATA)) for p in backup_files()}
        if replace:
            counts = {"added": len(incoming), "skipped": 0, "removed": len(existing - incoming)}
        else:
            counts = {"added": len(incoming - existing), "skipped": len(incoming & existing), "removed": 0}
        if dry_run:
            return counts

        DATA.mkdir(parents=True, exist_ok=True)
        staging = Path(tempfile.mkdtemp(dir=DATA, prefix=".restore-"))
        try:
            for rel, info in members.items():  # unpacking checks every file's CRC
                if not replace and rel in existing:
                    continue
                dest = staging.joinpath(*rel.split("/"))
                dest.parent.mkdir(parents=True, exist_ok=True)
                with z.open(info) as src, dest.open("wb") as dst:
                    shutil.copyfileobj(src, dst, BACKUP_CHUNK)
                dest.chmod(0o644)
                mtime = mtimes.get(rel)
                if not isinstance(mtime, int):
                    mtime = int(datetime(*info.date_time, tzinfo=timezone.utc).timestamp() * 1e9)
                os.utime(dest, ns=(mtime, mtime))
            if replace:
                old = staging / ".old"
                old.mkdir()
                moved: list[tuple[Path, Path]] = []  # (from, to), to undo if a move fails
                try:
                    for top in SCOPE_DIRS.values():
                        for src, dest in ((DATA / top, old / top), (staging / top, DATA / top)):
                            if src.exists():
                                os.replace(src, dest)
                                moved.append((src, dest))
                except BaseException:
                    for src, dest in reversed(moved):
                        os.replace(dest, src)
                    raise
            else:
                for rel in sorted(incoming - existing):
                    src, dest = staging.joinpath(*rel.split("/")), DATA.joinpath(*rel.split("/"))
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    if dest.exists():  # written since we looked
                        counts["added"] -= 1
                        counts["skipped"] += 1
                        continue
                    os.replace(src, dest)
        finally:
            shutil.rmtree(staging, ignore_errors=True)
        shutil.rmtree(JOINED, ignore_errors=True)  # whole cards joined from files that may have changed
        return counts


@app.put("/api/backup")
def put_backup():
    """Restore a backup zip (the request body). ?mode=merge (the default) adds what's
    missing and never overwrites; ?mode=replace makes data/ exactly the backup."""
    mode = request.args.get("mode", "merge")
    if mode not in ("merge", "replace"):
        abort(400, description="mode must be merge or replace")
    request.max_content_length = MAX_RESTORE_BYTES  # backups are bigger than any one upload (None would mean MAX_UPLOAD_BYTES)
    EXPORT.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=EXPORT.parent, prefix=".tmp-restore-", suffix=".zip") as tmp:
        shutil.copyfileobj(request.stream, tmp, BACKUP_CHUNK)
        tmp.flush()
        try:
            counts = restore_backup(Path(tmp.name), replace=mode == "replace")
        except BackupError as e:
            abort(400, description=str(e))
    return {"mode": mode, **counts}


@app.cli.command("backup")
@click.argument("out", type=click.Path(dir_okay=False, allow_dash=True), required=False)
def backup_command(out):
    """Write a backup zip to OUT ('-' for stdout; default: a dated file here).

    From Docker: docker exec mtg_audio flask --app app backup - > backup.zip"""
    out = out or f"{BACKUP_FORMAT}-{datetime.now(timezone.utc):%Y%m%d-%H%M%S}.zip"
    files = backup_files()
    with click.open_file(out, "wb", atomic=out != "-") as f:
        for chunk in backup_stream(files):
            f.write(chunk)
    if out != "-":
        print(f"backed up {len(files)} files to {out}")


@app.cli.command("restore")
@click.argument("archive", type=click.Path(dir_okay=False, allow_dash=True))
@click.option("--replace", is_flag=True, help="Make data/ exactly the backup, removing files that aren't in it.")
@click.option("--dry-run", is_flag=True, help="Check the backup and say what would change.")
def restore_command(archive, replace, dry_run):
    """Restore a backup zip ('-' for stdin). By default it merges: files already
    in data/ are kept, and only missing ones are added.

    From Docker: docker exec -i mtg_audio flask --app app restore - < backup.zip"""
    with tempfile.TemporaryDirectory() as tmpdir:
        if archive == "-":
            path = Path(tmpdir) / "backup.zip"
            with path.open("wb") as f:
                shutil.copyfileobj(sys.stdin.buffer, f, BACKUP_CHUNK)
        else:
            path = Path(archive)
        try:
            counts = restore_backup(path, replace=replace, dry_run=dry_run)
        except BackupError as e:
            raise click.ClickException(str(e))
    verb = "would" if dry_run else "did"
    print(f"{verb} {'replace' if replace else 'merge'}: {counts['added']} added, "
          f"{counts['skipped']} already there, {counts['removed']} removed")


# --- random flavor text -------------------------------------------------------

FLAVOR_RECENT = 20  # how many just-played takes ?not= can list


def flavor_takes(reader: str = "") -> list[Item]:
    """Every flavor take with a voice in it (only the reader's, given one in reader_key form)."""
    out = []
    for scope in CARD_SCOPES:
        for folder in slot_folders(scope):
            if slot_of(folder.name)[1] == "flavor" and (slot := load_slot(folder)):
                ref = (scope, folder.parent.name, folder.name)
                out += [(ref, t) for t in slot.takes if not t.blank and (not reader or t.reader == reader)]
    return out


def face_flavors(card: dict) -> list[str | None]:
    """Each face's flavor text. Mirrors flavorScript() in static/app.js."""
    return [face.get("flavor_text") or (card.get("flavor_text") if i == 0 else None)
            for i, face in enumerate(card.get("card_faces") or [card])]


@lru_cache(maxsize=1024)
def cached_card(sid: str) -> dict:
    """fetch_card(), kept until restart. Failures raise, so they aren't cached."""
    return fetch_card(sid)


@lru_cache(maxsize=1024)
def flavor_printing(oid: str, key: str) -> str | None:
    """The first printing of an Oracle card with this flavor text (key = flavor_key):
    the earliest English one, else the earliest in any language; None if none has it.
    Failures raise, so they aren't cached."""
    for query in (f"oracleid:{oid}", f"oracleid:{oid} lang:any"):
        url = f"{SCRYFALL_API}/cards/search?" + urllib.parse.urlencode(
            {"q": query, "unique": "prints", "order": "released", "dir": "asc", "include_extras": "true"})
        while url:
            try:
                data = fetch_json(url, timeout=15)
            except urllib.error.HTTPError as e:
                if e.code == 404:  # nothing matched
                    break
                raise
            for card in data.get("data", []):
                if any(text and flavor_key(text) == key for text in face_flavors(card)):
                    return card["id"]
            url = data.get("next_page") if data.get("has_more") else None
            if url:
                time.sleep(0.1)  # be polite to Scryfall
    return None


def flavor_card(ref: Ref, take: Take) -> tuple[dict, int] | None:
    """The printing a flavor take was read from, and the face its flavor text is on.

    A printing's own reading is its own; a shared one names the printing it was read
    from (meta "printing", saved since December 2026 or set by flavor-printings),
    else the first printing with that flavor text. None if Scryfall can't say.
    """
    scope, sid, key = ref
    try:
        if scope == "printing":
            return cached_card(sid), slot_of(key)[0]
        printing = take.meta.get("printing")
        if not (isinstance(printing, str) and UUID_RE.fullmatch(printing)):
            printing = flavor_printing(sid, key)
        if not printing:
            return None
        card = cached_card(printing)
    except (urllib.error.URLError, TimeoutError, ValueError) as e:
        app.logger.warning("couldn't find the card for flavor take %s: %s", take.id, e)
        return None
    face = next((i for i, text in enumerate(face_flavors(card)) if text and flavor_key(text) == key), 0)
    return card, face


@app.get("/api/flavor/random")
def random_flavor():
    """A random flavor take and the card it's from, for the flavor shuffle (/flavor).

    ?reader=Name picks only that reader's takes. ?not=<take>,<take>,… (just played,
    newest first) are skipped while anything else is left, and the first of them
    even then, so nothing plays twice in a row unless it's the only one.
    """
    takes = flavor_takes(reader_param())
    if not takes:
        abort(404, description="no flavor readings by that reader yet" if reader_param() else "no flavor readings yet")
    recent = [t for t in request.args.get("not", "").split(",") if TAKE_RE.fullmatch(t)][:FLAVOR_RECENT]
    ref, take = random.choice([x for x in takes if x[1].id not in recent]
                              or [x for x in takes if x[1].id != recent[0]]
                              or takes)
    return flavor_info(ref, take), {"Cache-Control": "no-store"}


def find_flavor_take(tid: str) -> tuple[Ref, Take] | None:
    """The flavor take with this ID, wherever it is (blank ones too: a link names it)."""
    for scope in CARD_SCOPES:
        for folder in slot_folders(scope):
            if slot_of(folder.name)[1] == "flavor" and any(folder.glob(f"{tid}.*")) and (slot := load_slot(folder)):
                if take := next((t for t in slot.takes if t.id == tid), None):
                    return (scope, folder.parent.name, folder.name), take
    return None


@app.get("/api/flavor/<tid>")
def one_flavor(tid):
    """One flavor take and its card, as /api/flavor/random gives them: for /flavor/<take>."""
    if not TAKE_RE.fullmatch(tid) or not (found := find_flavor_take(tid)):
        abort(404, description="no such flavor reading")
    return flavor_info(*found)


def flavor_info(ref: Ref, take: Take) -> dict:
    """A flavor take's details, its audio and the card it's from (None if Scryfall can't say)."""
    scope, sid, key = ref
    out = {**take.info(), "audio": url_for("get_take", scope=scope, sid=sid, key=key, take=take.id), "card": None}
    if found := flavor_card(ref, take):
        card, i = found
        faces = card.get("card_faces") or [card]
        face = faces[min(i, len(faces) - 1)]
        images = face.get("image_uris") or card.get("image_uris") or faces[0].get("image_uris") or {}
        summary = card_summary(card)
        out["card"] = {
            "id": card["id"],
            "name": face.get("printed_name") or face.get("name") or summary["name"],
            "where": summary["where"],
            "artist": face.get("artist") or card.get("artist"),
            "image": images.get("large") or images.get("normal"),
            "scryfall_uri": card.get("scryfall_uri"),
        }
    return out


@app.cli.command("flavor-printings")
@click.option("--dry-run", is_flag=True, help="Only say what would be set.")
def flavor_printings(dry_run):
    """Record which printing each shared flavor take was read from ("printing" in its
    metadata), for takes saved before the page sent it: the first printing with that
    flavor text (see flavor_printing). Keeps modification times. Safe to run again.

    Run in the container: docker exec mtg_audio flask --app app flavor-printings --dry-run
    """
    done = missing = 0
    for folder in slot_folders("oracle"):
        if slot_of(folder.name)[1] != "flavor":
            continue
        oid, key = folder.parent.name, folder.name
        for path in sorted(folder.glob("*.json")):
            meta = read_meta(path) if TAKE_RE.fullmatch(path.stem) else {}
            if not meta or meta.get("printing") or (meta.get("processing") or {}).get("blank"):
                continue
            try:
                printing = flavor_printing(oid, key)
                card = cached_card(printing) if printing else None
            except (urllib.error.URLError, TimeoutError, ValueError) as e:
                print(f"failed      {path.relative_to(DATA)}: {e}")
                missing += 1
                continue
            if not card:
                print(f"not found   {path.relative_to(DATA)}")
                missing += 1
                continue
            print(f"{'would set' if dry_run else 'set      '}   {path.relative_to(DATA)} -> {card['name']}, "
                  f"{card.get('set_name')} ({card.get('set', '').upper()}) #{card.get('collector_number')}, {card.get('released_at')}")
            done += 1
            if dry_run:
                continue
            meta["printing"] = printing
            st = path.stat()
            atomic_write(path, json.dumps(meta, ensure_ascii=False, indent=2).encode("utf-8"))
            os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
            time.sleep(0.1)
    print(f"{done} {'to set' if dry_run else 'set'}, {missing} not found")


# --- notes -------------------------------------------------------------------

@app.get(f"/api/{CARD_SCOPE}/<sid>/notes")
def get_notes(scope, sid):
    path = scope_dir(scope, valid_id(sid)) / "notes.md"
    if not path.is_file():
        abort(404, description="no notes")
    resp = Response(path.read_text(encoding="utf-8"), mimetype="text/markdown")
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.put(f"/api/{CARD_SCOPE}/<sid>/notes")
def put_notes(scope, sid):
    """Body is the raw Markdown. A blank body deletes the notes."""
    sid = valid_id(sid)
    data = request.get_data()
    if len(data) > MAX_NOTES_BYTES:
        abort(413, description="notes too large")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        abort(400, description="notes must be UTF-8")
    folder = scope_dir(scope, sid)
    if text.strip():
        atomic_write(folder / "notes.md", text.encode("utf-8"))
    else:
        (folder / "notes.md").unlink(missing_ok=True)
        prune(folder)
    return status(scope, sid)


# --- plumbing ----------------------------------------------------------------

@app.errorhandler(HTTPException)
def json_error(e: HTTPException):
    if request.path.startswith("/api/"):
        return {"error": e.description}, e.code
    return e


@app.after_request
def cors(resp):
    if request.path.startswith("/api/") and request.method in ("GET", "HEAD", "POST", "OPTIONS"):
        resp.headers["Access-Control-Allow-Origin"] = CORS_ORIGIN
        resp.headers["Access-Control-Allow-Methods"] = "GET, POST"
        resp.headers["Access-Control-Allow-Headers"] = "Content-Type"
        resp.headers["Vary"] = "Origin"
    return resp


if __name__ == "__main__":
    # Bound to localhost only: there's no auth on the write routes.
    app.run(host="127.0.0.1", port=int(os.environ.get("PORT", 5050)), debug=bool(os.environ.get("DEBUG")))
