"""Audio readings of Magic card text, keyed by Scryfall IDs.

Two scopes, each sharded like Scryfall's image CDN:

    data/oracle/a/b/<oracle_id>/      shared by every printing of a card
        0-text.mp3                    card text in current Oracle wording
        0-text.json                   what was read, who read it, license, when
        1-text.mp3                    second face, for multi-face cards
        flavor-3f9a1c2b7d04.mp3       a flavor text, shared by every printing
        flavor-3f9a1c2b7d04.json      that has it (key = hash of the text)

    data/printings/c/d/<scryfall_id>/ one printing (set + number + language)
        0-text.mp3                    optional: this printing's own wording;
        0-text.json                   overrides the shared Oracle reading
        0-flavor.mp3                  optional: this printing's own flavor
        0-flavor.json                 reading; overrides the shared one
        notes.md                      optional free-form notes

A printing's reading key is "<face>-<slot>": face is the index into Scryfall's
card_faces (0 for single-faced cards), slot is "text" or "flavor". Oracle scope
has "<face>-text" and "flavor-<hash>" (see flavor_key).

Resolving what to play for a printing, per face i:
    card text = printing "<i>-text" if present, else oracle "<i>-text"
    flavor    = printing "<i>-flavor" if present, else oracle "flavor-<hash of its flavor text>"
"""

import hashlib
import hmac
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unicodedata
import urllib.error
import urllib.request
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path

import click
from flask import Flask, Response, abort, redirect, request, send_from_directory, url_for
from werkzeug.exceptions import HTTPException

ROOT = Path(__file__).resolve().parent
DATA = Path(os.environ.get("MTG_AUDIO_DATA", ROOT / "data")).resolve()
DEFAULT_LICENSE = os.environ.get("MTG_AUDIO_LICENSE", "CC BY-NC 4.0")

# Password for anything that changes data (and for reading notes). Unset means
# open, which is only meant for running locally on 127.0.0.1.
WRITE_TOKEN = os.environ.get("MTG_AUDIO_WRITE_TOKEN", "")
if os.environ.get("MTG_AUDIO_REQUIRE_TOKEN") and not WRITE_TOKEN:
    sys.exit("MTG_AUDIO_WRITE_TOKEN must be set (MTG_AUDIO_REQUIRE_TOKEN is on)")

SCOPE_DIRS = {"printing": "printings", "oracle": "oracle"}
SCOPE = "<any(printing, oracle):scope>"
KEY_RES = {
    "printing": re.compile(r"[0-9]-(?:text|flavor)"),
    "oracle": re.compile(r"[0-9]-text|flavor-[0-9a-f]{12}"),
}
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
META_LIMITS = {"text": 20_000, "reader": 200, "license": 100}

# Readings are converted to MP3 so links and embeds play everywhere (webm and
# ogg don't, on some devices). The upload is kept as <key>.source.<ext> so it can
# be re-encoded later. Without ffmpeg (e.g. running locally), uploads are stored
# as they are.
FFMPEG = shutil.which("ffmpeg")
MP3_ARGS = ["-vn", "-ac", "1", "-ar", "44100", "-c:a", "libmp3lame", "-b:a", "96k"]  # mono speech
FFMPEG_TIMEOUT = 300
MAX_UPLOAD_BYTES = 50 * 1024 * 1024
MAX_NOTES_BYTES = 1024 * 1024
MAX_LOOKUP_IDS = 1000

# Read-only requests (GET, and POST /api/lookup) may come from scryfall.com, e.g.
# a future userscript. Writes use PUT/DELETE, which need a CORS preflight we never
# approve, so other sites can't change your files.
CORS_ORIGIN = "https://scryfall.com"

app = Flask(__name__, static_folder=str(ROOT / "static"), static_url_path="/static")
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


def valid_key(scope: str, key: str) -> str:
    if not KEY_RES[scope].fullmatch(key):
        hint = '"0-text" or "flavor-<12 hex>"' if scope == "oracle" else '"0-text" or "1-flavor"'
        abort(400, description=f"{scope} reading must look like {hint}")
    return key


# Flavor text isn't part of Oracle, but reprints often reuse it. A shared flavor
# reading is keyed by a hash of the text, so every printing with the same flavor
# finds it. Normalizing first means line breaks, spacing and quote/dash styles
# don't matter. Mirrors flavorKey() in static/app.js; change both together.
FLAVOR_SPACE_RE = re.compile(r"[ \t\r\n\u00a0]+")
FLAVOR_CHARS = str.maketrans({"\u2014": "-", "\u2013": "-", "\u201c": '"', "\u201d": '"', "\u2018": "'", "\u2019": "'"})


