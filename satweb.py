#!/usr/bin/env python3
"""Website for the local network that shows the pictures made by satrx.py.

It only reads the recordings, so it can't disturb the receiver.
"""

import argparse
import dataclasses
import json
import logging
import re
import shutil
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlsplit

import ephem
from PIL import Image

import satrx

log = logging.getLogger("satweb")

FOLDER_NAME = re.compile(r"(\d{4}-\d\d-\d\d_\d{6})Z_(.+)")
SIZES = {"small": 640, "large": 1800, "full": None}     # width in pixels
PASSES_PER_PAGE = 24
PROCESSING_TIME = 45 * 60   # after this a recording counts as finished in any case (s)

# Which picture represents a pass: the first of these that exists.
BEST_BY_DAY = ("221_False_Color", "Natural_Color", "MCIR", "MSU-MR-2", "MSU-MR-1")
BEST_BY_NIGHT = ("MCIR", "Thermal_IR", "MSU-MR-5", "MSU-MR-6", "MSU-MR-4")

CHANNELS = {"1": "visible light", "2": "near infrared", "3": "shortwave infrared",
            "4": "mid infrared", "5": "thermal infrared", "6": "thermal infrared"}


@dataclass(frozen=True)
class Recording:
    folder: Path
    start: datetime
    satellite: str
    peak_snr: float
    max_elevation: float | None
    northbound: bool
    daylight: bool | None
    pictures: tuple     # file names

    @property
    def best(self):
        # Without orbit data the time of day is unknown; the infrared one always works.
        for wanted in BEST_BY_DAY if self.daylight else BEST_BY_NIGHT:
            matches = [p for p in self.pictures if wanted in p and "_projected" not in p]
            if matches:
                # The corrected version has the right proportions; prefer it without map lines.
                return min(matches, key=lambda p: ("_corrected" not in p, "_map" in p, p))
        return self.pictures[0]


# --- Reading the recordings -------------------------------------------------

def is_finished(folder):
    log_path = folder / "satdump.log"
    try:
        if time.time() - log_path.stat().st_mtime > PROCESSING_TIME:
            return True
        return "Goodbye" in log_path.read_text(errors="replace")[-500:]
    except FileNotFoundError:
        return False


def pass_details(cfg, tles, name, start):
    """Height, direction and daylight of the pass that was recorded at this time."""
    satellite = next((s for s in cfg.satellites if s.name.replace(" ", "-") == name), None)
    if satellite is None or satellite.norad not in tles:
        return None
    every_pass = dataclasses.replace(cfg, satellites=(satellite,), min_max_elevation=-90)
    passes = satrx.predict_passes(every_pass, tles, start, start + timedelta(minutes=2))
    if not passes:
        return None
    p = passes[0]
    body = ephem.readtle(*tles[satellite.norad])
    latitudes = []
    for when in (p.start, p.end):
        body.compute(when.astimezone(timezone.utc).replace(tzinfo=None))
        latitudes.append(float(body.sublat))
    return {"max_elevation": round(p.max_elevation), "daylight": p.daylight,
            "northbound": latitudes[1] > latitudes[0]}


class Library:
    def __init__(self, cfg):
        self.cfg = cfg
        self.orbit = satrx.OrbitData(cfg)
        self.known = {}

    def _read(self, folder):
        match = FOLDER_NAME.fullmatch(folder.name)
        if not match or not is_finished(folder):
            return None
        pictures = tuple(sorted(p.name for p in (folder / "MSU-MR").glob("*.png")))
        if not pictures:
            return None
        start = datetime.strptime(match[1], "%Y-%m-%d_%H%M%S").replace(tzinfo=timezone.utc)

        # Kept on disk, because today's orbit data is useless for old passes later on.
        details_path = folder / "web.json"
        try:
            details = json.loads(details_path.read_text())
        except (OSError, ValueError):
            details = pass_details(self.cfg, self.orbit.load(), match[2], start)
            if details:
                try:
                    details_path.write_text(json.dumps(details))
                except OSError as e:
                    log.warning("Cannot save %s: %s", details_path, e)
        details = details or {}
        return Recording(folder, start, match[2].replace("-M2-", "-M2 "),
                         satrx.read_log(folder / "satdump.log")[0],
                         details.get("max_elevation"), details.get("northbound", False),
                         details.get("daylight"), pictures)

    def recordings(self):
        """All recordings with pictures, newest first."""
        try:
            folders = sorted((f for f in self.cfg.output_dir.iterdir() if f.is_dir()),
                             reverse=True)
        except FileNotFoundError:
            return []
        known = {}
        for folder in folders:
            recording = self.known.get(folder.name) or self._read(folder)
            if recording:
                known[folder.name] = recording
        self.known = known
        return list(known.values())

    def get(self, name):
        return next((r for r in self.recordings() if r.folder.name == name), None)

    def next_passes(self):
        return satrx.upcoming(self.cfg, self.orbit.load(), datetime.now(timezone.utc), 24)


