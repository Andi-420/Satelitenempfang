#!/usr/bin/env python3
"""Automatic Meteor-M receiver: predicts passes and records them with SatDump.

  satrx.py passes   list the coming passes
  satrx.py test     60 second recording right now, to check the hardware
  satrx.py run      wait for passes and record them, forever
"""

import argparse
import json
import logging
import math
import re
import shutil
import signal
import subprocess
import sys
import time
import tomllib
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

import ephem

log = logging.getLogger("satrx")

CELESTRAK_URL = "https://celestrak.org/NORAD/elements/gp.php?GROUP=weather&FORMAT=tle"
SATNOGS_URL = "https://db.satnogs.org/api/tle/?format=json&norad_cat_id={norad}"

TLE_MAX_AGE = 24 * 3600         # refresh orbit data once a day
TLE_RETRY_INTERVAL = 6 * 3600   # CelesTrak blocks clients that keep retrying
TLE_WARN_AGE = 14 * 24 * 3600
START_EARLY = 5                 # seconds SatDump needs to start up
START_TIMEOUT = 20              # SatDump counts as hung if not recording by then (s)
MIN_REMAINING = 180             # don't start on a pass with less than this left (s)
PROCESSING_TIME = 20 * 60       # time allowed for making the pictures (s)


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class Satellite:
    name: str
    norad: int
    frequency: int
    pipeline: str


@dataclass(frozen=True)
class Config:
    latitude: float
    longitude: float
    altitude: float
    output_dir: Path
    min_max_elevation: float
    start_elevation: float
    gain: float
    samplerate: int
    bias: bool
    min_free_mb: int
    satellites: tuple
    web_port: int


@dataclass(frozen=True)
class Pass:
    satellite: Satellite
    start: datetime
    end: datetime
    max_elevation: float
    daylight: bool


def load_config(path):
    try:
        with open(path, "rb") as f:
            raw = tomllib.load(f)
    except FileNotFoundError:
        raise ConfigError(f"{path} not found. Copy config.example.toml to config.toml "
                          "and enter your location.")
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{path}: {e}")

    rec = raw.get("recording", {})
    try:
        station = raw["station"]
        cfg = Config(
            latitude=float(station["latitude"]),
            longitude=float(station["longitude"]),
            altitude=float(station.get("altitude", 0)),
            output_dir=Path(rec.get("output_dir", "~/meteor")).expanduser(),
            min_max_elevation=float(rec.get("min_max_elevation", 20)),
            start_elevation=float(rec.get("start_elevation", 5)),
            gain=float(rec.get("gain", 20)),
            samplerate=int(rec.get("samplerate", 1_024_000)),
            bias=bool(rec.get("bias", False)),
            min_free_mb=int(rec.get("min_free_mb", 1000)),
            satellites=tuple(
                Satellite(s["name"], int(s["norad"]), round(float(s["frequency_mhz"]) * 1e6),
                          s.get("pipeline", "meteor_m2-x_lrpt"))
                for s in raw["satellites"]),
            web_port=int(raw.get("web", {}).get("port", 8080)),
        )
    except KeyError as e:
        raise ConfigError(f"{path}: {e} is missing")
    except (TypeError, ValueError) as e:
        raise ConfigError(f"{path}: {e}")
    if cfg.latitude == 0 and cfg.longitude == 0:
        raise ConfigError(f"{path}: enter the latitude and longitude of your antenna")
    if not (-90 <= cfg.latitude <= 90 and -180 <= cfg.longitude <= 180):
        raise ConfigError(f"{path}: latitude or longitude is out of range")
    if not cfg.satellites:
        raise ConfigError(f"{path}: no satellites are configured")
    return cfg


# --- Orbit data -------------------------------------------------------------

