# subguard

**Checks every subtitle Bazarr downloads against what is actually said in the video, and fixes or replaces the ones that are out of sync.**

subguard runs as Bazarr's post-processing command. For each new subtitle it finds the speech in the video's audio and compares it with the subtitle's cues. It keeps a good subtitle and shifts or re-times a fixable one. A subtitle that can't be fixed is blacklisted in Bazarr, so Bazarr fetches the next candidate. It can also sweep the subtitles already in your library.

## The problem

Bazarr picks a subtitle by score, and the score barely cares which release the subtitle was made for. For an episode, matching the series, year, season and episode gives 330 of 360 points. The source (Blu-ray, HDTV, web) and the release group give only 22 more. So a subtitle made for a different cut of the episode passes easily.

Different cuts have different timing. A broadcast version has ad breaks; a Blu-ray has an extra scene; a PAL release runs 4% faster. A subtitle made for one of them is out of sync on the others, often by a different amount in each part of the video.

Bazarr's own sync (ffsubsync) can't fix that. It finds one best offset for the whole file. If the subtitle is 2 seconds late in the first act and 9 seconds late after the first ad break, no single offset is right. The result still looks "synced" to Bazarr, so nothing flags it, and you only notice halfway through the episode.

## What subguard does

1. **Detect speech.** It runs webrtc voice activity detection (through ffsubsync, which Bazarr already ships) on the audio. The result is cached for a few days.
2. **Compare in windows.** It cuts the video into 5-minute windows (every 2.5 minutes) and cross-correlates each window's speech with the subtitle cues. This gives an offset and a confidence per window. A single odd window between two agreeing neighbours (music, credits, a song) is ignored.
3. **Decide:**

| Result | Meaning | What subguard does |
|---|---|---|
| `ok` | 85% of confident windows are within 0.5 s | Nothing |
| `ok-noisy` | Fewer than 85% agree, but the windows near zero (within 0.8 s) cover every third of the video and the rest jump to random offsets, never holding one for 3 windows in a row | Nothing: a film score or crowd noise fooled those windows. A wrong cut or drift holds its offset, so it still counts as out of sync |
| `ok-embedded` | The speech check disagrees, but the subtitle has the same timing as the video's own text subtitle track | Nothing: it is as in sync as the video's own subtitles. Laugh tracks, music and crowd noise (sitcoms, panel and car shows) fool speech detection, so this is checked before any fix |
| `fixed-shift` | One constant offset | Moves every cue by that offset |
| `fixed-align` | The offset changes in steps (cuts, ad breaks) | Splits the subtitle into segments and moves each segment by its own offset, fine-tuned to 10 ms |
| `fixed-stretch` | The offset grows steadily: the subtitle was made for a copy that runs at another speed (PAL 25 fps vs film 23.976 fps, or a sped-up TV rerun) | Stretches the timing by the fitted speed ratio, then shifts or aligns it as above |
| `fixed-embedded` | Nothing above works, but the video has its own text subtitle track in that language | Copies that track (shifted, aligned or stretched if needed) into the subtitle file |
| `replacing` / `replaced` | A wrong cut or episode that can't be aligned | Blacklists the subtitle in Bazarr, which deletes it and searches for the next one; the new one is checked again when it arrives |
| `no-better` / `needs-attn` | No replacement found, or 4 tries used up | Puts back the best version it has seen, and lists the file in `needs-attention.txt` |
| `unsure` | Too little dialogue to judge (music, nature documentaries, wrong language) | Nothing |

Every fix is checked again before it is written: a shift, alignment or stretch is kept only if the result counts as `ok`. A stretch must also keep most windows confident and needs at most one cut per 6 minutes, so a subtitle for another episode can't be chopped into place (sitcoms with laugh tracks were the risk). Originals that subguard changes or removes are kept in `removed/` for 60 days.

On one library of about 15,000 subtitles (a full sweep plus three weeks of new downloads), 65% were already in sync. subguard fixed 12% in place (5% shifted, 7% aligned per segment) and replaced 2% with a better subtitle from Bazarr. For 7% nothing better was found, and 13% had too little dialogue to judge.