# --- Pictures ---------------------------------------------------------------

class PictureCache:
    """Smaller JPEG versions with north at the top, made when first asked for."""

    def __init__(self, directory):
        self.directory = directory
        self.lock = threading.Lock()    # one at a time, a Pi 3 has little memory

    def remove_deleted(self, output_dir):
        for folder in self.directory.glob("*"):
            if FOLDER_NAME.fullmatch(folder.name) and not (output_dir / folder.name).exists():
                shutil.rmtree(folder, ignore_errors=True)

    def get(self, recording, picture, size):
        path = self.directory / recording.folder.name / f"{picture}.{size}.jpg"
        with self.lock:
            if not path.exists():
                path.parent.mkdir(parents=True, exist_ok=True)
                temporary = path.with_suffix(".tmp")
                self._convert(recording, picture, SIZES[size], temporary)
                temporary.replace(path)
        return path

    @staticmethod
    def _convert(recording, picture, width, target):
        with Image.open(recording.folder / "MSU-MR" / picture) as image:
            if image.mode.startswith("I"):      # 16 bit
                image = image.convert("I").point(lambda v: v / 256).convert("L")
            if width and image.width > width:
                image = image.convert("RGBA" if "A" in image.mode else "RGB")
                image = image.resize((width, round(image.height * width / image.width)),
                                     Image.Resampling.LANCZOS, reducing_gap=2)
            if "A" in image.mode:
                image = image.convert("RGBA")
                black = Image.new("RGBA", image.size, "black")
                image = Image.alpha_composite(black, image)
            image = image.convert("RGB")
            # A satellite flying north scans south first. Projected maps are north-up already.
            if recording.northbound and "_projected" not in picture:
                image = image.transpose(Image.Transpose.ROTATE_180)
            image.save(target, "JPEG", quality=90 if width is None else 82)


# --- Pages ------------------------------------------------------------------

STYLE = """
:root { color-scheme: dark; --bg: #0d1012; --panel: #171c1f; --line: #2a3237;
        --text: #e8ecee; --dim: #9fabb2; --accent: #f2b655; }
* { box-sizing: border-box; }
body { margin: 0; background: var(--bg); color: var(--text);
       font: 16px/1.5 system-ui, sans-serif; }
main, header { max-width: 1200px; margin: 0 auto; padding: 0 16px; }
header { padding-top: 20px; padding-bottom: 16px; display: flex; flex-wrap: wrap;
         gap: 4px 24px; align-items: baseline; justify-content: space-between; }
h1 { font-size: 1.25rem; margin: 0; }
h2 { font-size: 1.1rem; margin: 40px 0 12px; }
a { color: inherit; }
a:focus-visible { outline: 2px solid var(--accent); outline-offset: 3px; }
h1 a { text-decoration: none; }
header p { margin: 0; color: var(--dim); }
header strong { color: var(--accent); font-weight: 600; }
figure { margin: 0; }
img { display: block; width: 100%; height: auto; background: #000; }
.latest img { max-height: 80vh; object-fit: contain; border-radius: 6px; }
figcaption { padding: 10px 0; display: flex; flex-wrap: wrap; gap: 2px 20px;
             justify-content: space-between; }
.dim { color: var(--dim); }
.grid { display: grid; gap: 16px; grid-template-columns: repeat(auto-fill, minmax(min(100%, 260px), 1fr)); }
.card { display: block; background: var(--panel); border: 1px solid var(--line);
        border-radius: 6px; overflow: hidden; text-decoration: none; }
.card:hover { border-color: var(--accent); }
.card img { aspect-ratio: 4 / 3; object-fit: cover; }
.card span { display: block; padding: 0 12px; overflow-wrap: anywhere; }
.card span:first-of-type { padding-top: 10px; }
.card span:last-of-type { padding-bottom: 10px; }
.table { overflow-x: auto; }
table { border-collapse: collapse; width: 100%; font-variant-numeric: tabular-nums; }
th, td { text-align: left; padding: 8px 16px 8px 0; border-bottom: 1px solid var(--line);
         white-space: nowrap; }
th { color: var(--dim); font-weight: 500; }
nav { margin: 24px 0 48px; display: flex; gap: 24px; }
@media (max-width: 480px) { table { font-size: .9rem; } th, td { padding-right: 8px; } }
"""


