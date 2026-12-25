# /// script
# requires-python = ">=3.11"
# dependencies = ["requests"]
# ///
"""Teletekst-style "now playing" page for NPO Radio 2, with lyrics.

Run:   uv run teletekst.py --port 8000
Open:  http://<this-machine-ip>:8000   (on the TV's browser, or cast/fullscreen it)

The script serves one HTML page (40x24 teletext grid) plus a JSON endpoint
(/api/now). Lyrics come from LRCLIB and are split into teletext "subpages".
You flip through the subpages yourself: arrow keys, or click/tap the left or right
half of the screen, or the coloured buttons on the bottom row.
"""
import argparse
import json
import re
import textwrap
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from zoneinfo import ZoneInfo

import requests

NPO_URL = "https://www.nporadio2.nl/api/miniplayer/info"
LRCLIB = "https://lrclib.net/api"
HEADERS = {"User-Agent": "teletekst-nowplaying/1.0 (personal use)"}
TZ = ZoneInfo("Europe/Amsterdam")  # "from"/"until" look like local time

WRAP = 38        # characters per lyric line (grid is 40 wide, 1 col margin)
PAGE_LINES = 12  # lyric lines per subpage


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


def get_lyrics(artist: str, title: str) -> str | None:
    for name in dict.fromkeys([title, clean_title(title)]):
        r = requests.get(
            f"{LRCLIB}/get",
            params={"artist_name": artist, "track_name": name},
            headers=HEADERS,
            timeout=15,
        )
        if r.status_code == 200:
            data = r.json()
            if data.get("plainLyrics"):
                return data["plainLyrics"]
            if data.get("instrumental"):
                return "(instrumental)"
    r = requests.get(
        f"{LRCLIB}/search",
        params={"artist_name": artist, "track_name": clean_title(title)},
        headers=HEADERS,
        timeout=15,
    )
    if r.status_code == 200:
        for hit in r.json():
            if hit.get("plainLyrics"):
                return hit["plainLyrics"]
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
        text = get_lyrics(artist, song)
        if text is None:
            entry = {"status": "none", "pages": []}
        elif text.strip() == "(instrumental)":
            entry = {"status": "instrumental", "pages": []}
        else:
            entry = {"status": "ok", "pages": paginate(text)}
    except requests.RequestException as e:
        print(f"Lyrics lookup failed: {e}")
        entry = {"status": "error", "pages": [], "at": time.time()}
    with _lyrics_lock:
        _lyrics[key] = entry


def lyrics_for(track: dict) -> dict:
    key = track.get("id") or f"{track.get('artist')}|{track.get('song')}"
    with _lyrics_lock:
        entry = _lyrics.get(key)
        stale_error = entry and entry["status"] == "error" and time.time() - entry["at"] > 60
        if entry is None or stale_error:
            entry = _lyrics[key] = {"status": "loading", "pages": []}
            threading.Thread(
                target=_load_lyrics,
                args=(key, track.get("artist", ""), track.get("song", "")),
                daemon=True,
            ).start()
        return entry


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
    ly = lyrics_for(current)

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
        "lyrics": {"status": ly["status"], "pages": ly["pages"]},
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
<script>
const COLS = 40, LYRIC_ROWS = 12;
const screenEl = document.getElementById('screen');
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

const nlDate = new Intl.DateTimeFormat('nl-NL', { timeZone: 'Europe/Amsterdam', weekday: 'short', day: 'numeric', month: 'short' });
const nlTime = new Intl.DateTimeFormat('nl-NL', { timeZone: 'Europe/Amsterdam', hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false });

function header() {
  const d = new Date();
  const right = nlDate.format(d).replace(/\./g, '').toLowerCase() + ' ' + nlTime.format(d);
  const left = 'P101 RADIO 2 TEKST';
  return line([[left.slice(0, 5), 'w'], [left.slice(5), 'y'],
               [' '.repeat(Math.max(1, COLS - left.length - right.length)), 'w'], [right, 'c']]);
}

