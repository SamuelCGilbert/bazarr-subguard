#!/usr/bin/env python3
"""subguard: check every subtitle Bazarr downloads against the video's audio, and fix or replace it.

Bazarr's score barely weighs which release a subtitle was made for, and its sync applies a single
offset, so subtitles made for another cut (HDTV/web vs Blu-ray, extended vs theatrical) get through
out of sync. subguard compares each subtitle with the speech in the audio and keeps it, shifts it,
re-aligns it per segment, stretches it (wrong frame rate), takes the video's own text track, or
blacklists it in Bazarr so Bazarr fetches the next candidate.

Usage:
  subguard.py enqueue <video> <subtitle>   queue a subtitle (called by hook.sh from Bazarr)
  subguard.py work                         process the queue, then the library sweep if it is on
  subguard.py check <video> <subtitle>     print the analysis; change nothing
  subguard.py sweep on|off                 turn the sweep of existing subtitles on or off
  subguard.py status                       counts by result
  subguard.py config                       print the settings in use
  subguard.py version

Settings come from subguard.conf next to this script (or in SUBGUARD_HOME), then from environment
variables of the same name. See subguard.conf.example.
"""
import datetime
import glob
import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request

__version__ = "1.2.0"
HERE = os.path.dirname(os.path.abspath(__file__))

# Bazarr ships srt and ffsubsync in its own libs folder. Use it when the modules aren't installed.
for _p in [os.environ.get("BAZARR_LIBS", "")] + ["/app/bin/libs", "/app/bazarr/bin/libs"]:
    if _p and os.path.isdir(_p) and _p not in sys.path:
        sys.path.append(_p)

import numpy as np  # noqa: E402
import srt  # noqa: E402

# srt logs every cue it "legalises"; ffsubsync is chatty too. Keep the worker output readable.
for _name in ("srt", "ffsubsync"):
    logging.getLogger(_name).setLevel(logging.ERROR)

DEFAULTS = {
    "SUBGUARD_HOME": HERE,          # state, queue, log and backups live here
    "SUBGUARD_SWEEP_ROOTS": "",     # media folders for the library sweep, separated by ":" or ","
    "BAZARR_URL": "http://localhost:6767",   # include the URL base if you set one, e.g. .../bazarr
    "BAZARR_API_KEY": "",           # empty: read from <BAZARR_CONFIG_DIR>/config/config.yaml
    "BAZARR_CONFIG_DIR": "/config",
    "BAZARR_DB": "",                # empty: <BAZARR_CONFIG_DIR>/db/bazarr.db
    "FFMPEG_PATH": "",              # folder that holds ffmpeg; empty: found on PATH
    "TOLERANCE": 0.5,               # seconds: a window counts as in sync within this
    "GOOD_FRACTION": 0.85,          # share of confident windows that must agree
    "MAX_TRIES": 4,                 # replacements per video and language before giving up
    "MIN_CUES": 30,                 # skip subtitles with fewer cues (signs, songs)
    "SETTLE_SECONDS": 20,           # wait this long after a download before checking it
    "REPLACE_WAIT": 90,             # seconds to wait for Bazarr to deliver a replacement
    "KEEP_DAYS": 60,                # keep removed/changed originals this long
    "VAD_CACHE_DAYS": 3,            # keep the cached speech detection this long
    "NICE": 15,                     # CPU priority of the worker
}

SR = 100                            # VAD frames per second
WIN, STEP, MAXLAG = 300, 150, 90    # seconds: window length, window step, largest offset searched
CONF = 3.0                          # window confidence needed to count
MIN_CONF_FRAC = 0.5                 # below this share of confident windows: can't judge
NOISY_NEAR = 0.8                    # seconds: "near zero" for the noisy-but-in-sync check
NOISY_MIN = 6                       # ... needs this many confident windows near zero,
NOISY_PER_THIRD = 2                 # ... this many in each third of the video,
NOISY_RUN = 3                       # ... and no off-zero offset held by this many windows in a row
FPS_RATIOS = (25 / 23.976, 23.976 / 25, 25 / 24, 24 / 25, 24 / 23.976, 23.976 / 24)
MAX_STRETCH = 0.08                  # largest speed difference a stretch may correct (8%)
EXTRACT_TIMEOUT = 3600              # seconds for copying subtitle tracks out of a (large) video
MIN_STRETCH = 0.0003                # smaller "stretches" are no stretch at all: leave those to shift/align
STRETCH_CONF_FRAC = 0.6             # a stretched fix needs this share of confident windows
VIDEO_EXT = (".mkv", ".mp4", ".avi", ".m4v", ".mov", ".ts", ".webm", ".wmv")
MAX_TEXT_LOG = 10 * 1024 * 1024     # trim the log and worker output beyond this size

