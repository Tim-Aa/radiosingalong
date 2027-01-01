# /// script
# requires-python = ">=3.11"
# dependencies = ["requests"]
# ///
"""Teletekst-style "now playing" page for NPO Radio 2, with lyrics.

Run:   uv run teletekst.py --port 8000
Open:  http://<this-machine-ip>:8000   (on the TV's browser, or cast/fullscreen it)

The script serves one HTML page (40x24 teletext grid) plus JSON endpoints:
  /api/now                         what is playing on NPO Radio 2 + lyrics
  /api/lyrics?artist=..&song=..    lyrics for any song (lookup mode)

Lyrics come from LRCLIB and are split into teletext "subpages". You flip through
them yourself: arrow keys, click/tap the left or right half of the screen, or the
coloured buttons on the bottom row.

Lookup mode: press S (or click the cyan ZOEKEN button), type artist and song, Enter.
The radio is then ignored until you press R / Esc / the RADIO 2 button. You can also open
http://<ip>:8000/?artiest=Queen&nummer=Bohemian+Rhapsody directly.
"""
import argparse
import json
import re
import textwrap
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

import requests

NPO_URL = "https://www.nporadio2.nl/api/miniplayer/info"
LRCLIB = "https://lrclib.net/api"
HEADERS = {"User-Agent": "teletekst-nowplaying/1.0 (personal use)"}
TZ = ZoneInfo("Europe/Amsterdam")  # "from"/"until" look like local time

WRAP = 38        # characters per lyric line (grid is 40 wide, 1 col margin)
PAGE_LINES = 12  # lyric lines per subpage
MAX_FIELD = 100  # max length of artist / song in a lookup


# --------------------------------------------------------------------------
# NPO Radio 2
# --------------------------------------------------------------------------
def fetch_tracks() -> list[dict]:
    r = requests.get(NPO_URL, params={"channel": "npo-radio-2"}, headers=HEADERS, timeout=15)
    r.raise_for_status()
    return r.json()["data"]["radioTrackPlays"]["data"]


