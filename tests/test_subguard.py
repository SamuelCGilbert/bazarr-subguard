"""Tests on synthetic speech tracks: no video, ffmpeg or Bazarr needed (just numpy and srt)."""
import datetime
import os
import shutil
import subprocess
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

    def test_pal_drift_is_stretched(self):
        # subtitle timed for a 25 fps copy, video is 23.976 fps, plus a 1.5 s offset
        r = 25 / 23.976
        subs = subs_from(self.cues, lambda t: t - (t - 1.5) / r)
        w = sg.windows(self.audio, subs)
        self.assertIsNone(sg.fit_offsets(self.audio, subs)[1])
        res = sg.restretch(self.audio, subs, w)
        self.assertIsNotNone(res)
        self.assertAlmostEqual(res[0], r, delta=0.001)
        self.assertTrue(sg.in_sync(self.audio, res[2]))

    def test_broadcast_speedup_with_cut_is_stretched(self):
        # a rerun sped up by 2.7% (not a frame-rate ratio) with an ad-break cut of 6 s at minute 30
        r = 1.027
        subs = subs_from(self.cues, lambda t: t - t / r + (6.0 if t > 1800 else 0.0))
        w = sg.windows(self.audio, subs)
        res = sg.restretch(self.audio, subs, w)
        self.assertIsNotNone(res)
        self.assertAlmostEqual(res[0], r, delta=0.001)
        self.assertTrue(sg.in_sync(self.audio, res[2]))

    def test_wrong_subtitle_is_not_stretched(self):
        _, other = make_track(seed=7)
        subs = subs_from(other)
        self.assertIsNone(sg.restretch(self.audio, subs, sg.windows(self.audio, subs)))

    def test_same_timing_as_embedded_track(self):
        track, n = subs_from(self.cues), len(self.audio)
        self.assertTrue(sg.same_timing(subs_from(self.cues), track, n))
        self.assertFalse(sg.same_timing(subs_from(self.cues, lambda t: 1.5), track, n))
        _, other = make_track(seed=7)
        self.assertFalse(sg.same_timing(subs_from(other), track, n))

    def test_chopped_fit_is_not_plausible(self):
        subs = subs_from(self.cues)
        chopped = subs_from(self.cues, lambda t: 2.0 * (int(t // 120) % 2))   # a new offset every 2 minutes
        self.assertTrue(sg.plausible(self.audio, subs, subs))
        self.assertFalse(sg.plausible(self.audio, chopped, subs))

    def test_wrong_subtitle_is_not_ok(self):
        _, other = make_track(seed=7)
        self.assertNotEqual(sg.verdict(sg.windows(self.audio, subs_from(other)))[0], "ok")

    def test_isolated_spike_ignored(self):
        w = [(i * 2.5, 0.0, 9.0) for i in range(20)]
        w[8] = (20.0, 35.0, 9.0)                            # one window fooled by music
        self.assertEqual(sg.verdict(w), ("ok", 0.0))

    @staticmethod
    def lags(seq):
        """Windows every 2.5 min from a list of lags; None is a low-confidence window."""
        return [(i * 2.5, 0.0 if x is None else x, 1.0 if x is None else 9.0) for i, x in enumerate(seq)]

    def test_scattered_noise_is_ok(self):
        # a film score fools many windows, each to a different random offset (seen on How to Train Your Dragon)
        w = self.lags([3.5, None, 0.1, 0.0, None, -0.1, None, 0.2, 0.1, 4.6, None, 0.1, 0.1, -2.3, -0.1,
                       None, 0.0, -0.1, 3.2, -81.2, -81.2, 84.1, None, -19.7, 0.1, -38.2, 0.0, 0.1, 52.0])
        self.assertLess(sg.quality(w), sg.GOOD_FRAC)
        self.assertEqual(sg.verdict(w), ("ok", 0.0))

    def test_held_offset_is_not_noise(self):
        # mostly in sync, but one stretch holds +3.8 s: a different cut, not noise (Revenge of the Sith)
        w = self.lags([0.1, 0.0, -0.1, 0.2, 16.3, 0.1, -0.1, 0.0, 0.1, 42.5, 3.8, 3.8, 3.9, 0.0, -0.1, 0.1,
                       -25.4, 0.0, 0.1, 0.2, 85.5, 0.0])
        self.assertEqual(sg.verdict(w)[0], "stepped")

    def test_noise_needs_sync_all_through(self):
        # near zero only in the first half: the second half can't be judged in sync
        w = self.lags([0.0, 0.1, -0.1, 0.0, 0.2, 0.1, 0.0, -0.1, 30.0, -60.0, 12.0, 77.0, -41.0, 5.0, -88.0, 19.0])
        self.assertNotEqual(sg.verdict(w)[0], "ok")


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "needs ffmpeg")
class Embedded(unittest.TestCase):
    def test_find_and_extract_text_track(self):
        with tempfile.TemporaryDirectory() as d:
            sg.configure(env={"SUBGUARD_HOME": d})
            srt_in, mkv = os.path.join(d, "in.srt"), os.path.join(d, "v.mkv")
            with open(srt_in, "w") as f:
                f.write(srt.compose(subs_from([(i * 3.0 + 1, i * 3.0 + 2.5) for i in range(15)])))
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-t", "50", "-i", "anullsrc=r=8000:cl=mono",
                            "-i", srt_in, "-i", srt_in, "-map", "0", "-map", "1", "-map", "2", "-c:a", "pcm_s16le",
                            "-c:s", "srt", "-metadata:s:s:0", "language=eng", "-metadata:s:s:1", "language=eng",
                            "-metadata:s:s:1", "title=Forced", "-t", "50", mkv], check=True, timeout=60)
            tracks = sg.embedded_tracks(mkv, "en")
            self.assertEqual([t[0] for t in tracks], [1])            # the forced track is left out
            self.assertEqual(sg.embedded_tracks(mkv, "fr"), [])
            out = os.path.join(d, "out.srt")
            self.assertTrue(sg.extract_track(mkv, 1, out))
            self.assertEqual(len(sg.read_subs(out)), 15)


class Helpers(unittest.TestCase):
    def test_lang3(self):
        self.assertIn("eng", sg.lang3("en"))
        self.assertIn("ger", sg.lang3("de"))
        self.assertIn("deu", sg.lang3("de"))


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