def flavor_key(text: str) -> str:
    norm = FLAVOR_SPACE_RE.sub(" ", unicodedata.normalize("NFC", text).translate(FLAVOR_CHARS)).strip(" ")
    return "flavor-" + hashlib.sha256(norm.encode("utf-8")).hexdigest()[:12]


def scope_dir(scope: str, sid: str) -> Path:
    return DATA / SCOPE_DIRS[scope] / sid[0] / sid[1] / sid


def audio_files(folder: Path, key: str) -> list[Path]:
    return [p for ext in AUDIO_TYPES if (p := folder / f"{key}{ext}").is_file()]


def read_meta(path: Path) -> dict:
    try:
        meta = json.loads(path.read_text(encoding="utf-8"))
        return meta if isinstance(meta, dict) else {}
    except (OSError, ValueError):
        return {}


def status(scope: str, sid: str) -> dict:
    folder = scope_dir(scope, sid)
    readings = {}
    if folder.is_dir():
        for audio in sorted(folder.iterdir()):
            key = audio.stem
            if audio.suffix in AUDIO_TYPES and KEY_RES[scope].fullmatch(key) and key not in readings:
                meta = read_meta(folder / f"{key}.json")
                readings[key] = {
                    "audio": audio.name,
                    "text": meta.get("text"),
                    "reader": meta.get("reader"),
                    "license": meta.get("license"),
                    "recorded_at": meta.get("recorded_at"),
                }
    return {"scope": scope, "id": sid, "notes": (folder / "notes.md").is_file(), "readings": readings}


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


def to_mp3(data: bytes, ext: str, workdir: Path) -> bytes:
    """Encode audio as MP3. Raises CalledProcessError/TimeoutExpired on bad input."""
    with tempfile.TemporaryDirectory(dir=workdir, prefix=".tmp-") as tmp:
        src, out = Path(tmp) / f"in{ext}", Path(tmp) / "out.mp3"
        src.write_bytes(data)
        subprocess.run(
            [FFMPEG, "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-i", str(src), *MP3_ARGS, str(out)],
            check=True, capture_output=True, timeout=FFMPEG_TIMEOUT,
        )
        return out.read_bytes()


def store_audio(folder: Path, key: str, data: bytes, ext: str) -> None:
    """Save a reading's audio (as MP3 when ffmpeg is available) and drop older formats."""
    folder.mkdir(parents=True, exist_ok=True)
    source = None
    if FFMPEG and ext != ".mp3":
        mp3 = to_mp3(data, ext, folder)  # first, so bad input fails before anything changes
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


def prune(folder: Path) -> None:
    """Remove a reading folder, and its empty shard folders, once nothing is left."""
    for path in (folder, folder.parent, folder.parent.parent):
        try:
            path.rmdir()
        except OSError:
            return


def form_field(name: str) -> str:
    value = request.form.get(name, "")
    if len(value) > META_LIMITS[name]:
        abort(400, description=f"{name} is too long")
    return value


def normalize_newlines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def id_list(body: dict, field: str) -> list[str]:
    ids = body.get(field, [])
    if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
        abort(400, description=f"{field} must be a list of strings")
    return [valid_id(i) for i in ids]


# --- pages -------------------------------------------------------------------

STATIC = Path(app.static_folder)
VERSIONED_ASSETS = ("app.js", "style.css")


@app.get("/")
def index():
    """The page, with ?v=<content hash> on its JS and CSS.

    Proxies like Nginx Proxy Manager ("Cache Assets") cache .js/.css for a long
    time regardless of our headers; a new URL per version makes redeploys show
    up on the next reload.
    """
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    for name in VERSIONED_ASSETS:
        digest = hashlib.sha256((STATIC / name).read_bytes()).hexdigest()[:12]
        html = html.replace(f'"/static/{name}"', f'"/static/{name}?v={digest}"')
    resp = Response(html, mimetype="text/html")
    resp.headers["Cache-Control"] = "no-cache"
    return resp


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

@app.get(f"/api/{SCOPE}/<sid>")
def get_status(scope, sid):
    return status(scope, valid_id(sid))


@app.post("/api/lookup")
def lookup():
    """Body: {"ids": [scryfall ids], "oracle_ids": [oracle ids]}.

    Returns {"printings": {id: status}, "oracle": {oracle_id: status}}.
    """
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        abort(400, description='expected {"ids": [...], "oracle_ids": [...]}')
    ids, oracle_ids = id_list(body, "ids"), id_list(body, "oracle_ids")
    if len(ids) + len(oracle_ids) > MAX_LOOKUP_IDS:
        abort(400, description=f"at most {MAX_LOOKUP_IDS} ids per lookup")
    return {
        "printings": {sid: status("printing", sid) for sid in ids},
        "oracle": {oid: status("oracle", oid) for oid in oracle_ids},
    }