def parse_tles(text):
    """Return {norad: (name, line1, line2)} from three-line element text."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    tles = {}
    for name, line1, line2 in zip(lines, lines[1:], lines[2:]):
        if line1.startswith("1 ") and line2.startswith("2 "):
            try:
                tles[int(line2.split()[1])] = (name.removeprefix("0 "), line1, line2)
            except ValueError:
                pass    # not a satellite we could use anyway
    return tles


def http_get(url):
    request = urllib.request.Request(url, headers={"User-Agent": "satrx/1.0"})
    with urllib.request.urlopen(request, timeout=20) as response:
        return response.read().decode()


def fetch_celestrak(norads):
    return parse_tles(http_get(CELESTRAK_URL))


def fetch_satnogs(norads):
    tles = {}
    for norad in norads:
        for entry in json.loads(http_get(SATNOGS_URL.format(norad=norad))):
            tles.update(parse_tles(f"{entry['tle0']}\n{entry['tle1']}\n{entry['tle2']}"))
    return tles


class OrbitData:
    """Orbit data cached on disk, so a restart or an outage doesn't cause a download."""

    def __init__(self, cfg):
        self.path = cfg.output_dir / "satellites.tle"
        self.attempt_path = cfg.output_dir / ".tle_attempt"
        self.norads = [s.norad for s in cfg.satellites]

    @staticmethod
    def _age(path):
        try:
            return abs(time.time() - path.stat().st_mtime)
        except FileNotFoundError:
            return math.inf

    def load(self):
        try:
            return parse_tles(self.path.read_text())
        except FileNotFoundError:
            return {}

    def get(self):
        cached = self.load()
        complete = all(n in cached for n in self.norads)
        if (complete and self._age(self.path) < TLE_MAX_AGE) \
                or self._age(self.attempt_path) < TLE_RETRY_INTERVAL:
            return cached

        self.attempt_path.touch()
        for source, fetch in (("CelesTrak", fetch_celestrak), ("SatNOGS", fetch_satnogs)):
            try:
                new = fetch(self.norads)
            except Exception as e:      # any failure: try the next source
                log.warning("No orbit data from %s: %s", source, e)
                continue
            missing = [n for n in self.norads if n not in new]
            if missing:
                log.warning("%s has no orbit data for %s", source, missing)
                continue
            text = "".join("\n".join(new[n]) + "\n" for n in self.norads)
            temporary = self.path.with_suffix(".tmp")
            temporary.write_text(text)
            temporary.replace(self.path)
            log.info("Orbit data updated from %s", source)
            return self.load()

        if cached and self._age(self.path) > TLE_WARN_AGE:
            log.warning("Orbit data is %d days old, pass times are getting inaccurate",
                        self._age(self.path) / 86400)
        return cached


# --- Pass prediction --------------------------------------------------------

def predict_passes(cfg, tles, start, end):
    """All passes that overlap start..end and climb to min_max_elevation."""
    passes = []
    for satellite in cfg.satellites:
        if satellite.norad in tles:
            passes += _satellite_passes(cfg, satellite, tles[satellite.norad], start, end)
    return sorted(passes, key=lambda p: p.start)


def _satellite_passes(cfg, satellite, tle, start, end):
    observer = ephem.Observer()
    observer.lat = str(cfg.latitude)
    observer.lon = str(cfg.longitude)
    observer.elevation = cfg.altitude
    observer.pressure = 0       # no refraction
    body = ephem.readtle(*tle)

    def elevation(when, what=body):
        observer.date = when.astimezone(timezone.utc).replace(tzinfo=None)
        what.compute(observer)
        return math.degrees(what.alt)

    def crossing(low, high):
        """The moment between low and high when start_elevation is crossed."""
        rising = elevation(high) > cfg.start_elevation
        while high - low > timedelta(seconds=0.5):
            middle = low + (high - low) / 2
            if (elevation(middle) > cfg.start_elevation) == rising:
                high = middle
            else:
                low = middle
        return high

    step = timedelta(seconds=30)
    # Begin early enough to catch the rise of a pass that is already under way.
    now = start - timedelta(minutes=25)
    was_up = elevation(now) > cfg.start_elevation
    rise = now if was_up else None
    passes = []
    while now < end or rise:
        now += step
        is_up = elevation(now) > cfg.start_elevation
        if is_up and not was_up:
            rise = crossing(now - step, now)
        elif was_up and not is_up:
            fall = crossing(now - step, now)
            seconds = int((fall - rise).total_seconds())
            top, when = max((elevation(rise + timedelta(seconds=s)), s)
                            for s in range(0, seconds + 1, 2))
            if fall > start and top >= cfg.min_max_elevation:
                sun = elevation(rise + timedelta(seconds=when), ephem.Sun())
                passes.append(Pass(satellite, rise, fall, top, sun > 0))
            rise = None
        was_up = is_up
        if rise and now - rise > timedelta(hours=1):
            log.error("%s never sets, is this the right satellite?", satellite.name)
            break
    return passes


