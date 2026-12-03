"""Tests on synthetic speech tracks: no video, ffmpeg or Bazarr needed (just numpy and srt)."""
import datetime
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import subguard as sg  # noqa: E402  (also finds Bazarr's bundled libs)
import numpy as np  # noqa: E402
import srt  # noqa: E402

MINUTES = 60


def make_track(seed=1, minutes=MINUTES):
    """Random dialogue: cues of 1-4 s with 0.3-6 s gaps. Returns (speech array, cue list)."""
    rng = np.random.default_rng(seed)
    n = minutes * 60 * sg.SR
    audio = np.zeros(n, dtype=np.float32)
    cues, t = [], 2.0
    while t < minutes * 60 - 5:
        d = rng.uniform(1, 4)
        a, b = int(t * sg.SR), int((t + d) * sg.SR)
        audio[a:b] = 1.0
        cues.append((t, t + d))
        t += d + rng.uniform(0.3, 6)
    # VAD is imperfect: flip 5% of frames
    flip = rng.random(n) < 0.05
    audio[flip] = 1.0 - audio[flip]
    return audio, cues


def subs_from(cues, offset=lambda t: 0.0):
    out = []
    for i, (a, b) in enumerate(cues, 1):
        o = offset(a)
        out.append(srt.Subtitle(i, datetime.timedelta(seconds=a - o), datetime.timedelta(seconds=b - o), f"line {i}"))
    return out


class Analysis(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        sg.configure(env={"SUBGUARD_HOME": cls.tmp.name})
        cls.audio, cls.cues = make_track()

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_in_sync(self):
        w = sg.windows(self.audio, subs_from(self.cues))
        self.assertEqual(sg.verdict(w), ("ok", 0.0))

    def test_constant_offset_is_shifted(self):
        subs = subs_from(self.cues, lambda t: 2.4)          # subtitle 2.4 s early
        kind, off = sg.verdict(sg.windows(self.audio, subs))
        self.assertEqual(kind, "shift")
        self.assertAlmostEqual(off, 2.4, delta=0.1)
        self.assertTrue(sg.in_sync(self.audio, sg.shifted(subs, off)))

    def test_stepped_offset_is_aligned(self):
        # another cut: an extra 7 s scene at minute 20 and a 4 s one removed at minute 40
        step = lambda t: 0.0 if t < 1200 else (7.0 if t < 2400 else 3.0)  # noqa: E731
        subs = subs_from(self.cues, step)
        w = sg.windows(self.audio, subs)
        self.assertEqual(sg.verdict(w)[0], "stepped")
        fixed = sg.piecewise(self.audio, subs, w)
        self.assertIsNotNone(fixed)
        self.assertTrue(sg.in_sync(self.audio, fixed))

    def test_drift_is_not_fixable(self):
        subs = subs_from(self.cues, lambda t: t * 0.0012)   # 25 vs 23.976 fps-like drift
        w = sg.windows(self.audio, subs)
        kind, _ = sg.verdict(w)
        self.assertNotEqual(kind, "ok")
        self.assertLess(sg.quality(w), 0.85)

    def test_wrong_subtitle_is_not_ok(self):
        _, other = make_track(seed=7)
        self.assertNotEqual(sg.verdict(sg.windows(self.audio, subs_from(other)))[0], "ok")

    def test_isolated_spike_ignored(self):
        w = [(i * 2.5, 0.0, 9.0) for i in range(20)]
        w[8] = (20.0, 35.0, 9.0)                            # one window fooled by music
        self.assertEqual(sg.verdict(w), ("ok", 0.0))


class Helpers(unittest.TestCase):
    def test_lang_of(self):
        self.assertEqual(sg.lang_of("/tv/Show - S01E01.en.srt", "/tv/Show - S01E01.mkv"), "en")
        self.assertEqual(sg.lang_of("/tv/Show - S01E01.en.hi.srt", "/tv/Show - S01E01.mkv"), "en")

    def test_config_file_and_env(self):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "subguard.conf"), "w") as f:
                f.write("# comment\nSUBGUARD_SWEEP_ROOTS=/tv:/movies\nMAX_TRIES=2\nBAZARR_URL='http://bazarr:6767/'\n")
            cfg = sg.configure(env={"SUBGUARD_HOME": d, "MAX_TRIES": "6"})
            self.assertEqual(sg.sweep_roots(), ["/tv", "/movies"])
            self.assertEqual(cfg["MAX_TRIES"], 6)            # environment wins over the file
            self.assertEqual(cfg["BAZARR_URL"], "http://bazarr:6767")
            self.assertEqual(cfg["BAZARR_DB"], "/config/db/bazarr.db")
            self.assertTrue(os.path.isdir(os.path.join(d, "queue")))

    def test_api_key_from_bazarr_config(self):
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, "config"))
            with open(os.path.join(d, "config", "config.yaml"), "w") as f:
                f.write("analytics:\n  enabled: false\nauth:\n  apikey: abc123\n  type: null\n")
            sg.configure(env={"SUBGUARD_HOME": d, "BAZARR_CONFIG_DIR": d})
            self.assertEqual(sg.api_key(), "abc123")

    def test_trim(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "x.log")
            with open(p, "w") as f:
                f.write("".join(f"line {i}\n" for i in range(1000)))
            sg.trim(p, limit=1000)
            text = open(p).read()
            self.assertLessEqual(len(text), 500)
            self.assertTrue(text.endswith("line 999\n"))
            self.assertTrue(text.startswith("line "))


if __name__ == "__main__":
    unittest.main()