def day_name(when, now=None):
    when, today = when.astimezone().date(), (now or datetime.now()).astimezone().date()
    days = (when - today).days
    return {0: "Today", 1: "Tomorrow", -1: "Yesterday"}.get(days) or f"{when:%a} {when.day} {when:%b %Y}"


def picture_title(name):
    title = name.removesuffix(".png")
    channel = re.fullmatch(r"MSU-MR-(\d)", title)
    if channel:
        return f"Channel {channel[1]}, {CHANNELS.get(channel[1], 'unknown')}"
    title = title.removeprefix("msu_mr_").removeprefix("rgb_").removeprefix("msu_mr_")
    title = title.removeprefix("rgb_")
    notes = []
    for suffix, note in (("_projected", "projected"), ("_map", "map lines"),
                         ("_corrected", "corrected")):
        if title.endswith(suffix):
            title = title.removesuffix(suffix)
            notes.insert(0, note)
    title = title.replace("_", " ")
    return f"{title} ({', '.join(notes)})" if notes else title


def image_url(recording, picture, size):
    return f"/image/{size}/{quote(recording.folder.name)}/{quote(picture)}"


def pass_url(recording):
    return f"/pass/{quote(recording.folder.name)}"


def when_text(recording):
    return f"{day_name(recording.start)}, {recording.start.astimezone():%H:%M}"


def facts(recording):
    parts = [recording.satellite]
    if recording.max_elevation is not None:
        parts.append(f"{recording.max_elevation}° high")
    parts.append(f"signal {recording.peak_snr:.1f} dB")
    return ", ".join(parts)


def page(title, body, header="", refresh=False):
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
{'<meta http-equiv="refresh" content="300">' if refresh else ''}
<title>{escape(title)}</title>
<style>{STYLE}</style>
</head>
<body>
<header><h1><a href="/">Satelitenempfang</a></h1>{header}</header>
<main>{body}</main>
</body>
</html>"""


def next_pass_text(passes):
    if not passes:
        return "<p>No passes known for the next 24 hours</p>"
    p = passes[0]
    if p.start <= datetime.now(timezone.utc):
        return f"<p><strong>Recording {escape(p.satellite.name)}</strong> until {p.end.astimezone():%H:%M}</p>"
    return (f"<p>Next pass: <strong>{day_name(p.start)}, {p.start.astimezone():%H:%M}</strong>, "
            f"{escape(p.satellite.name)}</p>")


def index_page(recordings, passes, number):
    body = []
    if number == 1 and recordings:
        latest = recordings[0]
        body.append(f"""<figure class="latest"><a href="{pass_url(latest)}">
<img src="{image_url(latest, latest.best, 'large')}" alt="Newest picture, {escape(picture_title(latest.best))}"></a>
<figcaption><strong>{when_text(latest)}</strong>
<span class="dim">{escape(facts(latest))}</span></figcaption></figure>""")
    elif not recordings:
        body.append("<h2>No pictures yet</h2><p>The first one appears here a few minutes "
                    "after a successful pass.</p>")

    if number == 1 and passes:
        rows = "".join(
            f"<tr><td>{day_name(p.start)}</td><td>{p.start.astimezone():%H:%M}</td>"
            f"<td>{escape(p.satellite.name)}</td><td>{p.max_elevation:.0f}°</td>"
            f"<td>{'Day' if p.daylight else 'Night'}</td></tr>" for p in passes)
        body.append(f"""<h2>Next passes</h2><div class="table"><table>