CFG = {}
HOME = QUEUE = VADDIR = KEEP = LOG = ATTN = SWEEP_FLAG = ""
TOL, GOOD_FRAC, MAX_TRIES = 0.5, 0.85, 4


def read_conf(path):
    out = {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def configure(env=None, create=True):
    """Load settings: defaults, then subguard.conf, then environment variables."""
    global CFG, HOME, QUEUE, VADDIR, KEEP, LOG, ATTN, SWEEP_FLAG, TOL, GOOD_FRAC, MAX_TRIES
    env = os.environ if env is None else env
    cfg = dict(DEFAULTS)
    home = env.get("SUBGUARD_HOME") or HERE
    conf = env.get("SUBGUARD_CONFIG") or os.path.join(home, "subguard.conf")
    if os.path.exists(conf):
        cfg.update({k: v for k, v in read_conf(conf).items() if k in DEFAULTS})
    cfg.update({k: env[k] for k in DEFAULTS if env.get(k)})
    for k, v in DEFAULTS.items():
        if isinstance(v, (int, float)):
            cfg[k] = type(v)(cfg[k])
    cfg["BAZARR_URL"] = cfg["BAZARR_URL"].rstrip("/")
    cfg["BAZARR_DB"] = cfg["BAZARR_DB"] or os.path.join(cfg["BAZARR_CONFIG_DIR"], "db", "bazarr.db")
    if not cfg["FFMPEG_PATH"]:
        cfg["FFMPEG_PATH"] = os.path.dirname(shutil.which("ffmpeg") or "/usr/bin/ffmpeg")
    CFG = cfg
    HOME = cfg["SUBGUARD_HOME"]
    QUEUE, VADDIR, KEEP = f"{HOME}/queue", f"{HOME}/vad", f"{HOME}/removed"
    LOG, ATTN, SWEEP_FLAG = f"{HOME}/subguard.log", f"{HOME}/needs-attention.txt", f"{HOME}/sweep-enabled"
    TOL, GOOD_FRAC, MAX_TRIES = cfg["TOLERANCE"], cfg["GOOD_FRACTION"], cfg["MAX_TRIES"]
    if create:
        for d in (HOME, QUEUE, VADDIR, KEEP):
            os.makedirs(d, exist_ok=True)
    return cfg


def sweep_roots():
    return [p for p in re.split(r"[:,]", CFG.get("SUBGUARD_SWEEP_ROOTS", "")) if p.strip()]


def log(result, video, detail=""):
    line = f"{datetime.datetime.now():%Y-%m-%d %H:%M:%S} {result:12} {video} | {detail}"
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(line + "\n")
    print(line, flush=True)


def db():
    c = sqlite3.connect(f"{HOME}/state.db", timeout=60)
    c.execute("create table if not exists checked (sub text primary key, mtime real, result text, ts text)")
    c.execute("create table if not exists attempts (video text, lang text, n int, best_q real, best_path text, "
              "primary key (video, lang))")
    return c


# ---------------------------------------------------------------- analysis
def vad(video):
    """Speech per 10 ms frame of the video's audio (webrtc VAD via ffsubsync), cached on disk."""
    st = os.stat(video)
    key = hashlib.md5(f"{video}|{st.st_size}|{int(st.st_mtime)}".encode()).hexdigest()
    p = f"{VADDIR}/{key}.npy"
    if os.path.exists(p):
        os.utime(p)
        return np.load(p)
    from ffsubsync.speech_transformers import VideoSpeechTransformer
    t = VideoSpeechTransformer(vad="webrtc", sample_rate=SR, frame_rate=48000, non_speech_label=0.0,
                               ffmpeg_path=CFG["FFMPEG_PATH"])
    t.fit(video)
    a = np.asarray(t.video_speech_results_, dtype=np.float32)
    np.save(p, a)
    return a


def read_subs(path):
    with open(path, "rb") as f:
        raw = f.read()
    for enc in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            return list(srt.parse(raw.decode(enc), ignore_errors=True))
        except UnicodeDecodeError:
            continue
    return []


def write_subs(path, subs):
    subs = [s for s in subs if s.end.total_seconds() > 0]
    for s in subs:
        if s.start.total_seconds() < 0:
            s.start = datetime.timedelta(0)
    tmp = path + ".subguard-tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(srt.compose(subs, reindex=True))
    os.replace(tmp, path)


def copy_file(src, dst):
    with open(src, "rb") as a, open(dst, "wb") as b:
        b.write(a.read())


def sub_array(subs, n, shift=0.0):
    a = np.zeros(n, dtype=np.float32)
    for s in subs:
        b = int((s.start.total_seconds() + shift) * SR)
        e = int((s.end.total_seconds() + shift) * SR)
        b, e = max(0, b), min(n, e)
        if e > b:
            a[b:e] = 1.0
    return a


def windows(audio, subs):
    """[(start_min, lag_s, confidence)]; lag = how much later the speech is than the subtitle."""
    s_all = sub_array(subs, len(audio))
    win, step, maxlag = WIN * SR, STEP * SR, MAXLAG * SR
    out = []
    for st in range(0, max(1, len(audio) - win // 2), step):
        s = s_all[st:st + win]
        if s.sum() < 20 * SR:
            continue
        lo, hi = max(0, st - maxlag), min(len(audio), st + win + maxlag)
        a0, s0 = audio[lo:hi] - audio[lo:hi].mean(), s - s.mean()
        if len(a0) < len(s0):
            continue
        nf = 1 << (len(a0) + len(s0) - 1).bit_length()
        c = np.fft.irfft(np.fft.rfft(a0, nf) * np.conj(np.fft.rfft(s0, nf)), nf)[: len(a0) - len(s0) + 1]
        k = int(np.argmax(c))
        conf = float((c[k] - np.median(c)) / (np.std(c) + 1e-9))
        out.append((round(st / SR / 60, 1), round((lo + k - st) / SR, 2), round(conf, 1)))
    return out


def confident(w):
    """Confident windows, minus isolated spikes: a window that disagrees with both neighbours while the
    neighbours agree with each other is noise (music, credits), not a real offset."""
    c = [x for x in w if x[2] >= CONF]
    out = []
    for i, x in enumerate(c):
        if 0 < i < len(c) - 1:
            a, b = c[i - 1][1], c[i + 1][1]
        elif i == 0 and len(c) >= 3:
            a, b = c[1][1], c[2][1]
        elif i == len(c) - 1 and len(c) >= 3:
            a, b = c[-2][1], c[-3][1]
        else:
            out.append(x)
            continue
        if abs(x[1] - a) > TOL and abs(x[1] - b) > TOL and abs(a - b) <= TOL:
            continue
        out.append(x)
    return out


def quality(w):
    c = confident(w)
    return 0.0 if not c else sum(1 for x in c if abs(x[1]) <= TOL) / len(c)


def verdict(w):
    """-> (kind, offset). kind: ok | shift | stepped | unsure."""
    conf = confident(w)
    if not w or len([x for x in w if x[2] >= CONF]) < MIN_CONF_FRAC * len(w) or len(conf) < 3:
        return "unsure", 0.0
    near0 = [x for x in conf if abs(x[1]) <= TOL]
    if len(near0) >= GOOD_FRAC * len(conf):
        return "ok", 0.0
    med = float(np.median([x[1] for x in conf]))
    agree = [x for x in conf if abs(x[1] - med) <= TOL]
    if len(agree) >= GOOD_FRAC * len(conf):
        return "shift", float(np.median([x[1] for x in agree]))
    if noisy(w):
        return "ok", 0.0
    return "stepped", 0.0


def noisy(w):
    """In sync, with music or crowd noise scattering the other windows: most confident windows sit near zero,
    spread over the whole video, and the rest jump around at random. A wrong cut or drift instead holds an
    off-zero offset for several windows in a row, so any such run means it is not just noise."""
    c = [x for x in w if x[2] >= CONF]
    near = [x for x in c if abs(x[1]) <= NOISY_NEAR]
    if len(near) < NOISY_MIN or len(near) < 0.5 * len(c):
        return False
    end = w[-1][0] + WIN / 60
    thirds = [0, 0, 0]
    for x in near:
        thirds[min(2, int(3 * (x[0] + WIN / 120) / end))] += 1
    if min(thirds) < NOISY_PER_THIRD:
        return False
    run = 1
    for a, b in zip(c, c[1:]):
        run = run + 1 if abs(a[1]) > NOISY_NEAR and abs(b[1] - a[1]) <= TOL else 1
        if run >= NOISY_RUN:
            return False
    return True


def in_sync(audio, subs):
    k, _ = verdict(windows(audio, subs))
    return k == "ok"


def piecewise(audio, subs, w):
    """Give each cue one of the offsets seen in the windows (Viterbi with a switching cost), then fine-tune
    each segment to 10 ms. Returns the new cue list, or None."""
    lags = sorted(x[1] for x in confident(w))
    cl = []
    for lag in lags:
        if cl and lag - cl[-1][-1] <= 0.3:
            cl[-1].append(lag)
        else:
            cl.append([lag])
    offs = [float(np.median(c)) for c in cl if len(c) >= 2]
    if not offs or not subs:
        return None
    N = len(audio)
    cs = np.concatenate([[0], np.cumsum(audio)])

    def score(s, o):
        b = max(0, min(N, int(round((s.start.total_seconds() + o) * SR))))
        e = max(0, min(N, int(round((s.end.total_seconds() + o) * SR))))
        return 0.0 if e <= b else 2 * (cs[e] - cs[b]) - (e - b)

    K = len(offs)
    S = np.array([[score(s, o) for o in offs] for s in subs])
    PEN = 400.0
    best = S[0].copy()
    back = np.zeros((len(subs), K), dtype=int)
    for i in range(1, len(subs)):
        j = int(np.argmax(best))
        sw = best[j] - PEN
        keep = best >= sw
        back[i] = np.where(keep, np.arange(K), j)
        best = np.where(keep, best, sw) + S[i]
    path = [int(np.argmax(best))]
    for i in range(len(subs) - 1, 0, -1):
        path.append(int(back[i][path[-1]]))
    path = path[::-1]
    segs = []
    for i, k in enumerate(path):
        if segs and segs[-1][2] == k:
            segs[-1][1] = i
        else:
            segs.append([i, i, k])
    out = [srt.Subtitle(s.index, s.start, s.end, s.content) for s in subs]
    for a, b, k in segs:
        cands = offs[k] + np.arange(-0.5, 0.501, 0.01)
        o = float(cands[int(np.argmax([sum(score(subs[i], c) for i in range(a, b + 1)) for c in cands]))])
        d = datetime.timedelta(seconds=o)
        for i in range(a, b + 1):
            out[i].start += d
            out[i].end += d
    return out


def shifted(subs, sec):
    d = datetime.timedelta(seconds=sec)
    return [srt.Subtitle(s.index, s.start + d, s.end + d, s.content) for s in subs]


def scaled(subs, ratio):
    """Stretch every cue time by ratio (around 0:00)."""
    td = datetime.timedelta
    return [srt.Subtitle(s.index, td(seconds=s.start.total_seconds() * ratio),
                         td(seconds=s.end.total_seconds() * ratio), s.content) for s in subs]


def drift_ratio(w):
    """Speed ratio from the windows' lags (robust Theil-Sen slope), or None. The lag of a subtitle made for
    a faster or slower copy grows steadily: speech time = ratio * subtitle time + offset."""
    c = confident(w)
    if len(c) < 4:
        return None
    t = [x[0] * 60 + WIN / 2 for x in c]
    slopes = [(c[j][1] - c[i][1]) / (t[j] - t[i])
              for i in range(len(c)) for j in range(i + 1, len(c)) if t[j] - t[i] >= WIN]
    return 1 + float(np.median(slopes)) if slopes else None


def fit_offsets(audio, subs):
    """Shift or align a subtitle whose speed is right. -> (kind, new cues) or (None, None)."""
    w = windows(audio, subs)
    kind, off = verdict(w)
    if kind == "ok":
        return "ok", subs
    if kind == "shift":
        new = shifted(subs, off)
        if in_sync(audio, new):
            return "shift", new
    if kind in ("shift", "stepped"):
        al = piecewise(audio, subs, w)
        if al is not None and in_sync(audio, al):
            return "align", al
    return None, None


def restretch(audio, subs, w):
    """Fix a subtitle made for a copy that runs at another speed: PAL (25 fps) vs film (23.976/24 fps), or a
    broadcast that was sped up. Tries the speed fitted from the windows, then the usual frame-rate ratios;
    each is refined once from the stretched result, then shifted or aligned per segment and must come out
    in sync. -> (ratio, kind, new cues) or None."""
    tried, cands, found = [], [], []
    r = drift_ratio(w)
    if r is not None and 0.0005 < abs(r - 1) <= MAX_STRETCH:
        cands.append(r)
    cands += FPS_RATIOS
    for r in cands:
        for _ in range(3):                  # refine the ratio from the stretched result's own drift
            if any(abs(r - x) < 0.00005 for x in tried) or abs(r - 1) > MAX_STRETCH:
                break
            tried.append(r)
            s2 = scaled(subs, r)
            kind, new = fit_offsets(audio, s2)
            if new is not None:
                if abs(r - 1) >= MIN_STRETCH and plausible(audio, s2, new):
                    found.append((closeness(audio, new), r, kind, new))
                break
            r2 = drift_ratio(windows(audio, s2))
            if r2 is None or abs(r2 - 1) < 0.00005:
                break
            r *= r2
    if not found:
        return None
    _, r, kind, new = max(found, key=lambda x: x[0])
    return r, kind, new


def segments(old, new):
    """Number of runs of cues that were moved by the same amount."""
    d = [n.start.total_seconds() - o.start.total_seconds() for o, n in zip(old, new)]
    return 1 + sum(1 for i in range(1, len(d)) if abs(d[i] - d[i - 1]) > 0.05)


def plausible(audio, before, after):
    """Guard against a stretch that only fits by chopping a wrong subtitle into many pieces (sitcoms with
    laugh tracks are the risk): keep most windows confident, and allow one cut per 6 minutes at most."""
    w = windows(audio, after)
    if not w or len([x for x in w if x[2] >= CONF]) < STRETCH_CONF_FRAC * len(w):
        return False
    return segments(before, after) <= max(4, len(audio) / SR / 60 / 6)


def closeness(audio, subs):
    """How well cues sit on speech: share of confident windows in sync, then smaller lags win."""
    c = confident(windows(audio, subs))
    if not c:
        return (0.0, 0.0)
    return (sum(1 for x in c if abs(x[1]) <= TOL) / len(c), -float(np.mean([abs(x[1]) for x in c])))


def repair(audio, subs, w=None):
    """Every fix subguard knows, cheapest first. -> (kind, new cues, detail) or (None, None, "")."""
    kind, new = fit_offsets(audio, subs)
    if new is not None:
        return kind, new, ""
    st = restretch(audio, subs, windows(audio, subs) if w is None else w)
    if st is not None:
        return "stretch", st[2], f"x{st[0]:.5f}" + ("" if st[1] == "ok" else f" + {st[1]}")
    return None, None, ""


TEXT_SUB_CODECS = ("subrip", "ass", "ssa", "mov_text", "webvtt", "text")


def lang3(code):
    """ISO 639-1 or -2 code -> set of the codes a container may use for it."""
    code = (code or "").lower()
    out = {code}
    try:
        from babelfish import Language     # shipped with Bazarr
        lang = Language.fromietf(code) if len(code) == 2 else Language.fromalpha3b(code)
        out |= {lang.alpha3, lang.alpha3b}
        try:
            out.add(lang.alpha2)
        except Exception:
            pass
    except Exception:
        out |= {"en": {"eng"}, "eng": {"en"}}.get(code, set())
    return out


def embedded_tracks(video, lang):
    """Text subtitle tracks in the video for this language (not forced): [(stream index, title)]."""
    import subprocess
    probe = os.path.join(CFG["FFMPEG_PATH"], "ffprobe")
    try:
        out = subprocess.run([probe if os.path.exists(probe) else "ffprobe", "-v", "error", "-select_streams", "s",
                              "-show_entries", "stream=index,codec_name:stream_tags=language,title:stream_disposition=forced",
                              "-of", "json", video], capture_output=True, text=True, timeout=300).stdout
        streams = json.loads(out).get("streams", [])
    except Exception:
        return []
    want = lang3(lang)
    res = []
    for s in streams:
        tags, title = s.get("tags", {}), (s.get("tags", {}).get("title") or "")
        if (s.get("codec_name") in TEXT_SUB_CODECS and (tags.get("language") or "").lower() in want
                and not s.get("disposition", {}).get("forced") and not re.search(r"forced|signs", title, re.I)):
            res.append((s["index"], title))
    return res


def extract_tracks(video, indexes, dests):
    """Copy several subtitle tracks out of the video in one pass (each pass reads the whole file)."""
    import subprocess
    ff = os.path.join(CFG["FFMPEG_PATH"], "ffmpeg")
    cmd = [ff if os.path.exists(ff) else "ffmpeg", "-v", "error", "-y", "-i", video]
    for index, dest in zip(indexes, dests):
        cmd += ["-map", f"0:{index}", "-f", "srt", dest]
    r = subprocess.run(cmd, capture_output=True, timeout=EXTRACT_TIMEOUT)
    return r.returncode == 0


def extract_track(video, index, dest):
    return extract_tracks(video, [index], [dest]) and os.path.exists(dest)


def embedded_subs(video, lang):
    """The video's own text subtitle tracks in this language: [(stream index, cues)]."""
    tracks = embedded_tracks(video, lang)
    if not tracks:
        return []
    tmps = [f"{HOME}/embedded-{os.getpid()}-{i}.srt" for i, _ in tracks]
    out = []
    try:
        extract_tracks(video, [i for i, _ in tracks], tmps)
        for (index, _), tmp in zip(tracks, tmps):
            subs = read_subs(tmp) if os.path.exists(tmp) else []
            if len(subs) >= CFG["MIN_CUES"]:
                out.append((index, subs))
    except Exception:
        pass                                 # a video that can't be read just has no usable track
    finally:
        for tmp in tmps:
            if os.path.exists(tmp):
                os.remove(tmp)
    return out


def same_timing(subs, track, n):
    """True when a subtitle is timed like the video's own track (compared cue against cue, no audio)."""
    return verdict(windows(sub_array(track, n), subs))[0] == "ok"


def from_embedded(audio, tracks):
    """The first embedded track that is (or can be made) in sync with the speech: (cues, detail) or (None, "")."""
    for index, track in tracks:
        kind, new, how = repair(audio, track)
        if new is not None:
            return new, f"track {index}" + ("" if kind == "ok" else f", {kind}{(' ' + how) if how else ''}")
    return None, ""


# ---------------------------------------------------------------- Bazarr
def api_key():
    if CFG["BAZARR_API_KEY"]:
        return CFG["BAZARR_API_KEY"]
    path = os.path.join(CFG["BAZARR_CONFIG_DIR"], "config", "config.yaml")
    with open(path, encoding="utf-8") as f:
        text = f.read()
    try:
        import yaml
        return yaml.safe_load(text)["auth"]["apikey"]
    except Exception:
        return re.search(r"^auth:\n(?:  .*\n)*?  apikey: (\S+)", text, re.M).group(1)


def api(method, path, data):
    req = urllib.request.Request(CFG["BAZARR_URL"] + "/api" + path, data=urllib.parse.urlencode(data).encode(),
                                 method=method, headers={"X-API-KEY": api_key()})
    with urllib.request.urlopen(req, timeout=900) as r:
        return r.status


def history(sub):
    """Latest Bazarr download record for this subtitle file: dict, or None."""
    if not os.path.exists(CFG["BAZARR_DB"]):
        return None
    c = sqlite3.connect(f"file:{CFG['BAZARR_DB']}?mode=ro", uri=True, timeout=30)
    try:
        r = c.execute("select 'series', sonarrSeriesId, sonarrEpisodeId, provider, subs_id, language "
                      "from table_history where subtitles_path=? and provider is not null and subs_id is not null "
                      "order by timestamp desc limit 1", (sub,)).fetchone()
        if not r:
            r = c.execute("select 'movie', null, radarrId, provider, subs_id, language from table_history_movie "
                          "where subtitles_path=? and provider is not null and subs_id is not null "
                          "order by timestamp desc limit 1", (sub,)).fetchone()
    finally:
        c.close()
    return dict(zip(("kind", "series", "id", "provider", "subs_id", "language"), r)) if r else None


def blacklist(h, sub):
    try:
        return _blacklist(h, sub)
    except urllib.error.HTTPError as e:
        if e.code != 500:
            raise
        # Bazarr doesn't have this file in its index (e.g. it was put back by hand): rescan, then retry
        if h["kind"] == "series":
            api("PATCH", "/series", {"seriesid": h["series"], "action": "scan-disk"})
        else:
            api("PATCH", "/movies", {"radarrid": h["id"], "action": "scan-disk"})
        time.sleep(10)
        return _blacklist(h, sub)


def _blacklist(h, sub):
    if h["kind"] == "series":
        return api("POST", "/episodes/blacklist", {
            "seriesid": h["series"], "episodeid": h["id"], "provider": h["provider"],
            "subs_id": h["subs_id"], "language": h["language"], "subtitles_path": sub})
    return api("POST", "/movies/blacklist", {
        "radarrid": h["id"], "provider": h["provider"], "subs_id": h["subs_id"],
        "language": h["language"], "subtitles_path": sub})


def lang_of(sub, video):
    tail = os.path.basename(sub)[len(os.path.splitext(os.path.basename(video))[0]):]
    return tail.strip(".").split(".")[0] or "?"   # base language: "en" for .en.srt and .en.hi.srt


def attention(sub, why):
    lines = open(ATTN, encoding="utf-8").read().splitlines() if os.path.exists(ATTN) else []
    lines = [x for x in lines if f"| {sub} |" not in x]
    lines.append(f"{datetime.date.today()} | {sub} | {why}")
    with open(ATTN, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def clear_attention(sub):
    if os.path.exists(ATTN):
        lines = [x for x in open(ATTN, encoding="utf-8").read().splitlines() if f"| {sub} |" not in x]
        with open(ATTN, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + ("\n" if lines else ""))


# ---------------------------------------------------------------- processing
def process(video, sub, source, c):
    if not (os.path.exists(video) and os.path.exists(sub)):
        return
    if not sub.lower().endswith(".srt") or ".forced." in sub.lower():
        return
    base = os.path.basename(video)
    subs = read_subs(sub)
    if len(subs) < CFG["MIN_CUES"]:
        log("skip-short", base, f"{len(subs)} cues")
        return
    audio = vad(video)
    w = windows(audio, subs)
    kind, off = verdict(w)
    detail = " ".join(f"{m:g}m:{lag:+.1f}" for m, lag, cf in w if cf >= CONF and abs(lag) > TOL)[:200]

    def done(result, msg=""):
        c.execute("insert or replace into checked values (?,?,?,?)",
                  (sub, os.stat(sub).st_mtime if os.path.exists(sub) else 0, result,
                   datetime.datetime.now().isoformat()))
        c.commit()
        log(result, base, msg)

    if kind == "ok":
        clear_attention(sub)
        return done("ok-noisy" if quality(w) < GOOD_FRAC else "ok", source)
    if kind == "unsure":
        return done("unsure", f"{source}: too little matched dialogue to judge")

    # The video's own text track is cut for this very video. A subtitle timed like it is as in sync as it gets,
    # even when the speech check disagrees (laugh tracks, music and crowd noise fool speech detection).
    lang = lang_of(sub, video)
    tracks = embedded_subs(video, lang)
    for index, track in tracks:
        if same_timing(subs, track, len(audio)):
            clear_attention(sub)
            return done("ok-embedded", f"{source}: same timing as the video's own subtitle track {index}")

    keep = f"{KEEP}/{hashlib.md5(sub.encode()).hexdigest()}-{int(time.time())}.srt"
    copy_file(sub, keep)
    if kind == "shift":
        new = shifted(subs, off)
        if in_sync(audio, new):
            write_subs(sub, new)
            clear_attention(sub)
            return done("fixed-shift", f"{source}: moved {off:+.2f}s")
    al = piecewise(audio, subs, w)
    if al is not None and in_sync(audio, al):
        write_subs(sub, al)
        clear_attention(sub)
        return done("fixed-align", f"{source}: aligned per segment")
    st = restretch(audio, subs, w)
    if st is not None:
        r, how, new = st
        write_subs(sub, new)
        clear_attention(sub)
        return done("fixed-stretch", f"{source}: stretched x{r:.5f}" + {"ok": "", "shift": " and moved",
                                                                         "align": " and aligned per segment"}[how])

    # Otherwise use the video's own track when it is (or can be made) in sync with the speech.
    new, how = from_embedded(audio, tracks)
    if new is not None:
        write_subs(sub, new)
        clear_attention(sub)
        return done("fixed-embedded", f"{source}: replaced with the video's own subtitle track ({how})")

    # Out of sync in a way that can't be repaired: try another subtitle, remembering the best one seen.
    q = quality(w)
    row = c.execute("select n, best_q, best_path from attempts where video=? and lang=?", (video, lang)).fetchone()
    n, best_q, best_path = row if row else (0, -1.0, None)
    if q > best_q:
        best_q, best_path = q, keep

    def restore_best():
        copy_file(best_path if best_path and os.path.exists(best_path) else keep, sub)

    h = history(sub)
    if h and n < MAX_TRIES:
        c.execute("insert or replace into attempts values (?,?,?,?,?)", (video, lang, n + 1, best_q, best_path))
        c.commit()
        log("replacing", base, f"{source}: try {n + 1}/{MAX_TRIES}, {h['provider']} sub is off ({detail})")
        t0 = time.time()
        try:
            blacklist(h, sub)
        except Exception as e:
            log("error", base, f"blacklist failed: {e}")
        # Bazarr runs the new search as a background job: wait for a new file to land.
        stem = glob.escape(os.path.splitext(video)[0])
        arrived = []
        for _ in range(max(1, CFG["REPLACE_WAIT"] // 5)):
            time.sleep(5)
            arrived = [p for p in glob.glob(f"{stem}.{lang}*.srt") if os.path.getmtime(p) >= t0 - 1]
            if arrived:
                break
        if not arrived:                      # nothing new arrived: put the best one back
            restore_best()
            attention(sub, "out of sync, no other subtitle found (best one kept)")
            return done("no-better", f"no other candidate; kept the best one ({best_q:.0%} in sync)")
        return done("replaced", "new subtitle queued for checking")
    if n:
        restore_best()
    why = "out of sync and can't be fixed" + (f" after {n} replacements" if n else " (not in Bazarr's history)")
    attention(sub, f"{why}; best kept is {max(q, best_q):.0%} in sync")
    return done("needs-attn", f"{source}: {why} ({detail})")


def trim(path, limit=MAX_TEXT_LOG):
    """Keep the newer half of a text log once it passes the limit."""
    try:
        if os.path.getsize(path) <= limit:
            return
        with open(path, "rb") as f:
            f.seek(-limit // 2, os.SEEK_END)
            tail = f.read()
        tail = tail[tail.find(b"\n") + 1:]
        with open(path, "r+b") as f:
            f.write(tail)
            f.truncate()
    except OSError:
        pass


def cleanup():
    now = time.time()
    for p in glob.glob(f"{VADDIR}/*.npy"):
        if now - os.path.getmtime(p) > CFG["VAD_CACHE_DAYS"] * 86400:
            os.remove(p)
    for p in glob.glob(f"{KEEP}/*.srt"):
        if now - os.path.getmtime(p) > CFG["KEEP_DAYS"] * 86400:
            os.remove(p)
    trim(LOG)
    trim(f"{HOME}/worker.out")


def next_job():
    jobs = sorted(glob.glob(f"{QUEUE}/*.json"))
    for j in jobs:
        if time.time() - os.path.getmtime(j) >= CFG["SETTLE_SECONDS"]:
            return j
    return jobs[0] if jobs else None


def sweep_items(c):
    seen = {r[0]: r[1] for r in c.execute("select sub, mtime from checked")}
    for root in sweep_roots():
        for dirpath, _, files in os.walk(root):
            vids = [f for f in files if f.lower().endswith(VIDEO_EXT)]
            for s in files:
                if not s.lower().endswith(".srt") or ".forced." in s.lower():
                    continue
                p = os.path.join(dirpath, s)
                if p in seen and abs(seen[p] - os.stat(p).st_mtime) < 1:
                    continue
                v = [x for x in vids if s.startswith(os.path.splitext(x)[0] + ".")]
                if v:
                    yield os.path.join(dirpath, v[0]), p


def work():
    import fcntl
    lock = open(f"{HOME}/worker.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return                               # another worker is already running
    os.nice(CFG["NICE"])
    c = db()
    cleanup()
    sweep = None
    while True:
        j = next_job()
        if j:
            wait = CFG["SETTLE_SECONDS"] - (time.time() - os.path.getmtime(j))
            if wait > 0:
                time.sleep(wait)
            try:
                with open(j) as f:
                    d = json.load(f)
                os.remove(j)
                process(d["video"], d["sub"], "download", c)
            except Exception:
                log("error", os.path.basename(j), traceback.format_exc().splitlines()[-1])
                if os.path.exists(j):
                    os.rename(j, j + ".failed")
            continue
        if not os.path.exists(SWEEP_FLAG):
            return
        if sweep is None:
            sweep = sweep_items(c)
        try:
            v, s = next(sweep)
        except StopIteration:
            log("sweep-done", "-", "whole library checked")
            os.remove(SWEEP_FLAG)
            return
        try:
            process(v, s, "sweep", c)
        except Exception:
            log("error", os.path.basename(v), traceback.format_exc().splitlines()[-1])
            c.execute("insert or replace into checked values (?,?,?,?)",
                      (s, os.stat(s).st_mtime if os.path.exists(s) else 0, "error",
                       datetime.datetime.now().isoformat()))
            c.commit()


def print_check(video, sub):
    audio = vad(video)
    subs = read_subs(sub)
    w = windows(audio, subs)
    kind, off = verdict(w)
    print(f"verdict: {kind}" + (f" {off:+.2f}s" if kind == "shift" else "")
          + (" (noise scatters some windows, the rest are in sync)" if kind == "ok" and quality(w) < GOOD_FRAC else "")
          + f"   ({quality(w):.0%} of confident windows in sync)")
    print("window start   speech lag   confidence")
    for m, lag, cf in w:
        flag = "" if cf >= CONF else "   (low confidence, ignored)"
        print(f"{m:9.1f} min   {lag:+8.2f} s   {cf:8.1f}{flag}")
    if kind in ("shift", "stepped"):
        tracks = embedded_subs(video, lang_of(sub, video))
        same = [i for i, tr in tracks if same_timing(subs, tr, len(audio))]
        if same:
            print(f"fix: none needed, same timing as the video's own subtitle track {same[0]}")
            return
        fix, _, how = repair(audio, subs, w)
        if fix is None:
            new, how = from_embedded(audio, tracks)
            fix = new is not None and "use the video's own subtitle"
        print("fix: " + (f"{fix} {how}".strip() if fix else "none (would be replaced)"))


def main(argv):
    cmd = argv[1] if len(argv) > 1 else ""
    if cmd in ("version", "--version"):
        print(__version__)
        return 0
    if cmd not in ("enqueue", "work", "check", "sweep", "status", "config"):
        print(__doc__)
        return 0 if cmd in ("", "help", "-h", "--help") else 2
    configure()
    if cmd == "enqueue":
        video, sub = argv[2], argv[3]
        name = f"{QUEUE}/{time.time():.3f}-{hashlib.md5(sub.encode()).hexdigest()[:8]}.json"
        with open(name, "w") as f:
            json.dump({"video": video, "sub": sub}, f)
    elif cmd == "work":
        work()
    elif cmd == "check":
        print_check(argv[2], argv[3])
    elif cmd == "sweep":
        if len(argv) > 2 and argv[2] == "off":
            if os.path.exists(SWEEP_FLAG):
                os.remove(SWEEP_FLAG)
            print("sweep off")
        else:
            if not sweep_roots():
                print("Set SUBGUARD_SWEEP_ROOTS (in subguard.conf or the environment) first.")
                return 1
            open(SWEEP_FLAG, "w").close()
            print("sweep on: the next 'subguard.py work' checks", ", ".join(sweep_roots()))
    elif cmd == "status":
        c = db()
        for r in c.execute("select result, count(*) from checked group by result order by 2 desc"):
            print(*r)
        print("queued:", len(glob.glob(f"{QUEUE}/*.json")), " sweep:", "on" if os.path.exists(SWEEP_FLAG) else "off")
    elif cmd == "config":
        for k, v in CFG.items():
            print(f"{k}={'(set)' if k == 'BAZARR_API_KEY' and v else v}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