@app.get("/api/library")
def library():
    """Every printing and Oracle card with readings or notes, newest first."""
    items = []
    for scope, dirname in SCOPE_DIRS.items():
        for folder in (DATA / dirname).glob("*/*/*"):
            if not folder.is_dir() or not UUID_RE.fullmatch(folder.name):
                continue
            s = status(scope, folder.name)
            if not s["readings"] and not s["notes"]:
                continue
            files = [p for p in folder.iterdir() if p.is_file() and not p.name.startswith(".")]
            s["updated"] = max(p.stat().st_mtime for p in files)
            items.append(s)
    items.sort(key=lambda i: i["updated"], reverse=True)
    return items


# --- readings ----------------------------------------------------------------

@app.get(f"/api/{SCOPE}/<sid>/audio/<key>")
def get_audio(scope, sid, key):
    found = audio_files(scope_dir(scope, valid_id(sid)), valid_key(scope, key))
    if not found:
        abort(404, description="no reading recorded")
    path = found[0]
    # conditional=True gives Range requests, so players can seek (and Safari plays).
    return send_from_directory(
        path.parent, path.name,
        mimetype=AUDIO_TYPES[path.suffix], conditional=True, max_age=0,
    )


@app.put(f"/api/{SCOPE}/<sid>/audio/<key>")
def put_audio(scope, sid, key):
    """Multipart form: audio (file), text (what was read), reader, license.

    Replaces any existing reading for this key.
    """
    sid, key = valid_id(sid), valid_key(scope, key)
    upload = request.files.get("audio")
    if upload is None:
        abort(400, description='expected a multipart form with an "audio" file')
    ext = Path(upload.filename or "").suffix.lower()
    if ext not in AUDIO_TYPES:
        abort(400, description=f"audio must be one of: {', '.join(e[1:] for e in AUDIO_TYPES)}")
    data = upload.read()
    if not data:
        abort(400, description="audio file is empty")
    meta = {
        # Browsers send multipart text fields with CRLF line endings; store plain \n
        # so the text matches Scryfall's and the page's change check.
        "text": normalize_newlines(form_field("text")),
        "reader": form_field("reader").strip(),
        "license": form_field("license").strip() or DEFAULT_LICENSE,
        "recorded_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }

    if key.startswith("flavor-") and flavor_key(meta["text"]) != key:
        abort(400, description="the text doesn't match this flavor reading's key")

    folder = scope_dir(scope, sid)
    try:
        store_audio(folder, key, data, ext)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
        stderr = getattr(e, "stderr", b"") or b""
        app.logger.warning("ffmpeg failed for %s/%s/%s: %s", scope, sid, key, stderr.decode(errors="replace")[-500:])
        prune(folder)
        abort(400, description="couldn't read that audio file")
    atomic_write(folder / f"{key}.json", json.dumps(meta, ensure_ascii=False, indent=2).encode("utf-8"))
    return status(scope, sid)


SCRYFALL_API = "https://api.scryfall.com"


def fetch_json(url: str, timeout: float) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": "mtg_audio/1.0", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.load(resp)


def fetch_card(sid: str) -> dict:
    """One printing's data from Scryfall."""
    return fetch_json(f"{SCRYFALL_API}/cards/{sid}", timeout=10)


def shared_refs(card: dict) -> list[dict[str, tuple[str, str]]]:
    """For each face of a printing, where its shared readings live.

    {"text": (oracle_id, key), "flavor": (oracle_id, "flavor-<hash>")}, either
    missing when there's none. Card text is usually (card oracle_id, "<face>-text");
    on reversible cards each face is its own Oracle card, so it's (face oracle_id,
    "0-text"). Mirrors oracleRef() and flavorScript() in static/app.js.
    """
    card_oid = card.get("oracle_id")
    refs = []
    for i, face in enumerate(card.get("card_faces") or [card]):
        face_oid = face.get("oracle_id") if face is not card else None
        if face_oid and face_oid != card_oid:
            oid, text_key = face_oid, "0-text"
        else:
            oid, text_key = card_oid, f"{i}-text"
        ref = {}
        if oid and UUID_RE.fullmatch(oid):
            ref["text"] = (oid, text_key)
            flavor = face.get("flavor_text") or (card.get("flavor_text") if i == 0 else None)
            if flavor:
                ref["flavor"] = (oid, flavor_key(flavor))
        refs.append(ref)
    return refs


@lru_cache(maxsize=4096)
def printing_refs(sid: str) -> tuple[dict[str, tuple[str, str]], ...]:
    """shared_refs() for a printing, from Scryfall.

    Cached for the life of the process (a redeploy clears it); failures raise, so
    they aren't cached.
    """
    return tuple(shared_refs(fetch_card(sid)))


@app.get("/api/printing/<sid>/play/<key>")
def play(sid, key):
    """Redirect to the audio a printing actually plays, for linking and embedding.

    The printing's own reading if it has one, otherwise the shared one: the
    Oracle reading for card text, the reading of the same flavor text for flavor.
    """
    sid, key = valid_id(sid), valid_key("printing", key)
    if audio_files(scope_dir("printing", sid), key):
        return redirect(url_for("get_audio", scope="printing", sid=sid, key=key))
    try:
        refs = printing_refs(sid)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            abort(404, description="Scryfall doesn't know that printing")
        abort(502, description=f"Scryfall lookup failed (HTTP {e.code})")
    except (urllib.error.URLError, TimeoutError, ValueError):
        abort(502, description="Scryfall lookup failed")
    face, slot = key.split("-")
    ref = refs[int(face)].get(slot) if int(face) < len(refs) else None
    if ref and audio_files(scope_dir("oracle", ref[0]), ref[1]):
        return redirect(url_for("get_audio", scope="oracle", sid=ref[0], key=ref[1]))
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


@app.delete(f"/api/{SCOPE}/<sid>/audio/<key>")
def delete_audio(scope, sid, key):
    sid, key = valid_id(sid), valid_key(scope, key)
    folder = scope_dir(scope, sid)
    for path in audio_files(folder, key) + source_files(folder, key):
        path.unlink(missing_ok=True)
    (folder / f"{key}.json").unlink(missing_ok=True)
    prune(folder)
    return status(scope, sid)


@app.cli.command("transcode")
def transcode_existing():
    """Convert existing non-MP3 readings to MP3, keeping the originals as sources.

    Run in the container: docker exec mtg_audio flask --app app transcode
    """
    if not FFMPEG:
        sys.exit("ffmpeg not found")
    done = failed = 0
    for scope, dirname in SCOPE_DIRS.items():
        for folder in sorted((DATA / dirname).glob("*/*/*")):
            for audio in sorted(folder.iterdir()):
                if audio.suffix == ".mp3" or audio.suffix not in AUDIO_TYPES or not KEY_RES[scope].fullmatch(audio.stem):
                    continue
                try:
                    store_audio(folder, audio.stem, audio.read_bytes(), audio.suffix)
                    done += 1
                    print(f"converted {scope}/{folder.name}/{audio.name}")
                except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
                    failed += 1
                    print(f"FAILED    {scope}/{folder.name}/{audio.name}")
    print(f"{done} converted, {failed} failed")


@app.cli.command("share-flavor")
@click.option("--dry-run", is_flag=True, help="Only say what would move.")
def share_flavor(dry_run):
    """Move printings' flavor readings to the shared slot for their flavor text.

    For readings made before flavor readings were shared. A reading moves only if
    it was recorded from the printing's current flavor text and nothing is in the
    shared slot yet; the rest stay as printing-specific readings.
    Run in the container: docker exec mtg_audio flask --app app share-flavor
    """
    for folder in sorted((DATA / "printings").glob("*/*/*")):
        sid = folder.name
        keys = sorted(p.stem for p in folder.iterdir()
                      if p.suffix in AUDIO_TYPES and re.fullmatch(r"[0-9]-flavor", p.stem))
        if not keys:
            continue
        try:
            refs = printing_refs(sid)
        except (urllib.error.URLError, TimeoutError, ValueError) as e:
            print(f"SKIPPED   {sid}: Scryfall lookup failed ({e})")
            continue
        for key in keys:
            face = int(key[0])
            ref = refs[face].get("flavor") if face < len(refs) else None
            meta = read_meta(folder / f"{key}.json")
            where = f"printing {sid} {key}"
            if not ref:
                print(f"kept      {where}: Scryfall has no flavor text there")
            elif flavor_key(meta.get("text") or "") != ref[1]:
                print(f"kept      {where}: recorded from different text than the current flavor text")
            elif audio_files(scope_dir("oracle", ref[0]), ref[1]):
                print(f"kept      {where}: oracle {ref[0]} already has {ref[1]}")
            else:
                print(f"{'would move' if dry_run else 'moved    '} {where} -> oracle {ref[0]} {ref[1]}")
                if dry_run:
                    continue
                dest = scope_dir("oracle", ref[0])
                dest.mkdir(parents=True, exist_ok=True)
                for path in audio_files(folder, key) + source_files(folder, key) + [folder / f"{key}.json"]:
                    if path.is_file():
                        os.replace(path, dest / (ref[1] + path.name[len(key):]))
        if not dry_run:
            prune(folder)


# --- notes -------------------------------------------------------------------

@app.get(f"/api/{SCOPE}/<sid>/notes")
def get_notes(scope, sid):
    path = scope_dir(scope, valid_id(sid)) / "notes.md"
    if not path.is_file():
        abort(404, description="no notes")
    resp = Response(path.read_text(encoding="utf-8"), mimetype="text/markdown")
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.put(f"/api/{SCOPE}/<sid>/notes")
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