<tr><th>Day</th><th>Time</th><th>Satellite</th><th>Height</th><th>Light</th></tr>{rows}</table></div>""")

    older = recordings[1:]
    shown = older[(number - 1) * PASSES_PER_PAGE:number * PASSES_PER_PAGE]
    if shown:
        cards = "".join(f"""<a class="card" href="{pass_url(r)}">
<img loading="lazy" src="{image_url(r, r.best, 'small')}" alt="">
<span>{when_text(r)}</span><span class="dim">{escape(facts(r))}</span></a>""" for r in shown)
        body.append(f'<h2>Earlier passes</h2><div class="grid">{cards}</div>')

    links = []
    if number > 1:
        links.append(f'<a href="/?page={number - 1}">Newer passes</a>')
    if len(older) > number * PASSES_PER_PAGE:
        links.append(f'<a href="/?page={number + 1}">Older passes</a>')
    body.append(f"<nav>{''.join(links)}</nav>")
    return page("Satelitenempfang", "".join(body), next_pass_text(passes), refresh=number == 1)


def pass_page(recording):
    best = recording.best
    others = [p for p in recording.pictures if p != best]
    cards = "".join(f"""<a class="card" href="{image_url(recording, p, 'full')}">
<img loading="lazy" src="{image_url(recording, p, 'small')}" alt="">
<span>{escape(picture_title(p))}</span></a>""" for p in others)
    body = f"""<figure class="latest"><a href="{image_url(recording, best, 'full')}">
<img src="{image_url(recording, best, 'large')}" alt="{escape(picture_title(best))}"></a>
<figcaption><strong>{escape(picture_title(best))}</strong>
<span class="dim">Click a picture for full size</span></figcaption></figure>
<h2>More pictures of this pass</h2><div class="grid">{cards}</div>
<nav><a href="/">Back to all passes</a></nav>"""
    title = when_text(recording)
    return page(title, body, f"<p>{title}, {escape(facts(recording))}</p>")


# --- Server -----------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    library = None
    cache = None
    timeout = 30
    server_version = "satweb"

    def do_GET(self):
        try:
            self.route()
        except (ConnectionError, TimeoutError):
            pass    # the browser went away
        except Exception:
            log.exception("Error for %s", self.path)
            self.send_page(500, page("Error", "<h2>Something went wrong</h2>"
                                     "<p>The service log has the details.</p>"))

    do_HEAD = do_GET

    def route(self):
        url = urlsplit(self.path)
        parts = [unquote(p) for p in url.path.split("/")[1:]]
        if parts == [""]:
            number = parse_qs(url.query).get("page", ["1"])[0]
            number = int(number) if re.fullmatch(r"[1-9]\d{0,5}", number) else 1
            return self.send_page(200, index_page(self.library.recordings(),
                                                  self.library.next_passes(), number))
        if len(parts) == 2 and parts[0] == "pass":
            recording = self.library.get(parts[1])
            if recording:
                return self.send_page(200, pass_page(recording))
        # Only names that were found on disk are accepted, so no path can lead elsewhere.
        if len(parts) == 4 and parts[0] == "image" and parts[1] in SIZES:
            recording = self.library.get(parts[2])
            if recording and parts[3] in recording.pictures:
                data = self.cache.get(recording, parts[3], parts[1]).read_bytes()
                return self.send(200, "image/jpeg", data, "private, max-age=86400")
        self.send_page(404, page("Not found", "<h2>Not found</h2><p>This pass or picture "
                                 "doesn't exist, or it was deleted.</p>"))

    def send_page(self, status, html):
        self.send(status, "text/html; charset=utf-8", html.encode(), "no-cache")

    def send(self, status, content_type, data, caching):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", caching)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def log_message(self, format, *args):
        log.debug(format, *args)


def make_server(cfg, cache_dir, address="", port=None):
    handler = type("SiteHandler", (Handler,), {"library": Library(cfg),
                                               "cache": PictureCache(cache_dir)})
    handler.cache.remove_deleted(cfg.output_dir)
    return ThreadingHTTPServer((address, cfg.web_port if port is None else port), handler)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("-c", "--config", type=Path,
                        default=Path(__file__).resolve().parent / "config.toml")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        cfg = satrx.load_config(args.config)
    except satrx.ConfigError as e:
        log.error("%s", e)
        return 2
    server = make_server(cfg, Path.home() / ".cache" / "satweb")
    log.info("Website is running on port %d", cfg.web_port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