## Requirements

- Bazarr 1.x with its default SQLite database, on Linux. Tested with Bazarr 1.6 in the [hotio](https://hotio.dev/containers/bazarr/) and [linuxserver.io](https://docs.linuxserver.io/images/docker-bazarr/) containers.
- Python 3.8+, numpy, `srt`, `ffsubsync` (with `webrtcvad`) and ffmpeg. Bazarr's Docker images already have all of these, so there is nothing extra to install. subguard finds Bazarr's bundled `libs` folder by itself.
- With a PostgreSQL database, subguard still checks and fixes subtitles, but it can't look up Bazarr's history, so it can't blacklist and replace them (they go to `needs-attention.txt`).

## Install (Bazarr in Docker)

subguard runs inside Bazarr's container, because Bazarr runs the post-processing command there. Put it in Bazarr's config folder (the one mounted as `/config`).

1. **Copy the files.** On the host:

   ```sh
   git clone https://github.com/SamuelCGilbert/bazarr-subguard.git
   ./bazarr-subguard/install.sh /path/to/bazarr/config
   ```

   This copies `subguard.py`, `hook.sh` and a starter `subguard.conf` to `/path/to/bazarr/config/subguard/` and gives the folder to Bazarr's user. (Or copy the files there yourself.)

2. **Configure.** Edit `subguard/subguard.conf`. For the library sweep, set `SUBGUARD_SWEEP_ROOTS` to your media folders **as Bazarr sees them**, for example `/tv:/movies`. Everything else has working defaults; see [`subguard.conf.example`](subguard.conf.example).

3. **Turn on post-processing in Bazarr.** Settings → Subtitles → Post-Processing:
   - **Custom Post-Processing:** on
   - **Command:** `/config/subguard/hook.sh "{{episode}}" "{{subtitles}}"`
   - Leave both score thresholds off, so every download is checked.

   Bazarr's own sync (Settings → Subtitles → Audio Synchronization) can stay on. subguard then checks Bazarr's synced result.

4. **Consider a lower minimum score.** subguard needs other candidates to fall back on. With a minimum score of 90, the only subtitles that pass are often the ones for the wrong cut. A minimum of about 85 for series lets subtitles for the right release, which may have a weaker filename match, through as well. Wrong-episode subtitles usually stay below that.

5. **Check it works.** Download a subtitle manually in Bazarr, wait a minute, then:

   ```sh
   docker exec -u <bazarr-uid>:<gid> bazarr python3 /config/subguard/subguard.py status
   tail /path/to/bazarr/config/subguard/subguard.log
   ```

   Use the user Bazarr runs as (`PUID:PGID`, for example `99:100` on Unraid or `1000:1000`), so the files stay writable for Bazarr.

### Sweep the existing library

```sh
docker exec -u <uid>:<gid> bazarr python3 /config/subguard/subguard.py sweep on
```

The next time the worker runs, it works through every `.srt` under `SUBGUARD_SWEEP_ROOTS` that it hasn't checked yet, after any new downloads. It runs at low CPU priority, and each video takes about a minute (most of it is ffmpeg reading the audio). New downloads start the worker on their own. For the sweep, and to pick up anything left in the queue after a restart, run the worker from a cron job on the host, for example hourly:

```cron
41 * * * * docker exec -u 1000:1000 bazarr sh -c "setsid python3 /config/subguard/subguard.py work >>/config/subguard/worker.out 2>&1 </dev/null &"
```

Only one worker runs at a time, so it is safe to start it often. When the sweep is done, it turns itself off. Subtitles are checked again only if their file changes.

### Bazarr without Docker

Install the dependencies (`pip install numpy srt ffsubsync`, plus ffmpeg), put the files in a folder Bazarr's user can write to, and set `BAZARR_CONFIG_DIR` to Bazarr's data folder (the one with `config/config.yaml` and `db/bazarr.db`). Use the full path to `hook.sh` in the post-processing command.

## Commands

```text
subguard.py check <video> <subtitle>   print the analysis per window; changes nothing
subguard.py status                     counts by result, queue length, sweep on/off
subguard.py sweep on|off               turn the library sweep on or off
subguard.py work                       process the queue, then the sweep (hook.sh and cron start this)
subguard.py enqueue <video> <subtitle> queue a subtitle (hook.sh calls this)
subguard.py config                     print the settings in use
```

`check` is the quickest way to see why a subtitle feels off. Example output:

```text
verdict: stepped   (42% of confident windows in sync)
window start   speech lag   confidence
      0.0 min      +0.03 s       11.2
      2.5 min      +0.04 s        9.8
     12.5 min      +8.71 s        8.4
     ...
```

A positive lag means the speech comes after the subtitle. For a subtitle that is out of sync, the last line says which fix would work, for example `fix: stretch x1.04271 + align` (made for a 25 fps copy, then aligned per segment).

## Files

Everything lives in `SUBGUARD_HOME` (by default the folder of `subguard.py`):

| File | What it holds |
|---|---|
| `subguard.log` | One line per subtitle checked, with the result |
| `needs-attention.txt` | Subtitles that are still out of sync, with the best match kept |
| `state.db` | Which subtitles were checked, and the replacement attempts |
| `removed/` | Originals that were changed or replaced (kept 60 days) |
| `vad/` | Cached speech detection (kept 3 days) |
| `worker.out` | The worker's console output, for debugging |

## Settings

Set these in `subguard.conf` or as environment variables (the environment wins).

| Setting | Default | |
|---|---|---|
| `SUBGUARD_SWEEP_ROOTS` | (none) | Media folders for the sweep, separated by `:` or `,` |
| `BAZARR_URL` | `http://localhost:6767` | Add the URL base if you set one |
| `BAZARR_API_KEY` | from Bazarr's `config.yaml` | |
| `BAZARR_CONFIG_DIR` | `/config` | Bazarr's data folder |
| `BAZARR_DB` | `<BAZARR_CONFIG_DIR>/db/bazarr.db` | |
| `SUBGUARD_HOME` | folder of `subguard.py` | State and logs |
| `FFMPEG_PATH` | found on `PATH` | Folder that holds `ffmpeg` |
| `TOLERANCE` | `0.5` | Seconds a window may be off and still count as in sync |
| `GOOD_FRACTION` | `0.85` | Share of confident windows that must agree |
| `MAX_TRIES` | `4` | Replacements per video and language |
| `MIN_CUES` | `30` | Subtitles with fewer cues are skipped |
| `REPLACE_WAIT` | `90` | Seconds to wait for Bazarr's replacement |
| `KEEP_DAYS` / `VAD_CACHE_DAYS` | `60` / `3` | Retention |

## Limits

- Only `.srt` files are checked. Forced subtitles (`.forced.`) are skipped, because they have too few lines to judge.
- A subtitle that is right but has very little dialogue comes out `unsure`, and subguard leaves it alone.
- Speed differences up to 8% are stretched back. Only text tracks (SRT, ASS, mov_text, WebVTT) inside the video are used as a fallback; image subtitles (PGS, VobSub) would need OCR.
- OpenSubtitles.com allows 20 downloads a day on a free account. Replacements count, so a big sweep can hit the limit. Bazarr then pauses that provider for a few hours, and subguard keeps the best version it has.

## Development

The analysis tests use synthetic speech tracks and need only numpy and `srt`:

```sh
python -m unittest discover -s tests -v
```

Inside a Bazarr container they run as is: `docker exec -w /path/to/subguard bazarr python3 -m unittest discover -s tests`.

## License

subguard is free software under the [GNU General Public License v3.0](LICENSE).

It uses, but does not include: [ffsubsync](https://github.com/smacke/ffsubsync) (MIT), [py-webrtcvad](https://github.com/wiseman/py-webrtcvad) (MIT), [numpy](https://numpy.org/) (BSD-3-Clause), [srt](https://github.com/cdown/srt) (MIT), [PyYAML](https://pyyaml.org/) (MIT) and [FFmpeg](https://ffmpeg.org/) (LGPL/GPL, run as a separate program). It is built for [Bazarr](https://github.com/morpheus65535/bazarr) (GPL-3.0) and is not affiliated with it.