def parse_ts(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%d %H:%M:%S").replace(tzinfo=TZ)
    except ValueError:
        return None


def pick_tracks(tracks: list[dict]) -> tuple[dict | None, dict | None]:
    """Return (current, next) based on the from/until timestamps."""
    now = datetime.now(TZ)
    current = next_ = None
    for t in tracks:
        start, end = parse_ts(t.get("from")), parse_ts(t.get("until"))
        if start and end and start <= now < end:
            current = t
        elif start and start > now and (next_ is None or start < parse_ts(next_["from"])):
            next_ = t
    if current is None and tracks:
        started = [t for t in tracks if (s := parse_ts(t.get("from"))) and s <= now]
        current = max(started, key=lambda t: parse_ts(t["from"]), default=tracks[0])
    return current, next_


_npo = {"at": 0.0, "tracks": []}
_npo_lock = threading.Lock()


def tracks_cached(max_age: float = 10.0) -> list[dict]:
    with _npo_lock:
        if time.time() - _npo["at"] > max_age:
            try:
                _npo["tracks"] = fetch_tracks()
            except Exception as e:  # keep serving the last good data
                print(f"NPO fetch failed: {e}")
            _npo["at"] = time.time()  # also on failure, so we don't hammer the API
        return _npo["tracks"]


# --------------------------------------------------------------------------
# Lyrics (LRCLIB)
# --------------------------------------------------------------------------
def clean_title(title: str) -> str:
    title = re.sub(r"\s*[\(\[](feat|ft|remaster|live|radio edit)[^\)\]]*[\)\]]", "", title, flags=re.I)
    return re.sub(r"[\(\)\[\]]", "", title).strip()


def lookup_lyrics(artist: str, title: str) -> dict | None:
    """Find lyrics on LRCLIB. Returns {text, instrumental, artist, song} (artist/song as
    LRCLIB knows them) or None. The artist is optional; the title is required."""
    artist, title = artist.strip(), title.strip()

    def result(data: dict) -> dict:
        return {
            "text": data.get("plainLyrics"),
            "instrumental": bool(data.get("instrumental")) and not data.get("plainLyrics"),
            "artist": data.get("artistName") or artist,
            "song": data.get("trackName") or title,
        }

    if artist:  # exact match first (needs an artist)
        for name in dict.fromkeys([title, clean_title(title)]):
            r = requests.get(f"{LRCLIB}/get", params={"artist_name": artist, "track_name": name},
                             headers=HEADERS, timeout=15)
            if r.status_code == 200:
                data = r.json()
                if data.get("plainLyrics") or data.get("instrumental"):
                    return result(data)

    params = {"track_name": clean_title(title) or title}
    if artist:
        params["artist_name"] = artist
    r = requests.get(f"{LRCLIB}/search", params=params, headers=HEADERS, timeout=15)
    if r.status_code == 200:
        for hit in r.json():
            if hit.get("plainLyrics"):
                return result(hit)
    return None


def paginate(text: str) -> list[list[str]]:
    """Wrap lyrics to the teletext width and split into subpages."""
    lines: list[str] = []
    prev_blank = False
    for raw in text.replace("\r", "").split("\n"):
        raw = raw.strip()
        if not raw:
            if lines and not prev_blank:
                lines.append("")
                prev_blank = True
            continue
        prev_blank = False
        lines.extend(textwrap.wrap(raw, WRAP) or [""])
    while lines and lines[-1] == "":
        lines.pop()
    pages = [lines[i:i + PAGE_LINES] for i in range(0, len(lines), PAGE_LINES)]
    for p in pages:
        while p and p[0] == "":
            p.pop(0)
    return [p for p in pages if p]


_lyrics: dict[str, dict] = {}
_lyrics_lock = threading.Lock()


def _load_lyrics(key: str, artist: str, song: str) -> None:
    try:
        res = lookup_lyrics(artist, song)
        if res is None:
            entry = {"status": "none", "pages": []}
        else:
            match = {"artist": res["artist"], "song": res["song"]}
            if res["instrumental"]:
                entry = {"status": "instrumental", "pages": [], "match": match}
            else:
                entry = {"status": "ok", "pages": paginate(res["text"]), "match": match}
    except requests.RequestException as e:
        print(f"Lyrics lookup failed: {e}")
        entry = {"status": "error", "pages": [], "at": time.time()}
    with _lyrics_lock:
        _lyrics[key] = entry


def lyrics_for(track: dict) -> dict:
    artist, song = track.get("artist", ""), track.get("song", "")
    key = track.get("id") or f"{artist.strip().lower()}|{song.strip().lower()}"
    with _lyrics_lock:
        entry = _lyrics.get(key)
        stale_error = entry and entry["status"] == "error" and time.time() - entry["at"] > 60
        if entry is None or stale_error:
            entry = _lyrics[key] = {"status": "loading", "pages": []}
            if len(_lyrics) > 300:  # lookups are free-form, so keep the cache bounded
                for old in list(_lyrics)[:100]:
                    _lyrics.pop(old, None)
            threading.Thread(target=_load_lyrics, args=(key, artist, song), daemon=True).start()
        return entry


def lyrics_payload(entry: dict) -> dict:
    return {"status": entry["status"], "pages": entry["pages"], "match": entry.get("match")}


# --------------------------------------------------------------------------
# State for the page
# --------------------------------------------------------------------------
def now_state() -> dict:
    tracks = tracks_cached()
    current, next_ = pick_tracks(tracks)
    if not current:
        return {"error": "Geen gegevens van NPO Radio 2"}

    start, end = parse_ts(current.get("from")), parse_ts(current.get("until"))
    now = datetime.now(TZ)
    duration = (end - start).total_seconds() if start and end else 0
    elapsed = (now - start).total_seconds() if start else 0

    return {
        "artist": current.get("artist", ""),
        "song": current.get("song", ""),
        "from": current.get("from", ""),
        "until": current.get("until", ""),
        "elapsed": max(0, elapsed),
        "duration": duration,
        "next": (
            {"artist": next_.get("artist", ""), "song": next_.get("song", ""), "from": next_.get("from", "")}
            if next_ else None
        ),
        "lyrics": lyrics_payload(lyrics_for(current)),
    }


# --------------------------------------------------------------------------
# Web page
# --------------------------------------------------------------------------
HTML = r"""<!doctype html>
<html lang="nl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Radio 2 Tekst</title>
<style>
  html, body { margin: 0; height: 100%; background: #000; overflow: hidden; }
  body.idle { cursor: none; }
  body { display: flex; align-items: center; justify-content: center; }
  /* If you install the free "Bedstead" or "Teletext50" font on the device, it is picked up automatically. */
  #screen {
    font-family: "Bedstead", "Teletext50", "Lucida Console", "DejaVu Sans Mono", "Menlo", "Courier New", monospace;
    font-weight: bold;
    line-height: 1.25;
    white-space: pre;
    color: #fff;
    background: #000;
  }
  /* real text input, invisible: gives us soft keyboards, paste and IME for free */
  #kb { position: fixed; left: 0; top: 0; width: 1px; height: 1px; opacity: 0; border: 0; padding: 0;
        font-size: 16px; pointer-events: none; }
  .row { height: 1.25em; width: 40ch; overflow: hidden; }
  .row.dh { height: 2.5em; }
  .row.dh > span { display: inline-block; transform: scaleY(2); transform-origin: 0 0; }
  .f-k { color: #000; } .f-r { color: #f00; } .f-g { color: #0f0; } .f-y { color: #ff0; }
  .f-b { color: #00f; } .f-m { color: #f0f; } .f-c { color: #0ff; } .f-w { color: #fff; }
  .b-k { background: #000; } .b-r { background: #f00; } .b-g { background: #0f0; } .b-y { background: #ff0; }
  .b-b { background: #00f; } .b-m { background: #f0f; } .b-c { background: #0ff; } .b-w { background: #fff; }
</style>
</head>
<body>
<div id="screen"></div>
<input id="kb" type="text" autocomplete="off" autocapitalize="off" autocorrect="off" spellcheck="false" aria-label="Invoer" tabindex="-1">
<script>
const COLS = 40, LYRIC_ROWS = 12, FIELD_MAX = 80;
const screenEl = document.getElementById('screen');
const kb = document.getElementById('kb');
const esc = s => String(s).replace(/[&<>]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;'}[c]));
const clip = (s, n) => { s = String(s); return s.length > n ? s.slice(0, n - 1) + '\u2026' : s; };
const span = (t, fg, bg) => `<span class="f-${fg} b-${bg || 'k'}">${esc(t)}</span>`;

// parts: [[text, fg, bg?], ...]; remainder of the 40 columns is filled with fillBg
function row(parts, fillBg = 'k') {
  let len = 0, html = '';
  for (const [t, fg, bg] of parts) { html += span(t, fg, bg || fillBg); len += t.length; }
  if (len < COLS) html += span(' '.repeat(COLS - len), 'w', fillBg);
  return html;
}
const line = (parts, fillBg) => `<div class="row">${row(parts, fillBg)}</div>`;
const dline = (parts) => `<div class="row dh"><span>${row(parts)}</span></div>`;
const blank = () => line([]);
const norm = s => String(s || '').trim().toLowerCase();

const nlDate = new Intl.DateTimeFormat('nl-NL', { timeZone: 'Europe/Amsterdam', weekday: 'short', day: 'numeric', month: 'short' });
const nlTime = new Intl.DateTimeFormat('nl-NL', { timeZone: 'Europe/Amsterdam', hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false });

// ---- state ----------------------------------------------------------------
let mode = 'radio';                 // 'radio' | 'lookup' | 'form'
let prevMode = 'radio';             // where Esc in the form goes back to
let data = { error: 'Laden...' }, tFetch = performance.now();   // what the radio says
let lookup = null;                  // { artist, song, lyrics } while in lookup mode
let lastQuery = { artist: '', song: '' };
let lyricPage = 0, songKey = null;  // lyrics subpage is chosen by the viewer, never automatically
const form = { artist: '', song: '', field: 0 };   // field 0 = artist, 1 = song

// ---- drawing --------------------------------------------------------------
function header(pageNo, title) {
  const d = new Date();
  const right = nlDate.format(d).replace(/\./g, '').toLowerCase() + ' ' + nlTime.format(d);
  const left = 'P' + pageNo + ' ' + title;
  return line([[left.slice(0, 4), 'w'], [left.slice(4), 'y'],
               [' '.repeat(Math.max(1, COLS - left.length - right.length)), 'w'], [right, 'c']]);
}

const cell = (t, fg, bg) => [t.padStart(Math.floor((10 + t.length) / 2)).padEnd(10), fg, bg];
function bottomButtons() {   // [label, fg, bg, action]
  if (mode === 'form') return [['ANNULEER', 'w', 'r', 'cancel'], ['', 'w', 'k', null], ['', 'w', 'k', null], ['ZOEKEN', 'k', 'c', 'submit']];
  return [['< VORIGE', 'w', 'r', 'prev'], ['VOLGENDE >', 'k', 'g', 'next'], ['EERSTE', 'k', 'y', 'first'],
          mode === 'lookup' ? ['RADIO 2', 'k', 'c', 'radio'] : ['ZOEKEN', 'k', 'c', 'search']];
}
const bottomRow = () => line(bottomButtons().map(([t, fg, bg]) => cell(t, fg, bg)));

function lyricRows(ly) {   // 'Songtekst' header + LYRIC_ROWS rows; picks the page the viewer chose
  let lines = [], indicator = '';
  if (ly && ly.status === 'ok' && ly.pages.length) {
    const n = ly.pages.length;
    lyricPage = Math.min(Math.max(lyricPage, 0), n - 1);
    lines = ly.pages[lyricPage];
    if (n > 1) indicator = (lyricPage > 0 ? '<' : ' ') + ' ' + (lyricPage + 1) + '/' + n + ' ' + (lyricPage < n - 1 ? '>' : ' ') + ' ';
  } else if (!ly || ly.status === 'loading') lines = ['Songtekst laden...'];
  else if (ly.status === 'instrumental') lines = ['(instrumentaal)'];
  else if (ly.status === 'error') lines = ['Songtekst tijdelijk niet beschikbaar.'];
  else lines = ['Geen songtekst gevonden.'];

  const lh = ' Songtekst';
  const out = [line([[lh, 'g'], [' '.repeat(Math.max(1, COLS - lh.length - indicator.length)), 'w'], [indicator, 'y']])];
  for (let i = 0; i < LYRIC_ROWS; i++) out.push(line([[lines[i] !== undefined ? ' ' + lines[i] : '', 'w']]));
  return out;
}

function radioRows(d, tFetch) {
  const out = [header('101', 'RADIO 2 TEKST')];
  if (d.error) {
    out.push(line([[' ' + d.error, 'r']]));
    while (out.length < 23) out.push(blank());
    out.push(bottomRow());
    return out;
  }
  const el = d.elapsed + (performance.now() - tFetch) / 1000;
  const prog = d.duration > 0 ? Math.min(1, Math.max(0, el / d.duration)) : 0;
  const t0 = (d.from || '').slice(11, 16), t1 = (d.until || '').slice(11, 16);

  const l = ' NU OP RADIO 2', r = t1 ? 'tot ' + t1 + ' ' : '';
  out.push(line([[l + ' '.repeat(Math.max(1, COLS - l.length - r.length)) + r, 'w']], 'b'));
  out.push(blank());
  out.push(dline([[' ' + clip(d.artist, COLS - 1), 'c']]));
  out.push(dline([[' ' + clip(d.song, COLS - 1), 'y']]));

  const barW = COLS - 14, filled = Math.round(prog * barW);
  out.push(line([[' ' + t0 + ' ', 'w'], ['\u2588'.repeat(filled), 'g'], ['\u2591'.repeat(barW - filled), 'w'], [' ' + t1, 'w']]));
  out.push(blank());
  out.push(...lyricRows(d.lyrics));

  if (d.next) out.push(line([[' Straks ', 'c'], [clip(d.next.artist + ' - ' + d.next.song, COLS - 8), 'w']]));
  else out.push(line([[' Straks: nog niet bekend', 'c']]));
  out.push(bottomRow());
  return out;
}

function lookupRows() {
  const L = lookup, ly = L.lyrics, m = ly && ly.match;
  const out = [header('102', 'ZOEK SONGTEKST')];
  out.push(line([[' SONGTEKST ZOEKEN', 'w']], 'b'));
  out.push(blank());
  out.push(dline([[' ' + clip((m ? m.artist : L.artist) || '-', COLS - 1), 'c']]));
  out.push(dline([[' ' + clip(m ? m.song : L.song, COLS - 1), 'y']]));
  const same = m && norm(m.artist) === norm(L.artist) && norm(m.song) === norm(L.song);
  out.push(m && !same
    ? line([[' Gezocht: ' + clip(L.artist ? L.artist + ' - ' + L.song : L.song, COLS - 10), 'w']])
    : blank());
  out.push(blank());
  out.push(...lyricRows(ly));
  out.push(line([[' S = nieuw zoeken   R = terug naar radio', 'c']]));
  out.push(bottomRow());
  return out;
}

function inputRow(f) {
  const active = form.field === f;
  const text = f ? form.song : form.artist;
  const shown = (text.length > 34 ? text.slice(-34) : text) + (active ? '\u2588' : '');
  return line([[' ', 'w'], [' ' + shown.padEnd(36), active ? 'y' : 'w', 'b']]);
}

function formRows() {
  const out = [header('103', 'ZOEKEN')];
  out.push(line([[' SONGTEKST ZOEKEN', 'w']], 'b'));
  out.push(blank());
  out.push(line([[' Artiest (mag leeg blijven)', 'c']]));
  out.push(inputRow(0));
  out.push(blank());
  out.push(line([[' Nummer', 'c']]));
  out.push(inputRow(1));
  out.push(blank());
  out.push(line([[' Tab of pijltjes: ander veld', 'g']]));
  out.push(line([[' Enter: volgende / zoeken', 'g']]));
  out.push(line([[' Esc: annuleren', 'g']]));
  out.push(blank());
  out.push(line([[' De radio wordt dan losgelaten.', 'w']]));
  while (out.length < 23) out.push(blank());
  out.push(bottomRow());
  return out;
}

let fitted = false;
function fit() {
  screenEl.style.fontSize = '100px';
  const r = screenEl.getBoundingClientRect();
  if (!r.width || !r.height) return;
  const k = Math.min(innerWidth / r.width, innerHeight / r.height) * 0.98;
  screenEl.style.fontSize = (100 * k) + 'px';
}
function paint(rows) {
  screenEl.innerHTML = rows.join('');
  if (!fitted) { fit(); fitted = true; }
}
function render() {
  if (mode === 'form') paint(formRows());
  else if (mode === 'lookup' && lookup) paint(lookupRows());
  else paint(radioRows(data, tFetch));
}

// ---- radio polling ----------------------------------------------------------
async function poll() {
  if (mode !== 'radio') return;            // radio is let go while looking something up
  try {
    const res = await fetch('/api/now', { cache: 'no-store' });
    data = await res.json();
    if (!data.error && mode === 'radio') {
      const key = data.artist + '|' + data.song;
      if (key !== songKey) { songKey = key; lyricPage = 0; }   // new song: back to page 1
    }
  } catch (e) {
    data = { error: 'Geen verbinding met de server' };
  }
  tFetch = performance.now();
  if (mode === 'radio') render();
}

// ---- lookup mode ------------------------------------------------------------
let lookupTimer = null;
async function pollLookup() {
  clearTimeout(lookupTimer);
  if (mode !== 'lookup' || !lookup) return;
  const mine = lookup;
  try {
    const res = await fetch('/api/lyrics?' + new URLSearchParams({ artist: mine.artist, song: mine.song }), { cache: 'no-store' });
    const j = await res.json();
    if (mine !== lookup) return;           // replaced by a newer search
    mine.lyrics = j.error ? { status: 'error', pages: [] } : j.lyrics;
  } catch (e) {
    if (mine !== lookup) return;
    mine.lyrics = { status: 'error', pages: [] };
  }
  if (mode === 'lookup') render();
  if (mode === 'lookup' && mine === lookup && mine.lyrics.status === 'loading') lookupTimer = setTimeout(pollLookup, 1500);
}

function startLookup(artist, song) {
  lastQuery = { artist, song };
  mode = 'lookup';
  lyricPage = 0;
  lookup = { artist, song, lyrics: { status: 'loading', pages: [] } };
  kb.blur();
  try { history.replaceState(null, '', '?' + new URLSearchParams({ artiest: artist, nummer: song })); } catch (e) {}
  render();
  pollLookup();
}

function backToRadio() {
  clearTimeout(lookupTimer);
  mode = 'radio';
  lookup = null;
  lyricPage = 0;
  try { history.replaceState(null, '', location.pathname); } catch (e) {}
  render();
  poll();
}

// ---- search form ------------------------------------------------------------
function syncKb() { kb.value = form.field ? form.song : form.artist; kb.focus(); kb.select(); }
function openForm() {
  if (mode !== 'form') prevMode = mode;
  mode = 'form';
  form.artist = lastQuery.artist; form.song = lastQuery.song;
  form.field = lastQuery.song ? 1 : 0;   // first time: start at the artist; afterwards at the song you probably retype
  syncKb();
  render();
}
function cancelForm() { kb.blur(); mode = prevMode; render(); }
function switchField(i) { form.field = ((i % 2) + 2) % 2; syncKb(); render(); }
function submitForm() {
  const artist = form.artist.trim(), song = form.song.trim();
  if (!song) { switchField(1); return; }   // a song title is required
  startLookup(artist, song);
}
kb.addEventListener('input', () => {
  form[form.field ? 'song' : 'artist'] = kb.value.slice(0, FIELD_MAX);
  if (mode === 'form') render();
});
function formKey(e) {
  if (e.key === 'Escape') cancelForm();
  else if (e.key === 'Enter') { form.field === 0 ? switchField(1) : submitForm(); }
  else if (e.key === 'Tab') switchField(form.field + (e.shiftKey ? -1 : 1));
  else if (e.key === 'ArrowDown') switchField(form.field + 1);
  else if (e.key === 'ArrowUp') switchField(form.field - 1);
  else return;                              // letters, Backspace, paste: the input handles them
  e.preventDefault();
}

// ---- navigation: keys, click/tap, coloured buttons ---------------------------
const currentLyrics = () => mode === 'lookup' ? (lookup && lookup.lyrics) : (data && data.lyrics);
const pageCount = () => { const ly = currentLyrics(); return ly && ly.status === 'ok' ? ly.pages.length : 0; };
function go(target) {
  const n = pageCount();
  if (!n) return;
  lyricPage = Math.min(n - 1, Math.max(0, target));
  render();
}
const actions = {
  prev: () => go(lyricPage - 1), next: () => go(lyricPage + 1),
  first: () => go(0), last: () => go(pageCount() - 1),
  search: openForm, radio: backToRadio, cancel: cancelForm, submit: submitForm,
};
const KEYS = { ArrowRight: 'next', ArrowDown: 'next', PageDown: 'next', ' ': 'next', Enter: 'next',
               ArrowLeft: 'prev', ArrowUp: 'prev', PageUp: 'prev', Backspace: 'prev',
               Home: 'first', End: 'last' };
addEventListener('keydown', e => {
  if (e.ctrlKey || e.metaKey || e.altKey) return;
  if (mode === 'form') { formKey(e); return; }
  const k = e.key.length === 1 ? e.key.toLowerCase() : e.key;
  if (k === 's' || k === 'z' || k === '/') { e.preventDefault(); openForm(); return; }
  if (mode === 'lookup' && (k === 'r' || k === 'Escape')) { e.preventDefault(); backToRadio(); return; }
  const a = KEYS[e.key];
  if (!a) return;
  e.preventDefault();
  actions[a]();
});
addEventListener('click', e => {
  const r = screenEl.getBoundingClientRect();
  const w = r.width || innerWidth, h = r.height || innerHeight;
  const col = Math.floor((e.clientX - r.left) / w * COLS);
  const rw = Math.floor((e.clientY - r.top) / h * 24);
  if (rw === 23 && col >= 0 && col < COLS) {               // bottom row: the four coloured buttons
    const act = bottomButtons()[Math.min(3, Math.floor(col / 10))][3];
    if (act) actions[act]();
    return;
  }
  if (mode === 'form') {                                   // click a field to type in it
    if (rw >= 3 && rw <= 4) switchField(0); else if (rw >= 6 && rw <= 7) switchField(1); else kb.focus();
    return;
  }
  (e.clientX < innerWidth / 2 ? actions.prev : actions.next)();   // left half = back, right half = forward
});

// hide the mouse pointer after 3 s without movement
let idleTimer;
function wake() {
  document.body.classList.remove('idle');
  clearTimeout(idleTimer);
  idleTimer = setTimeout(() => document.body.classList.add('idle'), 3000);
}
addEventListener('mousemove', wake);
addEventListener('resize', fit);
wake();

// ---- go ---------------------------------------------------------------------
setInterval(poll, 3000);
setInterval(render, 1000);   // clock + progress bar + cursor
render();
const qp = new URLSearchParams(location.search);
const qSong = (qp.get('nummer') || qp.get('song') || '').trim();
if (qSong) startLookup((qp.get('artiest') || qp.get('artist') || '').trim(), qSong);   // ?artiest=..&nummer=..
else poll();
</script>
</body>
</html>
"""


class Handler(BaseHTTPRequestHandler):
    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj: dict, code: int = 200) -> None:
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def do_GET(self) -> None:
        url = urlparse(self.path)
        if url.path in ("/", "/index.html"):
            self._send(200, HTML.encode("utf-8"), "text/html; charset=utf-8")
        elif url.path == "/api/now":
            try:
                self._json(now_state())
            except Exception as e:
                self._json({"error": f"Fout: {e}"})
        elif url.path == "/api/lyrics":
            q = parse_qs(url.query)
            artist = q.get("artist", [""])[0].strip()[:MAX_FIELD]
            song = q.get("song", [""])[0].strip()[:MAX_FIELD]
            if not song:
                self._json({"error": "Geen nummer opgegeven"}, 400)
                return
            self._json({"artist": artist, "song": song,
                        "lyrics": lyrics_payload(lyrics_for({"artist": artist, "song": song}))})
        else:
            self._send(404, b"Not found", "text/plain")

    def log_message(self, *args) -> None:  # keep the console quiet
        pass


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="0.0.0.0", help="use 127.0.0.1 to keep it local-only")
    ap.add_argument("--port", type=int, default=8000)
    a = ap.parse_args()
    server = ThreadingHTTPServer((a.host, a.port), Handler)
    print(f"Teletekst running on http://{a.host}:{a.port}  (Ctrl+C to stop)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