def without_overlaps(passes):
    """There is only one dongle: when passes overlap, keep the higher one."""
    chosen = []
    for p in sorted(passes, key=lambda p: p.max_elevation, reverse=True):
        if all(p.end <= other.start or p.start >= other.end for other in chosen):
            chosen.append(p)
    return sorted(chosen, key=lambda p: p.start)


# --- Recording --------------------------------------------------------------

def satdump_command(cfg, satellite, output, seconds, tle_path):
    command = ["satdump", "live", satellite.pipeline, str(output),
               "--source", "rtlsdr",
               "--samplerate", str(cfg.samplerate),
               "--frequency", str(satellite.frequency),
               "--gain", f"{cfg.gain:g}",
               "--timeout", str(round(seconds)),
               # Also stops SatDump from downloading orbit data, which can hang.
               "--tle_override", str(tle_path)]
    if cfg.bias:
        command.append("--bias")
    return command + ["--finish_processing"]


@dataclass
class Result:
    exit_code: int
    pictures: int
    peak_snr: float
    synced: bool


def read_log(path):
    text = path.read_text(errors="replace")
    snrs = [float(x) for x in re.findall(r"Peak SNR: *(-?[\d.]+)", text)]
    synced = re.search(r"Deframer : SYNCED", text) is not None
    errors = re.findall(r"\(E\) (.*)", re.sub(r"\x1b\[[\d;]*m", "", text))
    return max(snrs, default=0.0), synced, errors[-1] if errors else ""


def wait_until_recording(process, output):
    """False if SatDump hangs during startup.

    SatDump 1.2.2 looks for SDR servers on the network when it starts, and that
    search sometimes never returns. It creates the .cadu file once it is recording.
    """
    deadline = time.monotonic() + START_TIMEOUT
    while time.monotonic() < deadline:
        if process.poll() is not None or any(output.glob("*.cadu")):
            return True
        time.sleep(0.5)
    return False


def stop(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=60)    # it still makes pictures from what it has
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def record(cfg, satellite, seconds, tle_path):
    """Run SatDump for the given time, let it make the pictures, return a Result."""
    now = datetime.now(timezone.utc)
    output = cfg.output_dir / f"{now:%Y-%m-%d_%H%M%S}Z_{satellite.name.replace(' ', '-')}"
    output.mkdir(parents=True)
    log_path = output / "satdump.log"
    deadline = time.monotonic() + seconds

    while True:
        remaining = max(1, deadline - time.monotonic())
        command = satdump_command(cfg, satellite, output, remaining, tle_path)
        log.debug("%s", " ".join(command))
        with open(log_path, "wb") as log_file:
            process = subprocess.Popen(command, stdout=log_file, stderr=subprocess.STDOUT)
            try:
                started = wait_until_recording(process, output)
                if started:
                    process.wait(timeout=remaining + PROCESSING_TIME)
            except subprocess.TimeoutExpired:
                log.error("SatDump did not finish, stopping it")
            finally:
                stop(process)
        if started or time.monotonic() >= deadline:
            break
        log.warning("SatDump hung while starting, restarting it")

    peak_snr, synced, error = read_log(log_path)
    pictures = sum(1 for _ in output.rglob("*.png"))
    result = Result(process.returncode, pictures, peak_snr, synced)
    if pictures:
        log.info("%d pictures in %s (peak SNR %.1f dB)", pictures, output, peak_snr)
    else:
        if not started:
            log.error("SatDump never started recording")
        elif process.returncode:
            log.error("SatDump: %s", error or "failed without an error message")
        log.warning("No pictures (peak SNR %.1f dB, %s, SatDump exit code %d), see %s",
                    peak_snr, "had sync" if synced else "never synced",
                    result.exit_code, log_path)
    return result


# --- Commands ---------------------------------------------------------------

def local(when):
    return when.astimezone().strftime("%a %d %b %H:%M:%S")


def describe(p):
    return (f"{local(p.start)} - {p.end.astimezone():%H:%M:%S}  {p.satellite.name:<14} "
            f"max {p.max_elevation:3.0f}°  {'day' if p.daylight else 'night'}")