function render(d, tFetch) {
  const out = [header()];

  if (d.error) {
    out.push(line([[' ' + d.error, 'r']]));
    while (out.length < 24) out.push(blank());
    paint(out); return;
  }

  const el = d.elapsed + (performance.now() - tFetch) / 1000;
  const prog = d.duration > 0 ? Math.min(1, Math.max(0, el / d.duration)) : 0;
  const t0 = (d.from || '').slice(11, 16), t1 = (d.until || '').slice(11, 16);

  // blue title bar
  const l = ' NU OP RADIO 2', r = t1 ? 'tot ' + t1 + ' ' : '';
  out.push(line([[l + ' '.repeat(Math.max(1, COLS - l.length - r.length)) + r, 'w']], 'b'));
  out.push(blank());

  // artist + title, double height
  out.push(dline([[' ' + clip(d.artist, COLS - 1), 'c']]));
  out.push(dline([[' ' + clip(d.song, COLS - 1), 'y']]));

  // progress bar
  const barW = COLS - 14, filled = Math.round(prog * barW);
  out.push(line([[' ' + t0 + ' ', 'w'], ['\u2588'.repeat(filled), 'g'], ['\u2591'.repeat(barW - filled), 'w'], [' ' + t1, 'w']]));
  out.push(blank());

  // lyrics
  const ly = d.lyrics || { status: 'none', pages: [] };
  let lines = [], indicator = '';
  if (ly.status === 'ok' && ly.pages.length) {
    const n = ly.pages.length;
    lyricPage = Math.min(Math.max(lyricPage, 0), n - 1);
    lines = ly.pages[lyricPage];
    if (n > 1) indicator = (lyricPage > 0 ? '<' : ' ') + ' ' + (lyricPage + 1) + '/' + n + ' ' + (lyricPage < n - 1 ? '>' : ' ') + ' ';
  } else if (ly.status === 'loading') lines = ['Songtekst laden...'];
  else if (ly.status === 'instrumental') lines = ['(instrumentaal)'];
  else if (ly.status === 'error') lines = ['Songtekst tijdelijk niet beschikbaar.'];
  else lines = ['Geen songtekst gevonden.'];

  const lh = ' Songtekst';
  out.push(line([[lh, 'g'], [' '.repeat(Math.max(1, COLS - lh.length - indicator.length)), 'w'], [indicator, 'y']]));
  for (let i = 0; i < LYRIC_ROWS; i++) out.push(line([[lines[i] !== undefined ? ' ' + lines[i] : '', 'w']]));

  // next song
  if (d.next) out.push(line([[' Straks ', 'c'], [clip(d.next.artist + ' - ' + d.next.song, COLS - 8), 'w']]));
  else out.push(line([[' Straks: nog niet bekend', 'c']]));

  // decorative fastext bar
  const cell = (t, fg, bg) => [t.padStart(Math.floor((10 + t.length) / 2)).padEnd(10), fg, bg];
  out.push(line([cell('< VORIGE', 'w', 'r'), cell('VOLGENDE >', 'k', 'g'), cell('EERSTE', 'k', 'y'), cell('LAATSTE', 'k', 'c')]));

  paint(out);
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

let data = { error: 'Laden...' }, tFetch = performance.now();
let lyricPage = 0, songKey = null;   // lyrics subpage is chosen by the viewer, never automatically
async function poll() {
  try {
    const res = await fetch('/api/now', { cache: 'no-store' });
    data = await res.json();
    if (!data.error) {
      const key = data.artist + '|' + data.song;
      if (key !== songKey) { songKey = key; lyricPage = 0; }   // new song: back to page 1
    }
  } catch (e) {
    data = { error: 'Geen verbinding met de server' };
  }
  tFetch = performance.now();
  render(data, tFetch);   // show new data straight away, not only on the next clock tick
}
poll();
setInterval(poll, 3000);
setInterval(() => render(data, tFetch), 1000);  // clock + progress bar
render(data, tFetch);
addEventListener('resize', fit);

// ---- navigation: arrow keys, click/tap, coloured buttons on the bottom row ----
const pageCount = () => (data && data.lyrics && data.lyrics.status === 'ok') ? data.lyrics.pages.length : 0;
function go(target) {
  const n = pageCount();
  if (!n) return;
  lyricPage = Math.min(n - 1, Math.max(0, target));
  render(data, tFetch);
}
const actions = {
  prev: () => go(lyricPage - 1),
  next: () => go(lyricPage + 1),
  first: () => go(0),
  last: () => go(pageCount() - 1),
};
const KEYS = { ArrowRight: 'next', ArrowDown: 'next', PageDown: 'next', ' ': 'next', Enter: 'next',
               ArrowLeft: 'prev', ArrowUp: 'prev', PageUp: 'prev', Backspace: 'prev',
               Home: 'first', End: 'last' };
addEventListener('keydown', e => {
  if (e.ctrlKey || e.metaKey || e.altKey) return;
  const a = KEYS[e.key];
  if (!a) return;
  e.preventDefault();
  actions[a]();
});
addEventListener('click', e => {
  const r = screenEl.getBoundingClientRect();
  const w = r.width || innerWidth, h = r.height || innerHeight;
  const col = Math.floor((e.clientX - r.left) / w * COLS);
  const row = Math.floor((e.clientY - r.top) / h * 24);
  if (row === 23 && col >= 0 && col < COLS) {            // bottom row: the four coloured buttons
    actions[['prev', 'next', 'first', 'last'][Math.min(3, Math.floor(col / 10))]]();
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
wake();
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

    def do_GET(self) -> None:
        path = self.path.split("?")[0]
        if path in ("/", "/index.html"):
            self._send(200, HTML.encode("utf-8"), "text/html; charset=utf-8")
        elif path == "/api/now":
            try:
                body = json.dumps(now_state(), ensure_ascii=False).encode("utf-8")
            except Exception as e:
                body = json.dumps({"error": f"Fout: {e}"}).encode("utf-8")
            self._send(200, body, "application/json; charset=utf-8")
        else:
            self._send(404, b"Not found", "text/plain")

    def log_message(self, *args) -> None:  # keep the console quiet
        pass


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1", help="use 127.0.0.1 to keep it local-only")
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
