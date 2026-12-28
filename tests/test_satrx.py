import os
import stat
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import satrx

UTC = timezone.utc


def checksum(line):
    return line + str(sum(int(c) if c.isdigit() else c == "-" for c in line) % 10)


# Made-up elements on a Meteor-like orbit.
def make_tle(norad, anomaly):
    return (f"METEOR-TEST {norad}",
            checksum(f"1 {norad}U 24039A   26362.00000000  .00000100  00000-0  60000-4 0  999"),
            checksum(f"2 {norad}  98.7000 320.0000 0007000 100.0000 {anomaly:8.4f} 14.22000000 1000"))


TLE_4, TLE_3 = make_tle(59051, 260.0), make_tle(57166, 230.0)
TLES = {59051: TLE_4, 57166: TLE_3}
START = datetime(2026, 12, 28, 12, tzinfo=UTC)

FAKE_SATDUMP = """#!/bin/sh
out="$3"
echo "$@" > "$out/args"
echo "(I) Progress nan%, SNR : 4.0dB, Peak SNR: 11.500000dB"
echo "(I) Progress inf%, Viterbi : SYNCED BER : 0.01, Deframer : SYNCED"
touch "$out/x.cadu"
if [ -n "$FAKE_FAIL" ]; then printf '\\033[31m(E) No dongle!\\033[m\\n'; exit 1; fi
mkdir "$out/MSU-MR"; touch "$out/MSU-MR/a.png" "$out/MSU-MR/b.png"
"""


