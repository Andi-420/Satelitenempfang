import dataclasses
import re
import threading
import unittest
from datetime import timedelta
from unittest import mock
from urllib.error import HTTPError
from urllib.request import urlopen

from PIL import Image

import satrx
import satweb
from test_satrx import START, TLES, TestCase

LOG = "(I) Progress nan%, SNR : 4.0dB, Peak SNR: 9.400000dB\n(I) Done! Goodbye\n"
CORRECTED = "msu_mr_rgb_AVHRR_221_False_Color_corrected.png"


class WebTest(TestCase):
    def setUp(self):
        super().setUp()
        self.out = self.cfg.output_dir
        (self.out / "satellites.tle").write_text("\n".join(TLES[59051] + TLES[57166]))
        self.passes = satrx.predict_passes(self.cfg, TLES, START, START + timedelta(days=1))
        self.library = satweb.Library(self.cfg)

    def add(self, start, names, log=LOG):
        folder = self.out / f"{start:%Y-%m-%d_%H%M%S}Z_METEOR-M2-4"
        (folder / "MSU-MR").mkdir(parents=True)
        (folder / "satdump.log").write_text(log)
        for name in names:
            image = Image.new("RGB", (900, 600), "blue")
            image.paste("red", (0, 0, 900, 300))    # red half on top
            image.save(folder / "MSU-MR" / name)
        return folder.name

    def pass_of_m2_4(self, daylight=None):
        return next(p for p in self.passes if p.satellite.norad == 59051
                    and daylight in (None, p.daylight))

    def test_details_match_the_prediction(self):
        p = self.pass_of_m2_4()
        name = self.add(p.start, ["MSU-MR-5.png"])
        r = self.library.get(name)
        self.assertEqual(r.max_elevation, round(p.max_elevation))
        self.assertEqual((r.daylight, r.peak_snr), (p.daylight, 9.4))
        self.assertEqual(r.satellite, "METEOR-M2 4")
        # Later on the stored details are used, not the newer orbit data.
        (self.out / "satellites.tle").unlink()
        self.assertEqual(satweb.Library(self.cfg).get(name), r)

    def test_unfinished_and_empty_recordings_are_hidden(self):
        self.add(START, ["MSU-MR-5.png"], log="still recording")
        self.add(START + timedelta(hours=1), [])
        self.assertEqual(self.library.recordings(), [])

    def test_best_picture(self):
        names = ["MSU-MR-1.png", "MSU-MR-5.png", "msu_mr_rgb_AVHRR_221_False_Color.png",
                 CORRECTED, "msu_mr_rgb_AVHRR_221_False_Color_corrected_map.png",
                 "rgb_msu_mr_rgb_AVHRR_221_False_Color_projected.png",
                 "msu_mr_rgb_MCIR_corrected.png"]
        r = self.library.get(self.add(self.pass_of_m2_4().start, names))
        self.assertEqual(dataclasses.replace(r, daylight=True).best, CORRECTED)
        for daylight in (False, None):
            self.assertEqual(dataclasses.replace(r, daylight=daylight).best,
                             "msu_mr_rgb_MCIR_corrected.png")

    def test_northbound_is_rotated_but_not_projections(self):
        names = [CORRECTED, "rgb_msu_mr_rgb_x_projected.png"]
        r = self.library.get(self.add(START, names))
        cache = satweb.PictureCache(self.dir / "cache")

        def top_is_red(northbound, name, size):
            recording = dataclasses.replace(r, northbound=northbound)
            cache.directory = self.dir / f"cache{northbound}"
            with Image.open(cache.get(recording, name, size)) as image:
                self.assertEqual(image.width, 640 if size == "small" else 900)
                red, _, blue = image.getpixel((image.width // 2, 10))
                return red > blue
        self.assertTrue(top_is_red(False, names[0], "small"))
        self.assertFalse(top_is_red(True, names[0], "small"))
        self.assertFalse(top_is_red(True, names[0], "full"))
        self.assertTrue(top_is_red(True, names[1], "full"))

    def test_titles(self):
        self.assertEqual(satweb.picture_title("MSU-MR-5.png"), "Channel 5, thermal infrared")
        self.assertEqual(satweb.picture_title("msu_mr_rgb_MCIR_corrected_map.png"),
                         "MCIR (corrected, map lines)")

    def test_website(self):
        name = self.add(self.pass_of_m2_4().start, [CORRECTED, "MSU-MR-5.png"])
        for hours in range(30):
            self.add(START - timedelta(days=9, hours=hours), ["MSU-MR-5.png"])
        server = satweb.make_server(self.cfg, self.dir / "cache", "127.0.0.1", 0)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}"

        with mock.patch.object(satweb.Library, "next_passes", return_value=self.passes):
            index = urlopen(base + "/").read().decode()
            second = urlopen(base + "/?page=2").read().decode()
        self.assertIn("Next passes", index)
        self.assertEqual(index.count('class="card"'), 24)
        self.assertEqual(second.count('class="card"'), 6)
        # The position of the station must not be on the page.
        self.assertNotRegex(index, r"latitude|longitude")

        detail = urlopen(f"{base}/pass/{name}").read().decode()
        for link in set(re.findall(r'(?:src|href)="(/[^"]*)"', index + detail)):
            with urlopen(base + link) as reply:
                self.assertEqual(reply.status, 200)

        for bad in ("/pass/nothing", "/pass/..", f"/image/small/{name}/..%2Fsatdump.log",
                    "/image/small/..%2F../config.toml", f"/image/huge/{name}/MSU-MR-5.png",
                    "/config.toml", "/../config.toml"):
            with self.assertRaises(HTTPError, msg=bad) as error:
                urlopen(base + bad)
            self.assertEqual(error.exception.code, 404)
            error.exception.close()


if __name__ == "__main__":
    unittest.main()