def upcoming(cfg, tles, after, hours):
    passes = predict_passes(cfg, tles, after, after + timedelta(hours=hours))
    usable = [p for p in passes if (p.end - after).total_seconds() > MIN_REMAINING]
    return without_overlaps(usable)


def command_passes(cfg, args):
    tles = OrbitData(cfg).get()
    if not tles:
        raise ConfigError("no orbit data. To protect the servers, a failed download is only "
                          f"repeated after {TLE_RETRY_INTERVAL // 3600} hours. You can also save "
                          f"the TLEs yourself as {cfg.output_dir / 'satellites.tle'}")
    passes = upcoming(cfg, tles, datetime.now(timezone.utc), args.hours)
    print(f"Passes in the next {args.hours} hours, times in {datetime.now().astimezone():%Z}:")
    for p in passes:
        print(" ", describe(p))
    if not passes:
        print("  none")


def command_test(cfg, args):
    orbit = OrbitData(cfg)
    orbit.get()
    log.info("Recording for %d seconds. Without a satellite overhead, no pictures are normal.",
             args.seconds)
    result = record(cfg, cfg.satellites[0], args.seconds, orbit.path)
    if result.exit_code:
        return 1
    log.info("The dongle and SatDump work")


def wait_for_clock():
    """The Pi has no battery clock: after a power cut the time is wrong until NTP sync."""
    if not shutil.which("timedatectl"):
        return
    warned = False
    while True:
        state = subprocess.run(["timedatectl", "show", "-p", "NTPSynchronized", "--value"],
                               capture_output=True, text=True)
        if state.returncode or state.stdout.strip() != "no":
            return
        if not warned:
            log.warning("Waiting for the clock to synchronise over the network")
            warned = True
        time.sleep(10)


def command_run(cfg, args):
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    wait_for_clock()
    orbit = OrbitData(cfg)
    recorded_until = datetime.min.replace(tzinfo=timezone.utc)
    announced = None
    while True:
        tles = orbit.get()
        now = datetime.now(timezone.utc)
        passes = upcoming(cfg, tles, max(now, recorded_until), 24)
        if not passes:
            if announced != "none":
                log.warning("No passes in the next 24 hours" if tles else
                            "No orbit data, will try again later")
                announced = "none"
            time.sleep(600)
            continue

        p = passes[0]
        key = (p.satellite.norad, round(p.end.timestamp() / 600))
        if key != announced:
            log.info("Next pass: %s", describe(p))
            announced = key
        wait = (p.start - now).total_seconds() - START_EARLY
        if wait > 0:
            # Short naps, so new orbit data and clock corrections are picked up.
            time.sleep(min(wait, 600))
            continue

        free_mb = shutil.disk_usage(cfg.output_dir).free // 2**20
        if free_mb < cfg.min_free_mb:
            log.error("Only %d MB free, skipping this pass. Delete old recordings in %s.",
                      free_mb, cfg.output_dir)
            recorded_until = p.end
            continue

        log.info("Recording %s", p.satellite.name)
        result = record(cfg, p.satellite, (p.end - now).total_seconds(), orbit.path)
        if result.exit_code and datetime.now(timezone.utc) < p.end:
            log.error("SatDump stopped early, trying again in a minute")
            time.sleep(60)
        else:
            recorded_until = p.end


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("-c", "--config", type=Path,
                        default=Path(__file__).resolve().parent / "config.toml")
    parser.add_argument("-v", "--verbose", action="store_true")
    commands = parser.add_subparsers(dest="command", required=True)
    sub = commands.add_parser("passes", help="list the coming passes")
    sub.add_argument("--hours", type=int, default=24)
    sub.set_defaults(function=command_passes)
    sub = commands.add_parser("test", help="record right now to check the hardware")
    sub.add_argument("--seconds", type=int, default=60)
    sub.set_defaults(function=command_test)
    sub = commands.add_parser("run", help="record every pass, forever")
    sub.set_defaults(function=command_run)
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    try:
        cfg = load_config(args.config)
        if args.command != "passes" and not shutil.which("satdump"):
            raise ConfigError("satdump is not installed (sudo apt install satdump)")
        cfg.output_dir.mkdir(parents=True, exist_ok=True)
        return args.function(cfg, args) or 0
    except ConfigError as e:
        log.error("%s", e)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