class TestCase(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.dir = Path(temporary.name)
        example = Path(satrx.__file__).with_name("config.example.toml").read_text()
        self.example = example.replace('"~/meteor"', f'"{self.dir}/out"')
        text = (self.example.replace("latitude = 0.0", "latitude = 50.0")
                .replace("longitude = 0.0", "longitude = 10.0"))
        self.config_path = self.dir / "config.toml"
        self.config_path.write_text(text)
        self.cfg = satrx.load_config(self.config_path)
        self.cfg.output_dir.mkdir()


class ConfigTest(TestCase):
    def test_example_needs_a_location(self):
        self.config_path.write_text(self.example)
        with self.assertRaises(satrx.ConfigError):
            satrx.load_config(self.config_path)

    def test_frequency(self):
        self.assertEqual(self.cfg.satellites[0].frequency, 137_900_000)


class PassTest(TestCase):
    def test_matches_independent_calculation(self):
        """Compare with SGP4 positions and textbook geometry instead of ephem."""
        try:
            from sgp4.api import Satrec, jday
        except ImportError:
            self.skipTest("sgp4 is not installed")
        import math

        def elevation(sat, when):
            jd, fr = jday(when.year, when.month, when.day, when.hour, when.minute,
                          when.second + when.microsecond / 1e6)
            _, r, _ = sat.sgp4(jd, fr)
            gmst = math.radians((280.46061837 + 360.98564736629 * (jd - 2451545.0 + fr)) % 360)
            x = r[0] * math.cos(gmst) + r[1] * math.sin(gmst)
            y = -r[0] * math.sin(gmst) + r[1] * math.cos(gmst)
            lat, lon = math.radians(50), math.radians(10)
            e2 = 0.00669437999
            n = 6378.137 / math.sqrt(1 - e2 * math.sin(lat) ** 2)
            up = (math.cos(lat) * math.cos(lon), math.cos(lat) * math.sin(lon), math.sin(lat))
            d = (x - n * up[0], y - n * up[1], r[2] - n * (1 - e2) * up[2])
            return math.degrees(math.asin(sum(a * b for a, b in zip(d, up)) / math.hypot(*d)))

        passes = satrx.predict_passes(self.cfg, TLES, START, START + timedelta(days=2))
        self.assertGreater(len(passes), 8)
        for p in passes:
            sat = Satrec.twoline2rv(*TLES[p.satellite.norad][1:])
            self.assertAlmostEqual(elevation(sat, p.start), 5, delta=0.1)
            self.assertAlmostEqual(elevation(sat, p.end), 5, delta=0.1)
            top = max(elevation(sat, p.start + timedelta(seconds=s))
                      for s in range(int((p.end - p.start).total_seconds())))
            self.assertAlmostEqual(top, p.max_elevation, delta=0.3)

    def test_pass_already_under_way_is_found(self):
        p = satrx.predict_passes(self.cfg, TLES, START, START + timedelta(days=1))[0]
        middle = p.start + (p.end - p.start) / 2
        again = satrx.predict_passes(self.cfg, TLES, middle, middle + timedelta(hours=1))[0]
        self.assertAlmostEqual((again.start - p.start).total_seconds(), 0, delta=1)

    def test_overlap_keeps_the_higher_pass(self):
        def make(start, end, top):
            return satrx.Pass(self.cfg.satellites[0], START + timedelta(minutes=start),
                              START + timedelta(minutes=end), top, True)
        low, high, later = make(0, 10, 30), make(5, 15, 70), make(20, 30, 25)
        self.assertEqual(satrx.without_overlaps([low, high, later]), [high, later])


class OrbitDataTest(TestCase):
    def setUp(self):
        super().setUp()
        self.orbit = satrx.OrbitData(self.cfg)

    def test_falls_back_to_second_source_and_caches(self):
        with mock.patch.object(satrx, "fetch_celestrak", side_effect=OSError("blocked")) as one, \
                mock.patch.object(satrx, "fetch_satnogs", return_value=TLES) as two, \
                self.assertLogs(satrx.log):
            self.assertEqual(self.orbit.get(), TLES)
            self.assertEqual(self.orbit.get(), TLES)
        self.assertEqual((one.call_count, two.call_count), (1, 1))

    def test_failure_keeps_old_data_and_does_not_hammer(self):
        self.orbit.path.write_text("\n".join(TLE_4 + TLE_3))
        old = time.time() - 3 * 86400
        os.utime(self.orbit.path, (old, old))
        with mock.patch.object(satrx, "http_get", side_effect=OSError("down")) as get, \
                self.assertLogs(satrx.log):
            self.assertEqual(self.orbit.get(), TLES)
            calls = get.call_count
            self.assertEqual(self.orbit.get(), TLES)
            self.assertEqual(get.call_count, calls)

    def test_satnogs_format(self):
        reply = '[{"tle0": "0 %s", "tle1": "%s", "tle2": "%s"}]' % TLE_4
        with mock.patch.object(satrx, "http_get", return_value=reply):
            self.assertEqual(satrx.fetch_satnogs([59051]), {59051: TLE_4})


class RecordTest(TestCase):
    def setUp(self):
        super().setUp()
        program = self.dir / "satdump"
        program.write_text(FAKE_SATDUMP)
        program.chmod(program.stat().st_mode | stat.S_IXUSR)
        patch = mock.patch.dict(os.environ, PATH=f"{self.dir}:{os.environ['PATH']}")
        patch.start()
        self.addCleanup(patch.stop)

    def test_record(self):
        with self.assertLogs(satrx.log):
            result = satrx.record(self.cfg, self.cfg.satellites[0], 60, "x.tle")
        self.assertEqual(result, satrx.Result(0, 2, 11.5, True))
        arguments = next(self.cfg.output_dir.rglob("args")).read_text()
        self.assertIn("--frequency 137900000 --gain 20 --timeout 60", arguments)
        self.assertNotIn("--bias", arguments)

    def test_failure_shows_the_error_from_satdump(self):
        with mock.patch.dict(os.environ, FAKE_FAIL="1"), self.assertLogs(satrx.log) as logs:
            result = satrx.record(self.cfg, self.cfg.satellites[0], 60, "x.tle")
        self.assertEqual((result.exit_code, result.pictures), (1, 0))
        self.assertIn("ERROR:satrx:SatDump: No dongle!", logs.output)

    def test_hung_startup_is_restarted(self):
        """The first start hangs before recording, the second one works."""
        program = self.dir / "satdump"
        program.write_text(FAKE_SATDUMP.replace(
            "#!/bin/sh\n", '#!/bin/sh\n[ -e "$3/hung" ] || { touch "$3/hung"; exec sleep 60; }\n'))
        with mock.patch.object(satrx, "START_TIMEOUT", 1), self.assertLogs(satrx.log) as logs:
            result = satrx.record(self.cfg, self.cfg.satellites[0], 60, "x.tle")
        self.assertEqual(result.pictures, 2)
        self.assertIn("restarting", logs.output[0])

    def run_loop(self, tick_limit):
        """Drive command_run with a simulated clock; return the recordings made."""
        clock = [START]
        recordings = []

        class FakeDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return clock[0]

        def sleep(seconds):
            clock[0] += timedelta(seconds=seconds)
            if clock[0] > START + tick_limit:
                raise KeyboardInterrupt

        def record(cfg, satellite, seconds, path):
            recordings.append((clock[0], satellite, seconds))
            failed = len(recordings) == 1       # the first attempt fails at once
            clock[0] += timedelta(seconds=2 if failed else seconds + 60)
            return satrx.Result(int(failed), 0, 0, False)

        with mock.patch.object(satrx, "datetime", FakeDatetime), \
                mock.patch.object(satrx.time, "sleep", sleep), \
                mock.patch.object(satrx, "record", record), \
                mock.patch.object(satrx, "wait_for_clock"), \
                mock.patch.object(satrx.signal, "signal"), \
                mock.patch.object(satrx.OrbitData, "get", return_value=TLES), \
                self.assertLogs(satrx.log), self.assertRaises(KeyboardInterrupt):
            satrx.command_run(self.cfg, None)
        return recordings

    def test_run_records_every_pass_once_and_retries_a_failure(self):
        recordings = self.run_loop(timedelta(days=1))
        expected = satrx.upcoming(self.cfg, TLES, START, 24)
        self.assertGreater(len(expected), 3)
        first, retry, *others = recordings
        self.assertEqual((retry[0] - first[0]).total_seconds(), 62)
        starts = [first[0]] + [r[0] for r in others]
        for p in expected[:-1]:
            near = [s for s in starts if abs((s - p.start).total_seconds()) < 10]
            self.assertEqual(len(near), 1, p)
        for when, _, seconds in recordings:
            self.assertLess(seconds, 1000)
            self.assertGreater(seconds, 120)


if __name__ == "__main__":
    unittest.main()
