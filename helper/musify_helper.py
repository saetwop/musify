"""Musify helper: turns a TikTok link into a full-length song for the Musify app.

Runs on the PC. The phone reaches it through `tailscale serve` (HTTPS, only your own devices).
Finished files wait here until the phone has saved them, then the phone deletes them.
Only a small recipe list (data/library.json) stays on the PC so cleared songs can be rebuilt.

    python musify_helper.py            start the helper
    python musify_helper.py --selftest run the offline self-checks
"""
import asyncio
import http.cookiejar
import json
import logging
import math
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import traceback
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import numpy as np

VERSION = "1.0.0"
HERE = Path(__file__).resolve().parent
DATA = HERE / "data"
JOBS = DATA / "jobs"
LIB_FILE = DATA / "library.json"
PORT = int(os.environ.get("MUSIFY_PORT", "8787"))
APP_URL = "https://saetwop.github.io/musify/"
ORIGINS = {"https://saetwop.github.io", "http://localhost:8765", "http://127.0.0.1:8765"}
UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 "
      "(KHTML, like Gecko) Version/18.0 Mobile/15E148 Safari/604.1")
FFMPEG = shutil.which("ffmpeg") or r"C:\ffmpeg\ffmpeg-master-latest-win64-gpl\bin\ffmpeg.exe"
SR = 44100          # render rate
ASR = 11025         # analysis rate
STEPS = ["Getting TikTok audio", "Identifying the song", "Finding the full song", "Matching the edit", "Ready"]
# Shazam only recognises audio within a few % of the real speed, so the clip is retried at these
# rates (slowed edits are far more common, so speeding up is tried first). Steps of 0.06 leave no gap.
RATES = [1.0, 1.06, 1.12, 1.18, 1.24, 0.94, 1.30, 0.88, 1.36, 0.82, 1.42, 0.76, 1.50, 1.60]
WETS = [0.0, 0.15, 0.3, 0.5, 0.75]
VERSION_WORDS = ("slowed", "sped up", "speed up", "reverb", "nightcore", "remix", "live", "cover",
                 "8d", "bass boosted", "hour", "loop", "instrumental", "karaoke", "lyrics video")
ID_RE = re.compile(r"^[A-Za-z0-9-]{8,64}$")
# Match scores (similarity of the clip to the same moment of a candidate song). Calibrated on real runs:
# exact BABY release 0.96, exact mashup upload 0.94, rebuilt slowed+reverb edit 0.88; the same beat with a
# different singer 0.71-0.72, a different mashup 0.48. Songs below REBUILD_MIN are not saved.
# Since scoring drops the worst quarter: It's You slowed (right, edited ending) 0.77 -> 0.93, Into You mashup
# upload (right) 0.79 -> 0.91, Into You official release with another singer (wrong) 0.26 -> 0.18.
EXACT_MIN = 0.90
REBUILD_MIN = 0.80
GENERIC_TAGS = {"fyp", "foryou", "foryoupage", "fy", "fypシ", "viral", "trending", "trend", "song", "songs", "music",
                "edit", "edits", "tiktok", "xyzbca", "abcxyz", "explore", "capcut", "lyrics", "audio", "sound",
                "sounds", "speedsongs", "slowedsongs", "tipografia", "typography"}
ORIGINAL_SOUND_PREFIXES = (
    "original sound", "som original", "son original", "sonido original", "originalton",
    "suono originale", "origineel geluid", "orijinal ses", "dźwięk oryginalny", "âm thanh gốc",
    "оригинальный звук", "suara asli", "オリジナル楽曲", "오리지널 사운드", "原声", "الصوت الأصلي", "เสียงต้นฉบับ",
)
# shazamio leaves its HTTP sessions for the garbage collector; hide that harmless noise
for name in ("asyncio", "aiohttp_retry", "aiohttp"):
    logging.getLogger(name).setLevel(logging.CRITICAL)


class Fail(Exception):
    """A job error with a message that is shown to the user as is."""


# ---------------------------------------------------------------- small utilities

def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def http_get(url, ua=UA, timeout=25):
    req = urllib.request.Request(url, headers={"User-Agent": ua, "Accept-Language": "en-US,en;q=0.9"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def run(cmd, data=None, timeout=600):
    """Run a command and return stdout bytes; raises with stderr's tail on failure."""
    p = subprocess.run(cmd, input=data, capture_output=True, timeout=timeout)
    if p.returncode != 0:
        err = p.stderr.decode("utf-8", "replace").strip().splitlines()[-3:]
        raise RuntimeError(" | ".join(err) or f"{Path(cmd[0]).name} failed")
    return p.stdout


def norm(s):
    s = re.sub(r"[\(\[].*?[\)\]]", " ", (s or "").lower())
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def clean_text(s):
    s = "".join(ch for ch in (s or "") if ch.isprintable() and not 0xFFF0 <= ord(ch) <= 0xFFFF)
    return re.sub(r"\s+", " ", s).strip()


def is_original_sound(title):
    t = clean_text(title).lower()
    return not t or any(t.startswith(p) for p in ORIGINAL_SOUND_PREFIXES)


def title_from_tiktok(info):
    """Best human title for a TikTok-only sound."""
    music_title = clean_text(info.get("musicTitle"))
    if not is_original_sound(music_title):
        return music_title
    desc = clean_text(re.sub(r"[#@]\S+", " ", info.get("desc") or ""))
    if desc:
        return desc[:60]
    words = info.get("suggested") or []
    return words[0].title() if words else "TikTok sound"


def version_tag(title):
    """'[Slowed]' or '(Sped Up)' style tags in a release title."""
    tags = re.findall(r"[\(\[]([^\)\]]+)[\)\]]", title or "")
    return " · ".join(t.strip() for t in tags if any(w in t.lower() for w in VERSION_WORDS))


def edit_from_skew(rate, timeskew, freqskew):
    """Speed S and pitch P of the clip relative to the matched track.
    Shazam reports the query as reference*(1+skew); the query was the clip played `rate` times faster."""
    return (1 + (timeskew or 0)) / rate, (1 + (freqskew or 0)) / rate


def speed_filter(S, P):
    """ffmpeg filter that turns the original into the edit: pitch by resampling, tempo fixed by atempo."""
    hq = "resampler=soxr:precision=28"  # ffmpeg's default resampler dulls the highs a little
    f = f"aresample={SR}:{hq},asetrate={SR * P:.3f},aresample={SR}:{hq}"
    if abs(S / P - 1) > 0.004:
        f += f",atempo={S / P:.5f}"
    return f


def reverb_label(w):
    if w <= 0:
        return ""
    return "light reverb" if w < 0.25 else "reverb" if w < 0.45 else "heavy reverb"


def recreated_label(S, P, wet):
    parts = ["Recreated"]
    if abs(S - 1) >= 0.01:
        parts.append(f"{S:.2f}×")
        if abs(P - 1) < 0.01:
            parts.append("pitch kept")
    elif abs(P - 1) >= 0.01:
        parts.append(f"pitch {12 * math.log2(P):+.1f}")
    if reverb_label(wet):
        parts.append(reverb_label(wet))
    return " · ".join(parts)


# ---------------------------------------------------------------- audio analysis

def load_audio(path, sr=ASR, channels=1, af=None):
    cmd = [FFMPEG, "-v", "error", "-i", str(path)]
    if af:
        cmd += ["-af", af]
    cmd += ["-ac", str(channels), "-ar", str(sr), "-f", "f32le", "-"]
    x = np.frombuffer(run(cmd), dtype=np.float32)
    return x.reshape(-1, channels).T.copy() if channels > 1 else x.copy()


def band_features(x, sr=ASR, n_fft=1024, hop=256, bands=32):
    """Log energy in log-spaced bands per frame: (bands, frames)."""
    if len(x) < n_fft:
        x = np.pad(x, (0, n_fft - len(x)))
    frames = 1 + (len(x) - n_fft) // hop
    idx = np.arange(n_fft)[None, :] + hop * np.arange(frames)[:, None]
    spec = np.abs(np.fft.rfft(x[idx] * np.hanning(n_fft), axis=1)) ** 2
    freqs = np.fft.rfftfreq(n_fft, 1 / sr)
    edges = np.geomspace(60, sr / 2, bands + 1)
    out = np.empty((bands, frames), dtype=np.float64)
    for b in range(bands):
        m = (freqs >= edges[b]) & (freqs < edges[b + 1])
        out[b] = spec[:, m].sum(1) if m.any() else 0
    return np.log1p(out * 1e3)


def onset_curve(feat):
    d = np.maximum(np.diff(feat, axis=1, prepend=feat[:, :1]), 0).sum(0)
    return d - d.mean()


def _align_features(fa, fb, b_fft=None, n_fft=None, sr=ASR, hop=256):
    """Frame index into `fb` where `fa` starts, and a confidence (peak over median)."""
    if fb.shape[1] < fa.shape[1]:
        return 0, 0.0
    a = onset_curve(fa)
    if b_fft is None:
        b = onset_curve(fb)
        n_fft = 1 << int(math.ceil(math.log2(len(a) + len(b))))
        b_fft = np.fft.rfft(b, n_fft)
    c = np.fft.irfft(b_fft * np.conj(np.fft.rfft(a, n_fft)), n_fft)[: fb.shape[1] - fa.shape[1] + 1]
    # a chorus repeats with the same beat, so the strongest beat match can be the wrong repeat:
    # of the best few beat matches (2 s apart), keep the one that sounds most like the clip
    peaks = []
    for k in np.argsort(c)[::-1][:8000]:
        if all(abs(k - p) > 2 * sr / hop for p in peaks):
            peaks.append(int(k))
            if len(peaks) == 50:
                break
    def rank_peak(k):
        sl = fb[:, k:k + fa.shape[1]]
        return similarity(fa, sl) + 0.25 * correlation(fa, sl)
    k = max(peaks, key=rank_peak)
    conf = float(c[k] / (np.median(np.abs(c)) + 1e-9))
    return k, conf


def align(clip, full, sr=ASR, hop=256):
    """Seconds into `full` where `clip` starts, and a confidence (peak over median)."""
    fa, fb = band_features(clip, sr), band_features(full, sr)
    k, conf = _align_features(fa, fb, sr=sr, hop=hop)
    return k * hop / sr, conf


def make_ir(sr, rt60=2.6, predelay=0.025, seconds=3.0, seed=7, channels=2):
    """Synthetic hall impulse response: darkened, exponentially decaying noise, unit energy."""
    rng = np.random.default_rng(seed)
    n = int(sr * seconds)
    ir = rng.standard_normal((channels, n)) * np.exp(-6.91 * np.arange(n) / sr / rt60)
    spec = np.fft.rfft(ir, axis=1)
    f = np.fft.rfftfreq(n, 1 / sr)
    ir = np.fft.irfft(spec / (1 + (f / 4500) ** 2), n, axis=1)
    ir = np.concatenate([np.zeros((channels, int(sr * predelay))), ir], axis=1)
    return ir / np.sqrt((ir ** 2).sum(1, keepdims=True))


def convolve(x, h, block=1 << 18):
    """Overlap-add FFT convolution of 1-D x with 1-D h, trimmed to len(x)."""
    n = 1 << int(math.ceil(math.log2(block + len(h) - 1)))
    H = np.fft.rfft(h, n)
    y = np.zeros(len(x) + n)
    for i in range(0, len(x), block):
        seg = x[i:i + block]
        y[i:i + n] += np.fft.irfft(np.fft.rfft(seg, n) * H, n)
    return y[: len(x)]


def correlation(a, b):
    a = (a - a.mean(1, keepdims=True)) / (a.std(1, keepdims=True) + 1e-9)
    b = (b - b.mean(1, keepdims=True)) / (b.std(1, keepdims=True) + 1e-9)
    return float((a * b).mean())


def similarity(fa, fb):
    """Scored in quarters, dropping the worst: an edit that cuts or fades the clip's last seconds
    shouldn't sink a version that matches everywhere else (a different singer is off in every quarter)."""
    m = min(fa.shape[1], fb.shape[1])
    q = m // 4
    if q < 40:  # under ~1 s a quarter: too short to split
        return correlation(fa[:, :m], fb[:, :m])
    parts = sorted(correlation(fa[:, i * q:(i + 1) * q], fb[:, i * q:(i + 1) * q]) for i in range(4))
    return float(np.mean(parts[1:]))


def matched_part(clip, segment, offset, sr=ASR, hop=256):
    """(start, end) seconds in the full song of the stretch that really sounds like the clip. Edits often open
    with a different section (Into You's first 10 s come from elsewhere), so the clip's start isn't it."""
    fc, fs = band_features(clip, sr), band_features(segment, sr)
    m = min(fc.shape[1], fs.shape[1])
    clip_len = len(clip) / sr
    w2 = int(2.0 * sr / hop)
    step = max(1, int(0.5 * sr / hop))
    if m < w2:
        return offset, offset + clip_len
    good = [correlation(fc[:, i:i + w2], fs[:, i:i + w2]) >= 0.70 for i in range(0, m - w2 + 1, step)]
    runs = [j for j in range(len(good) - 1) if good[j] and good[j + 1]]
    if not runs:
        return offset, offset + clip_len
    start_f = runs[0] * step
    end_f = min(m, (runs[-1] + 1) * step + w2)
    w1 = int(1.0 * sr / hop)
    fine = max(1, int(0.25 * sr / hop))
    while start_f - fine >= 0 and correlation(fc[:, start_f - fine:start_f - fine + w1], fs[:, start_f - fine:start_f - fine + w1]) >= 0.55:
        start_f -= fine
    while end_f + fine <= m and end_f + fine >= w1 and correlation(fc[:, end_f + fine - w1:end_f + fine], fs[:, end_f + fine - w1:end_f + fine]) >= 0.55:
        end_f += fine
    s0, s1 = start_f * hop / sr, end_f * hop / sr
    if s0 <= 1.0:
        s0 = 0.0
    if clip_len - s1 <= 1.0:
        s1 = clip_len
    return offset + s0, offset + s1


def estimate_reverb(clip, segment, sr=ASR):
    """Pick the wet level whose rendering of the aligned segment looks most like the clip."""
    ir = make_ir(sr, channels=1)[0]
    wet = convolve(segment, ir)
    target = band_features(clip, sr)
    scores = [similarity(target, band_features(segment + w * wet, sr)) for w in WETS]
    best = int(np.argmax(scores))
    return (WETS[best] if scores[best] - scores[0] > 0.01 else 0.0), scores


# ---------------------------------------------------------------- outside services

def find_item(o):
    if isinstance(o, dict):
        if isinstance(o.get("music"), dict) and "playUrl" in o["music"]:
            return o
        o = o.values()
    if isinstance(o, (list, type({}.values()))):
        for v in o:
            r = find_item(v)
            if r:
                return r
    return None


def resolve_tiktok(url):
    # one cookie session per post: TikTok's video links only work with the cookies its page sets
    session = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    session.addheaders = [("User-Agent", UA), ("Accept-Language", "en-US,en;q=0.9")]
    html = session.open(url, timeout=25).read().decode("utf-8", "replace")
    m = re.search(r'<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__"[^>]*>(.*?)</script>', html, re.S)
    item = find_item(json.loads(m.group(1))) if m else None
    if not item or not item["music"].get("playUrl"):
        raise Fail("TikTok didn't send this sound. The post may be private or removed.")
    music, video = item["music"], item.get("video") or {}
    videos = [video.get("playAddr"), video.get("downloadAddr")]
    videos += [((b.get("PlayAddr") or {}).get("UrlList") or [None])[0] for b in video.get("bitrateInfo") or []]
    return {
        "audio": music["playUrl"],
        "videos": [v for v in videos if v],
        "session": session,
        "desc": item.get("desc", ""),
        "musicTitle": music.get("title", ""),
        "musicAuthor": music.get("authorName", ""),
        "suggested": item.get("suggestedWords") or [],
        "creator": (item.get("author") or {}).get("uniqueId", ""),
        "videoId": str(item.get("id") or ""),
        "covers": [video.get("cover"), video.get("originCover"), music.get("coverLarge")],
    }


def download_clip(url, info, out):
    """The video's own soundtrack, exactly what plays in TikTok. A post's "sound" can be a different
    recording (a creator's layers or edits may exist only in the video), so it is only the last resort,
    for posts without a video such as photo slideshows."""
    video = out.with_name("video.mp4")

    def from_page():  # the video links in TikTok's page, fetched with that page's cookies
        for link in info["videos"]:
            try:
                video.write_bytes(info["session"].open(
                    urllib.request.Request(link, headers={"Referer": "https://www.tiktok.com/"}), timeout=60).read())
                return True
            except Exception as e:
                log("  video link failed:", e)
        return False

    def from_ytdlp():
        try:
            yt_dlp("-q", "-f", "best*[vcodec!=none][acodec!=none]/best", "-o", str(video), url, timeout=180)
            return video.exists()
        except Exception as e:
            log("  yt-dlp video failed:", str(e)[:120])
            return False

    for get in (from_page, from_ytdlp):
        if get():
            try:
                run([FFMPEG, "-v", "error", "-y", "-i", str(video), "-vn", "-c:a", "libmp3lame", "-q:a", "2", str(out)])
                if out.stat().st_size > 10_000:
                    video.unlink(missing_ok=True)
                    return
            except Exception as e:
                log("  no audio in the video:", e)
    video.unlink(missing_ok=True)
    log("  using the post's sound instead of the video's audio")
    out.write_bytes(http_get(info["audio"]))


def shazam(path):
    from shazamio import Shazam

    async def go():
        return await Shazam().recognize(str(path))
    try:
        return asyncio.run(go()) or {}
    except Exception as e:  # network hiccups count as "no match"
        log("shazam error:", e)
        return {}


def identify(clip, work, skip_keys=None, start_rate_idx=0):
    """Try the clip at several speeds until Shazam recognises it; if the opening fails (talking/silence), retry mid-clip."""
    def probe(path, start_idx=0):
        for idx in range(start_idx, len(RATES)):
            r = RATES[idx]
            src = path
            if r != 1.0:
                src = work / "probe.wav"
                run([FFMPEG, "-v", "error", "-y", "-i", str(path), "-af",
                     f"aresample={SR},asetrate={SR * r:.3f},aresample={SR}", str(src)])
            res = shazam(src)
            track = res.get("track")
            if track:
                key, tnorm = track.get("key"), norm(track.get("title"))
                if skip_keys and (key in skip_keys or (tnorm and tnorm in skip_keys)):
                    time.sleep(0.4)
                    continue
                m = (res.get("matches") or [{}])[0]
                S, P = edit_from_skew(r, m.get("timeskew"), m.get("frequencyskew"))
                log(f"  shazam: {track.get('subtitle')} - {track.get('title')} at x{r} -> S={S:.3f} P={P:.3f}")
                return {"track": track, "S": S, "P": P, "rateIdx": idx}
            time.sleep(0.4)
        return None

    hit = probe(clip, start_rate_idx)
    if hit or start_rate_idx > 0:
        return hit
    dur = len(load_audio(clip)) / ASR
    if dur > 20:
        mid = work / "mid.wav"
        run([FFMPEG, "-v", "error", "-y", "-ss", f"{dur * 0.4:.2f}", "-t", "14", "-i", str(clip), str(mid)])
        return probe(mid)
    return None


def first_url(o, prefix):
    if isinstance(o, str):
        return o if o.startswith(prefix) else None
    for v in (o.values() if isinstance(o, dict) else o if isinstance(o, list) else []):
        u = first_url(v, prefix)
        if u:
            return u
    return None


def itunes_duration(artist, title):
    try:
        q = urllib.parse.urlencode({"term": f"{artist} {title}", "entity": "song", "limit": 8})
        res = json.loads(http_get("https://itunes.apple.com/search?" + q, ua="Musify/1.0"))["results"]
    except Exception:
        return None
    want = norm(title)
    for r in res:
        if norm(r.get("trackName")) == want and want:
            return r.get("trackTimeMillis", 0) / 1000 or None
    return None


def yt_dlp(*args, timeout=600):
    return run([sys.executable, "-I", "-m", "yt_dlp", "--js-runtimes", "node", "--no-warnings", *args],
               timeout=timeout)


def youtube_candidates(artist, title):
    data = json.loads(yt_dlp("--flat-playlist", "-J", f"ytsearch10:{artist} - {title}", timeout=120))
    ref = itunes_duration(artist, title)
    want_title, want_artist = norm(title), norm(artist).split(" ")[0]
    own_tags = version_tag(title).lower()
    scored = []
    for e in data.get("entries") or []:
        d, name, chan = e.get("duration"), (e.get("title") or "").lower(), (e.get("channel") or "").lower()
        if not e.get("id") or not d or not 60 <= d <= 900:
            continue
        s = 0.0
        s += 3 if chan.endswith(" - topic") else 0
        s += 2 if want_title and want_title in norm(name) else 0
        s += 1 if want_artist and (want_artist in chan or want_artist in name) else 0
        s -= sum(4 for w in VERSION_WORDS if w in name and w not in own_tags)
        if ref:
            s -= min(abs(d - ref) / 4, 4)
        scored.append((s, e["id"], e.get("title"), d))
    scored.sort(reverse=True)
    return scored[:3]


def download_youtube(vid, work, fmt="bestaudio", name="src"):
    for f in work.glob(f"{name}.*"):
        f.unlink()
    yt_dlp("-q", "--no-playlist", "-f", fmt, "-o", str(work / f"{name}.%(ext)s"),
           f"https://www.youtube.com/watch?v={vid}")
    found = list(work.glob(f"{name}.*"))
    if not found:
        raise RuntimeError("download produced no file")
    return found[0]


def bandwidth(path):
    """Highest frequency (Hz) with real content, from 20 s mid-song: low-quality uploads stop near 11 kHz."""
    x = load_audio(path, SR, 1)
    x = x[len(x) // 3: len(x) // 3 + 20 * SR]
    spec = np.abs(np.fft.rfft(x * np.hanning(len(x)))) ** 2
    loud = np.where(10 * np.log10(spec / (spec.max() + 1e-20) + 1e-20) > -70)[0]
    return float(np.fft.rfftfreq(len(x), 1 / SR)[loud[-1]]) if len(loud) else 0.0


def names_from(ytitle):
    """{"title", "artist"} from an upload named "Artist - Song (Official Audio)", or {}."""
    parts = re.split(r"\s+[-–—]\s+", ytitle or "", maxsplit=1)
    if len(parts) < 2:
        return {}
    artist, song = parts
    song = re.sub(r"\s*[\(\[][^\)\]]*(audio|official|lyric|video|visuali[sz]er|hq|hd)[^\)\]]*[\)\]]", "", song, flags=re.I)
    return {"title": song.strip(), "artist": artist.strip()} if song.strip() and artist.strip() else {}


def search_queries(info, track, S):
    """YouTube searches for an upload of this exact edit or mashup, most specific first."""
    qs = []
    if track:
        edit = "slowed" if S < 0.97 else "sped up" if S > 1.03 else ""
        qs.append(" ".join(filter(None, [track.get("title"), track.get("subtitle"), edit])))
    music_title = clean_text(info.get("musicTitle"))
    if not is_original_sound(music_title):
        qs.append(music_title)  # creators often name their sound "song a x song b mashup"
    qs += [clean_text(s) for s in info.get("suggested") or []]  # TikTok's own search suggestion
    words = [w for w in re.findall(r"[^\s#@]+", re.sub(r"@\S+", " ", info.get("desc") or ""))
             if w.lower() not in GENERIC_TAGS]
    if words:
        qs.append(" ".join(words[:8]))
    seen, out = set(), []
    for q in qs:
        k = q.lower().strip()
        if len(k) >= 3 and k not in seen:
            seen.add(k)
            out.append(q.strip())
    return out[:4]


def remix_queries(track, S):
    """Fallback YouTube searches for remixes, opposite-speed edits, or mashups of the identified song."""
    if not track:
        return []
    title = track.get("title") or ""
    base = re.sub(r"\s*[\(\[][^\)\]]*[\)\]]", "", title).strip() or title
    artist = track.get("subtitle") or ""
    alt = "slowed" if S >= 0.97 else "sped up"
    qs = [
        f"{base} {artist} remix",
        *([f"{base} {artist} instrumental"] if "instrumental" in title.lower() else []),
        f"{base} {artist} tiktok remix",
        f"{base} {artist} {alt}",
        f"{base} {artist} mashup",
    ]
    seen, out = set(), []
    for q in qs:
        q = re.sub(r"\s+", " ", q).strip()
        k = q.lower()
        if len(k) >= 3 and k not in seen:
            seen.add(k)
            out.append(q)
    return out


def clip_match(clip_audio, full):
    """How closely `full` contains the clip as is: (similarity 0..1, offset seconds)."""
    if len(full) < len(clip_audio) + 10 * ASR:
        return 0.0, None
    off, conf = align(clip_audio, full)
    if conf < 4:
        return 0.0, None
    seg = full[int(off * ASR): int(off * ASR) + len(clip_audio)]
    return similarity(band_features(clip_audio), band_features(seg)), off


def respeed(x, S):
    """Play `x` S times faster (pitch moves with it, like a slowed/sped-up edit)."""
    return np.interp(np.arange(0, len(x) - 1, S), np.arange(len(x)), x)


def speed_scan(clip_audio, full):
    """The speed at which `full` best contains the clip: (similarity, S). Measured, not taken from Shazam,
    because Shazam often names a sibling recording (the instrumental, a song sampling the same beat)."""
    fb = band_features(full)
    b = onset_curve(fb)
    n_fft = 1 << int(math.ceil(math.log2(len(b) * 2)))
    b_fft = np.fft.rfft(b, n_fft)

    def probe(S):
        c = respeed(clip_audio, 1.0 / S)
        if len(full) < len(c) + 10 * ASR * S:
            return 0.0
        fa = band_features(c)
        k, conf = _align_features(fa, fb, b_fft, n_fft)
        if conf < 4:
            return 0.0
        # When S > 1 (1/S < 1), c's spectrum is low-passed at ASR/2/S, so ignore empty top bands during probe
        top = 32 if S <= 1.02 else max(16, int(32 * math.log((ASR / 2 / S) / 60) / math.log((ASR / 2) / 60)))
        return similarity(fa[:top], fb[:top, k:k + fa.shape[1]])

    best = (0.0, 1.0)
    for S in np.arange(0.50, 1.41, 0.015):
        best = max(best, (probe(float(S)), float(S)))
    for S in np.arange(best[1] - 0.012, best[1] + 0.013, 0.003):
        best = max(best, (probe(float(S)), float(S)))
    if best[0] < 0.55:
        return best
    exact = (0.0, best[1])
    for S in np.arange(best[1] - 0.003, best[1] + 0.0035, 0.001):
        exact = max(exact, (clip_match(clip_audio, respeed(full, float(S)))[0], float(S)))
    return exact


def reverb_score(clip_audio, full, S):
    """Re-score a strong dry speed_scan hit with reverb applied, so slowed+reverb edits aren't dropped."""
    sped = respeed(full, S)
    off, conf = align(clip_audio, sped)
    if conf < 4:
        return 0.0
    seg = sped[int(off * ASR): int(off * ASR) + len(clip_audio)]
    _, scores = estimate_reverb(clip_audio, seg)
    return max(scores)


def _check_uploads(queries, clip_audio, work, seen=None, limit=10):
    """Search YouTube for `queries` and return (exact_hit, best_respeed_near)."""
    clip_len = len(clip_audio) / ASR
    per_query = []
    for q in queries:
        try:
            data = json.loads(yt_dlp("--flat-playlist", "-J", f"ytsearch5:{q}", timeout=120))
        except Exception as e:
            log("  search failed:", q, e)
            continue
        per_query.append([e for e in data.get("entries") or []
                          if e.get("id") and e.get("duration") and clip_len + 15 <= e["duration"] <= 900])
    # take each search's results in turn, so one name (Shazam's guess) can't crowd out TikTok's suggestions
    if seen is None:
        seen = set()
    cands = []
    for rank in range(5):
        for results in per_query:
            if rank < len(results) and results[rank]["id"] not in seen:
                seen.add(results[rank]["id"])
                cands.append((results[rank]["id"], results[rank].get("title")))
    near = None
    for vid, title in cands[:limit]:
        try:
            f = download_youtube(vid, work, "worstaudio")  # small download, enough to compare
            audio = load_audio(f)
            f.unlink(missing_ok=True)
            sim, _ = clip_match(clip_audio, audio)
        except Exception as e:
            log("  check failed:", vid, e)
            continue
        log(f"  exact check {sim:.3f}  {title}")
        if sim >= EXACT_MIN:
            return (vid, title), near
        if not near or near[0] < 0.93:  # keep scanning until a clean studio-grade match is found
            rs, rS = speed_scan(clip_audio, audio)
            if 0.65 <= rs < REBUILD_MIN:
                rs = max(rs, reverb_score(clip_audio, audio, rS))
            log(f"  at {rS:.3f}x: {rs:.3f}")
            if rs >= REBUILD_MIN and (not near or rs > near[0]):
                near = (rs, vid, title, rS)
    return None, near


def find_exact_upload(info, track, S, clip_audio, work, seen=None):
    """A YouTube upload whose audio contains this clip unchanged (the edit or mashup itself), or None.
    Also returns the best upload that matches once re-sped: (similarity, id, title, S) or None."""
    return _check_uploads(search_queries(info, track, S), clip_audio, work, seen=seen)


def verify_source(src, track, work, score):
    """Shazam a slice of the download: it must be the same track at the same speed."""
    probe = work / "verify.wav"
    run([FFMPEG, "-v", "error", "-y", "-ss", "60", "-t", "20", "-i", str(src), str(probe)])
    res = shazam(probe)
    t, m = res.get("track"), (res.get("matches") or [{}])[0]
    if not t:
        return score >= 4  # Shazam missed the slice; trust a strong search hit (official channel, right length)
    same = t.get("key") == track.get("key") or norm(t.get("title")) == norm(track.get("title"))
    return same and abs(m.get("frequencyskew") or 0) < 0.02


# ---------------------------------------------------------------- the job

lock = threading.RLock()
work_q = queue.Queue()
library = {}


def save_library():
    with lock:
        tmp = LIB_FILE.with_suffix(".tmp")
        clean = {tid: {k: v for k, v in r.items() if not k.startswith("_")} for tid, r in library.items()}
        tmp.write_text(json.dumps(clean, indent=1), encoding="utf-8")
        tmp.replace(LIB_FILE)


def update(tid, **kw):
    with lock:
        if tid not in library:  # deleted in the app (or merged as a re-share) while its job ran
            return
        library[tid].update(kw, updatedAt=time.time())
        save_library()


def twins_of(tid, video_id):
    """Other songs from the same TikTok post: TikTok makes a new share link every time, so the phone can keep one."""
    with lock:
        return [r["id"] for r in library.values() if video_id and r["id"] != tid and r.get("videoId") == video_id]


def step(tid, i):
    update(tid, status="working", step=i, stepText=STEPS[i])


def render_full(src, S, P, wet, out, target_rms):
    """Original -> edit speed/pitch -> reverb mix -> loudness matched to the clip -> AAC."""
    x = load_audio(src, SR, 2, speed_filter(S, P))
    if wet > 0:
        ir = make_ir(SR)
        x = x + wet * np.stack([convolve(x[c], ir[c]) for c in range(2)])
    rms = float(np.sqrt((x ** 2).mean())) or 1.0
    x = (x * (target_rms / rms)).astype(np.float32)
    run([FFMPEG, "-v", "error", "-y", "-f", "f32le", "-ar", str(SR), "-ac", "2", "-i", "-",
         "-af", "alimiter=limit=0.95:level=false", "-c:a", "aac", "-b:a", "192k",  # 96k AAC was audibly lossy "-movflags", "+faststart",
         str(out)], data=x.T.tobytes())
    return x.shape[1] / SR


def save_cover(urls, out):
    """Save the first usable cover. TikTok video covers are often a black first frame, so skip dark ones."""
    raw = out.with_suffix(".src")
    cands = [u for u in urls if u]
    for url in cands:
        try:
            raw.write_bytes(http_get(url))
            gray = np.frombuffer(run([FFMPEG, "-v", "error", "-i", str(raw), "-vf", "scale=16:16",
                                      "-f", "rawvideo", "-pix_fmt", "gray", "-"]), dtype=np.uint8)
            if gray.mean() < 20 and url != cands[-1]:
                continue
            run([FFMPEG, "-v", "error", "-y", "-i", str(raw), "-vf",
                 "scale=480:480:force_original_aspect_ratio=increase,crop=480:480", "-q:v", "4", str(out)])
            break
        except Exception as e:
            log("  cover failed:", e)
    raw.unlink(missing_ok=True)


NOT_FOUND = "Couldn't find a full version of this sound, so only the TikTok clip is saved."


def sources(work, rec, info, clip_audio, seen_vids=None):
    """Candidate full songs, best bet first, searched only when the previous one didn't fit.
    Yields (file, kind, S, P, youtube id, youtube title)."""
    track, S, P = rec.get("_track"), rec["speed"], rec["pitch"]
    exact_release = bool(track) and abs(S - 1) < 0.01 and abs(P - 1) < 0.01

    near = []
    if seen_vids is None:
        seen_vids = set()

    def upload():
        hit, close = find_exact_upload(info, track, S, clip_audio, work, seen=seen_vids)
        near.append(close)
        if hit:
            yield download_youtube(hit[0], work), "upload", 1.0, 1.0, hit[0], hit[1]

    def best_respeed(close):
        if not close:
            return
        sim, vid, title, rS = close
        # the upload that matched may be a poor copy (sound cut off near 11 kHz, duller still once slowed):
        # try the song's official uploads too and keep the widest-sounding copy of the same recording
        names, best = names_from(title), None
        cands = [(vid, title)]
        if names:
            try:
                cands += [(c, t) for _, c, t, _ in youtube_candidates(names["artist"], names["title"]) if c != vid]
            except Exception as e:
                log("  search failed:", e)
        for i, (cid, ctitle) in enumerate(cands[:4]):
            try:
                f = download_youtube(cid, work, name=f"cand{i}")
                if i:
                    cand_audio = load_audio(f)
                    cs = clip_match(clip_audio, respeed(cand_audio, rS))[0]
                    if 0.65 <= cs < sim - 0.05:
                        cs = max(cs, reverb_score(clip_audio, cand_audio, rS))
                    if cs < sim - 0.05:
                        log(f"  not the same recording: {ctitle}")
                        continue
                bw = bandwidth(f)
            except Exception as e:
                log("  copy check failed:", cid, e)
                continue
            log(f"  {ctitle}: sound up to {bw:.0f} Hz")
            if not best or bw > best[0] + 500:
                best = (bw, f, cid, ctitle)
        if best:
            yield best[1], "respeed", rS, rS, best[2], best[3]

    def respeeded():  # an upload of the right song that fits once sped up or slowed down (speed measured)
        if near and near[0]:
            yield from best_respeed(near[0])

    def remixes():  # fallback: official/popular remixes, TikTok remixes, or opposite-speed edits
        qs = remix_queries(track, S)
        if not qs:
            return
        hit, close = _check_uploads(qs, clip_audio, work, seen=seen_vids)
        if hit:
            yield download_youtube(hit[0], work), "upload", 1.0, 1.0, hit[0], hit[1]
        elif close:
            yield from best_respeed(close)

    def original():
        for score, cid, ctitle, _ in youtube_candidates(track["subtitle"], track["title"]) if track else []:
            try:
                f = download_youtube(cid, work)
            except Exception as e:
                log("  youtube download failed:", e)
                continue
            if verify_source(f, track, work, score):
                yield f, ("release" if exact_release else "recreated"), S, P, cid, ctitle
                return
            log(f"  rejected {cid} ({ctitle})")

    # an unchanged release is the best source; otherwise an upload of the edit itself beats a rebuild
    yield from (original() if exact_release else upload())
    yield from (upload() if exact_release else original())
    yield from respeeded()
    yield from remixes()


def make_full(tid, work, rec, clip_audio, clip_rms, info, rebuild, seen_vids=None):
    """Write full.m4a for this clip. Returns metadata updates (a note instead when nothing fits)."""
    step(tid, 2)
    if rebuild:  # same source and settings as last time
        src = download_youtube(rec["youtubeId"], work)
        step(tid, 3)
        out = {"note": ""}
        if rec.get("partStart") is None:
            dry = load_audio(src, ASR, 1, speed_filter(rec["speed"], rec["pitch"]))
            offset, conf = align(clip_audio, dry)
            if conf >= 4:
                seg = dry[int(offset * ASR): int(offset * ASR) + len(clip_audio)]
                w = rec.get("reverb") or 0.0
                seg_m = seg + w * convolve(seg, make_ir(ASR, channels=1)[0]) if w > 0 else seg
                part = matched_part(clip_audio, seg_m, offset)
                out |= {"clipOffset": offset, "partStart": round(part[0], 2), "partEnd": round(part[1], 2)}
        duration = render_full(src, rec["speed"], rec["pitch"], rec.get("reverb") or 0.0, work / "full.m4a", clip_rms)
        src.unlink(missing_ok=True)
        out["fullDuration"] = round(duration, 2)
        if rec.get("closest"):  # the user asked for the closest version despite the failed sound check
            out |= {"kind": "recreated", "label": f"Closest version · {rec['speed']:.2f}×", "closest": False}
        return out

    rejected, closest = None, None
    for src, kind, S, P, vid, ytitle in sources(work, rec, info, clip_audio, seen_vids=seen_vids):
        step(tid, 3)
        dry = load_audio(src, ASR, 1, speed_filter(S, P))
        offset, conf = align(clip_audio, dry)
        wet, best, part = 0.0, 0.0, (offset, offset + len(clip_audio) / ASR)
        if conf >= 4:
            seg = dry[int(offset * ASR): int(offset * ASR) + len(clip_audio)]
            if kind == "upload":
                best = 1.0  # already proven by find_exact_upload; long extended mixes repeat sections, so a
                # second alignment can land on a near-copy of the chorus and score lower than the real match
            else:
                wet, scores = estimate_reverb(clip_audio, seg)
                best = max(scores)
            seg_m = seg + wet * convolve(seg, make_ir(ASR, channels=1)[0]) if wet > 0 else seg
            part = matched_part(clip_audio, seg_m, offset)
        log(f"  {kind} {ytitle}: clip at {offset:.1f}s, confidence {conf:.1f}, match {best:.3f}, reverb {wet}")
        if best < REBUILD_MIN and kind in ("release", "recreated"):
            # Shazam can match an unofficial sped/slowed DB entry and report the wrong skew
            orig_audio = load_audio(src)
            rs, rS = speed_scan(clip_audio, orig_audio)
            if 0.65 <= rs < REBUILD_MIN:
                rs = max(rs, reverb_score(clip_audio, orig_audio, rS))
            if rs >= REBUILD_MIN:
                S, P, kind = rS, rS, "recreated"
                dry = load_audio(src, ASR, 1, speed_filter(S, P))
                offset, conf = align(clip_audio, dry)
                if conf >= 4:
                    seg = dry[int(offset * ASR): int(offset * ASR) + len(clip_audio)]
                    wet, scores = estimate_reverb(clip_audio, seg)
                    best = max(scores)
                    seg_m = seg + wet * convolve(seg, make_ir(ASR, channels=1)[0]) if wet > 0 else seg
                    part = matched_part(clip_audio, seg_m, offset)
                log(f"  {kind} (speed-scan {S:.3f}x) {ytitle}: clip at {offset:.1f}s, confidence {conf:.1f}, match {best:.3f}, reverb {wet}")
            elif rs > best + 0.15:
                S, P = rS, rS
        if best < REBUILD_MIN:  # this song alone doesn't sound like the clip: a mashup, or heavy talking
            src.unlink(missing_ok=True)
            rejected = rejected or (rec.get("_track") or {}).get("title")
            if kind in ("release", "recreated") and not closest:  # Shazam-verified song: the user may still want it
                closest = {"youtubeId": vid, "youtubeTitle": ytitle, "speed": round(S, 4), "pitch": round(P, 4),
                           "reverb": wet, "closest": True}
            step(tid, 2)
            continue
        duration = render_full(src, S, P, wet, work / "full.m4a", clip_rms)
        src.unlink(missing_ok=True)
        names = {}
        if kind == "respeed":  # a different song than Shazam named: take its name from the upload
            names = names_from(ytitle)
            kind = "recreated"
        if kind == "release" and wet > 0:  # the release with reverb added on top
            kind = "recreated"
        if kind == "upload":
            label = "Full version from YouTube"
        elif kind == "release":
            tag = version_tag(rec["_track"]["title"])
            label = "Official release" + (f" · {tag}" if tag else "")
        else:
            label = recreated_label(S, P, wet)
        return {"kind": kind, "label": label, "youtubeId": vid, "youtubeTitle": ytitle, "reverb": wet,
                "speed": round(S, 4), "pitch": round(P, 4), "clipOffset": offset,
                "partStart": round(part[0], 2), "partEnd": round(part[1], 2), "fullDuration": round(duration, 2), "note": ""} | names
    if rejected and closest:
        return {"note": f"Shazam says this is {rejected}, but the clip sounds different from every version found "
                        f"(an altered or re-made copy, or a mashup). You can still make the closest version.", **closest}
    if rejected:
        return {"note": f"This clip mixes in other audio (like a mashup), and no upload of it was found on "
                        f"YouTube. {rejected} alone wouldn't match it, so only the TikTok clip is saved."}
    return {"note": NOT_FOUND}


def process(tid, mode):
    """mode: "clip" saves the TikTok sound only (automatic on share); "full" identifies the song and
    makes the full version (only when the user taps Find full song); "rebuild" remakes a full song from its recipe."""
    rec = library[tid]
    work = JOBS / tid
    work.mkdir(parents=True, exist_ok=True)
    try:
        step(tid, 0)
        info = resolve_tiktok(rec["tiktokUrl"])
        clip = work / "clip.mp3"
        if not clip.exists():
            download_clip(rec["tiktokUrl"], info, clip)
        clip_audio = load_audio(clip)
        clip_rms = float(np.sqrt((load_audio(clip, SR, 2) ** 2).mean())) or 0.1
        meta = {"clipDuration": round(len(clip_audio) / ASR, 2), "creator": info["creator"],
                "videoId": info["videoId"], "twins": twins_of(tid, info["videoId"])}
        tiktok_names = {"title": title_from_tiktok(info), "artist": clean_text(info["musicAuthor"]) or "@" + info["creator"]}

        if mode == "clip":
            if not rec.get("shazamKey"):
                save_cover(info["covers"], work / "cover.jpg")
            names = {} if rec.get("shazamKey") else tiktok_names
            update(tid, status="done", step=4, stepText=STEPS[4], kind=rec.get("kind") or "clip",
                   label=rec.get("label") or "TikTok clip", **(meta | names))
            return
        rebuild = mode == "rebuild" and bool(rec.get("youtubeId"))
        hit, seen_vids = None, set()
        if not rebuild:
            for k in ("youtubeId", "youtubeTitle", "reverb", "clipOffset", "partStart", "partEnd", "note", "closest"):  # fresh search
                rec.pop(k, None)
            step(tid, 1)
            hit = identify(clip, work)
            if hit:
                track = hit["track"]
                images = track.get("images") or {}
                save_cover([images.get("coverarthq") or images.get("coverart")] + info["covers"], work / "cover.jpg")
                meta.update(title=track.get("title"), artist=track.get("subtitle"), shazamKey=track.get("key"),
                            appleMusicUrl=first_url(track, "https://music.apple.com"), speed=round(hit["S"], 4),
                            pitch=round(hit["P"], 4), kind="clip", label="TikTok clip")
                rec["_track"] = track
            else:  # Shazam doesn't know it: an upload of the exact sound may still exist
                save_cover(info["covers"], work / "cover.jpg")
                meta.update(tiktok_names, speed=1.0, pitch=1.0, kind="clip", label="TikTok clip")
                rec["_track"] = None
            update(tid, **meta)
        extra = make_full(tid, work, rec, clip_audio, clip_rms, info, rebuild, seen_vids=seen_vids)
        if not rebuild and hit and not (work / "full.m4a").exists():
            tried_keys = set()
            for _ in range(5):
                t = hit["track"]
                tried_keys.update(k for k in (t.get("key"), norm(t.get("title"))) if k)
                if hit.get("rateIdx", len(RATES)) + 1 >= len(RATES):
                    break
                step(tid, 1)
                alt = identify(clip, work, skip_keys=tried_keys, start_rate_idx=hit["rateIdx"] + 1)
                if not alt:
                    break
                hit = alt
                track = hit["track"]
                rec["_track"] = track
                rec["speed"], rec["pitch"] = round(hit["S"], 4), round(hit["P"], 4)
                alt_extra = make_full(tid, work, rec, clip_audio, clip_rms, info, False, seen_vids=seen_vids)
                if (work / "full.m4a").exists():
                    images = track.get("images") or {}
                    save_cover([images.get("coverarthq") or images.get("coverart")] + info["covers"], work / "cover.jpg")
                    meta.update(title=track.get("title"), artist=track.get("subtitle"), shazamKey=track.get("key"),
                                appleMusicUrl=first_url(track, "https://music.apple.com"),
                                speed=rec["speed"], pitch=rec["pitch"])
                    extra = alt_extra
                    break
                if not extra.get("closest") and alt_extra.get("closest"):
                    extra = alt_extra
        rec.pop("_track", None)
        update(tid, status="done", step=4, stepText=STEPS[4], **(meta | extra))
    except Fail as e:
        rec.pop("_track", None)
        update(tid, status="failed", error=str(e))
    except Exception as e:
        rec.pop("_track", None)
        traceback.print_exc()
        update(tid, status="failed", error=f"Something went wrong on the PC: {e}")
    finally:
        for f in work.glob("*"):
            if f.name not in ("clip.mp3", "full.m4a", "cover.jpg"):
                f.unlink(missing_ok=True)
        r = library.get(tid) or {}
        log(f"done {tid}: {r.get('status', 'deleted')} {r.get('label', '')}")


def worker():
    for tid, rec in list(library.items()):  # songs saved before posts were tagged, so re-shares of them are spotted too
        if "videoId" not in rec and rec.get("tiktokUrl"):
            try:
                update(tid, videoId=resolve_tiktok(rec["tiktokUrl"])["videoId"])
            except Exception as e:
                log("  couldn't tag", tid, e)
    while True:
        tid, mode = work_q.get()
        if tid not in library:
            log("skipping", tid, "(deleted in the app)")
            continue
        log("working on", tid, f"({mode})")
        try:
            process(tid, mode)
        except Exception:  # one bad job must never stop the queue
            traceback.print_exc()


def files_of(tid):
    d = JOBS / tid
    return {k: (d / f).stat().st_size for k, f in (("clip", "clip.mp3"), ("full", "full.m4a"), ("cover", "cover.jpg"))
            if (d / f).exists()}


def public(rec):
    return {k: v for k, v in rec.items() if not k.startswith("_")} | {"files": files_of(rec["id"])}


# ---------------------------------------------------------------- HTTP API

FILES = {"clip": ("clip.mp3", "audio/mpeg"), "full": ("full.m4a", "audio/mp4"), "cover": ("cover.jpg", "image/jpeg")}


class Api(BaseHTTPRequestHandler):
    server_version = "MusifyHelper/" + VERSION

    def log_message(self, *a):
        pass

    def cors(self):
        origin = self.headers.get("Origin")
        if origin in ORIGINS:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")

    def send(self, code, body=b"", ctype="application/json"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        self.send_response(code)
        self.cors()
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def parts(self):
        return [p for p in urllib.parse.urlparse(self.path).path.split("/") if p]

    def do_OPTIONS(self):
        self.send_response(204)
        self.cors()
        self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Max-Age", "600")
        if self.headers.get("Access-Control-Request-Private-Network"):
            self.send_header("Access-Control-Allow-Private-Network", "true")
        self.end_headers()

    def do_GET(self):
        p = self.parts()
        if p == ["api", "health"]:
            return self.send(200, {"ok": True, "name": "Musify helper", "version": VERSION})
        if p == ["api", "jobs"]:
            with lock:
                return self.send(200, {"jobs": [public(r) for r in library.values()]})
        if len(p) == 4 and p[:2] == ["api", "jobs"] and ID_RE.match(p[2]) and p[3] in FILES:
            name, ctype = FILES[p[3]]
            f = JOBS / p[2] / name
            return self.send(200, f.read_bytes(), ctype) if f.exists() else self.send(404, {"error": "not here"})
        self.send(404, {"error": "unknown route"})

    def do_POST(self):
        p = self.parts()
        n = int(self.headers.get("Content-Length") or 0)
        if p != ["api", "jobs"] or not 0 < n <= 4096:
            return self.send(404 if p != ["api", "jobs"] else 400, {"error": "bad request"})
        try:
            body = json.loads(self.rfile.read(n))
        except ValueError:
            return self.send(400, {"error": "bad json"})
        tid, url, mode = str(body.get("id", "")), str(body.get("tiktokUrl", "")), str(body.get("mode", "clip"))
        host = urllib.parse.urlparse(url).hostname or ""
        if not ID_RE.match(tid) or not url.startswith("https://") or not (host == "tiktok.com" or host.endswith(".tiktok.com")):
            return self.send(400, {"error": "needs an id and a tiktok.com link"})
        if mode not in ("clip", "full", "rebuild"):
            return self.send(400, {"error": "mode must be clip, full or rebuild"})
        with lock:
            rec = library.get(tid)
            if rec and rec.get("status") in ("queued", "working"):
                return self.send(200, public(rec))
            if not rec:
                rec = library[tid] = {"id": tid, "tiktokUrl": url, "addedAt": time.time()}
            rec.update(status="queued", step=0, stepText="Waiting for the PC", error="", mode=mode)
            save_library()
            work_q.put((tid, mode))
            return self.send(202, public(rec))

    def do_DELETE(self):
        p = self.parts()
        if len(p) < 3 or p[:2] not in (["api", "jobs"], ["api", "library"]) or not ID_RE.match(p[2]):
            return self.send(404, {"error": "unknown route"})
        tid = p[2]
        if p[1] == "jobs" and p[3:] == ["files"]:  # the phone saved them: free the PC
            shutil.rmtree(JOBS / tid, ignore_errors=True)
            return self.send(200, {"ok": True})
        if p[1] == "library" and len(p) == 3:  # song deleted in the app
            with lock:
                library.pop(tid, None)
                save_library()
            shutil.rmtree(JOBS / tid, ignore_errors=True)
            return self.send(200, {"ok": True})
        self.send(404, {"error": "unknown route"})


def tailscale_url():
    exe = shutil.which("tailscale") or r"C:\Program Files\Tailscale\tailscale.exe"
    try:
        st = json.loads(subprocess.run([exe, "status", "--json"], capture_output=True, timeout=5).stdout)
        name = (st.get("Self") or {}).get("DNSName", "").rstrip(".")
        return f"https://{name}" if name else None
    except Exception:
        return None


def main():
    JOBS.mkdir(parents=True, exist_ok=True)
    if LIB_FILE.exists():
        library.update(json.loads(LIB_FILE.read_text(encoding="utf-8")))
    for tid, rec in library.items():  # finish jobs interrupted by a restart
        if rec.get("status") in ("queued", "working"):
            work_q.put((tid, rec.get("mode", "clip")))
    threading.Thread(target=worker, daemon=True).start()
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Api)
    log(f"Musify helper {VERSION} listening on http://127.0.0.1:{PORT}")
    url = tailscale_url()
    if url:
        log("Phone address:", url)
        log("Pair your phone by opening:", APP_URL + "#pc=" + urllib.parse.quote(url, safe=""))
    else:
        log("Tailscale isn't signed in yet, so your phone can't reach this PC.")
    server.serve_forever()


# ---------------------------------------------------------------- self-checks

def selftest():
    assert norm("BABY (feat. CAMO & JEY) [Slowed]") == "baby"
    assert version_tag("BABY (feat. CAMO & JEY) [Slowed]") == "Slowed"
    assert title_from_tiktok({"desc": "BABY #camo #fyp", "musicTitle": "original sound"}) == "BABY"
    # calibrated on a real clip: 1.03x faster read +0.030, and the 1.15x probe matched the original at +0.022
    S, P = edit_from_skew(1.15, 0.022173405, 0.02223301)
    assert abs(S - 0.8889) < 0.001 and abs(P - 0.8889) < 0.001
    assert speed_filter(0.9, 0.9).count("atempo") == 0 and "atempo=0.90000" in speed_filter(0.9, 1.0)
    assert recreated_label(0.889, 0.889, 0.3) == "Recreated · 0.89× · reverb"
    qs = search_queries({"desc": "BABY #camo #fyp", "musicTitle": "original sound", "suggested": ["baby camo jey"]},
                        {"title": "BABY (feat. CAMO & JEY)", "subtitle": "DJ ROOTS"}, 0.89)
    assert qs == ["BABY (feat. CAMO & JEY) DJ ROOTS slowed", "baby camo jey", "BABY camo"], qs
    rng = np.random.default_rng(1)
    beats = np.zeros(ASR * 40)
    for t in rng.uniform(0, 39.5, 120):  # random clicks so the alignment has one right answer
        i = int(t * ASR)
        beats[i:i + 400] += rng.standard_normal(400) * np.exp(-np.arange(400) / 80)
    music = beats + 0.01 * rng.standard_normal(len(beats))
    clip = music[int(12.5 * ASR): int(27.5 * ASR)]
    off, conf = align(clip, music)
    assert abs(off - 12.5) < 0.05 and conf > 4, (off, conf)
    ir = make_ir(ASR, channels=1)[0]
    wet_clip = clip + 0.5 * convolve(clip, ir)
    w, _ = estimate_reverb(wet_clip, clip)
    assert w in (0.3, 0.5, 0.75), w
    w0, _ = estimate_reverb(clip, clip)
    assert w0 == 0.0, w0
    sim, off = clip_match(clip, music)
    assert sim > EXACT_MIN and abs(off - 12.5) < 0.05, (sim, off)
    rng2, other = np.random.default_rng(2), np.zeros(ASR * 40)  # same kind of sound, different "song"
    for t in rng2.uniform(0, 39.5, 120):
        i = int(t * ASR)
        other[i:i + 400] += rng2.standard_normal(400) * np.exp(-np.arange(400) / 80)
    assert clip_match(clip, other)[0] < REBUILD_MIN
    library.update({"a": {"id": "a", "videoId": "7"}, "b": {"id": "b", "videoId": "8"}})
    assert twins_of("new", "7") == ["a"] and twins_of("a", "7") == [] and twins_of("new", "") == []
    s0, s1 = matched_part(np.concatenate([other[:5 * ASR], clip[5 * ASR:]]), clip, 12.5)
    assert 16.8 <= s0 <= 18.2 and abs(s1 - 27.5) < 0.6, (s0, s1)  # first 5 s don't match: the part starts later
    faded = clip.copy()
    faded[:int(0.4 * ASR)] = 0
    f0, f1 = matched_part(faded, clip, 12.5)
    assert abs(f0 - 12.5) < 0.1 and abs(f1 - 27.5) < 0.1, (f0, f1)
    chorus = music[int(10 * ASR): int(22 * ASR)]
    c_out = music[int(22 * ASR): int(25 * ASR)]
    rep_full = np.concatenate([chorus, other[:8 * ASR], chorus, c_out, other[8 * ASR:15 * ASR]])
    rep_off, rep_conf = align(np.concatenate([chorus, c_out]), rep_full)
    assert abs(rep_off - 20.0) < 0.1 and rep_conf > 4, (rep_off, rep_conf)
    sped = respeed(music, 0.9)
    assert abs(len(sped) - len(music) / 0.9) < 2
    rs, rS = speed_scan(clip, respeed(music, 1 / 1.1))  # the song slowed down: the clip is it at 1.1x
    assert rs > REBUILD_MIN and abs(rS - 1.1) < 0.01, (rs, rS)
    library.pop("gone", None)
    update("gone", status="done")  # a song deleted mid-job is ignored, not a crash
    assert "gone" not in library
    assert names_from("Heidi Montag - I'll Do It (Official Audio)") == {"title": "I'll Do It", "artist": "Heidi Montag"}
    assert names_from("Tory Lanez — Say It (Shlohmo Remix)") == {"title": "Say It (Shlohmo Remix)", "artist": "Tory Lanez"}
    assert is_original_sound("original sound") and is_original_sound("som original - driel") and is_original_sound("Originalton")
    assert not is_original_sound("Love Potions X Mine")
    assert title_from_tiktok({"desc": "shawty #fyp", "musicTitle": "som original"}) == "shawty"
    assert search_queries({"desc": "shawty #fyp", "musicTitle": "som original", "suggested": ["say it shlohmo"]},
                          {"title": "Say It", "subtitle": "Tory Lanez"}, 1.03) == [
        "Say It Tory Lanez", "say it shlohmo", "shawty"
    ]
    assert remix_queries({"title": "Say It", "subtitle": "Tory Lanez"}, 1.03) == [
        "Say It Tory Lanez remix", "Say It Tory Lanez tiktok remix", "Say It Tory Lanez slowed", "Say It Tory Lanez mashup"
    ]
    assert remix_queries({"title": "so bitter (instrumental)", "subtitle": "Stxlkin"}, 1.0) == [
        "so bitter Stxlkin remix", "so bitter Stxlkin instrumental", "so bitter Stxlkin tiktok remix", "so bitter Stxlkin slowed", "so bitter Stxlkin mashup"
    ]
    assert remix_queries({"title": "It's You (Slowed Down)", "subtitle": "Ali Gatie"}, 0.88) == [
        "It's You Ali Gatie remix", "It's You Ali Gatie tiktok remix", "It's You Ali Gatie sped up", "It's You Ali Gatie mashup"
    ]
    rs_slow, rS_slow = speed_scan(respeed(music, 0.89)[int(8 * ASR): int(23 * ASR)], music)
    assert rs_slow > REBUILD_MIN and abs(rS_slow - 0.89) < 0.002, (rs_slow, rS_slow)
    rs_fast, rS_fast = speed_scan(respeed(music, 1.15)[int(8 * ASR): int(23 * ASR)], music)
    assert rs_fast > REBUILD_MIN and abs(rS_fast - 1.15) < 0.002, (rs_fast, rS_fast)
    rs_ultra, rS_ultra = speed_scan(respeed(music, 0.67)[int(10 * ASR): int(25 * ASR)], music)
    assert rs_ultra > REBUILD_MIN and abs(rS_ultra - 0.67) < 0.002, (rs_ultra, rS_ultra)
    rs_hyper, rS_hyper = speed_scan(respeed(music, 0.58)[int(10 * ASR): int(25 * ASR)], music)
    assert rs_hyper > REBUILD_MIN and abs(rS_hyper - 0.58) < 0.002, (rs_hyper, rS_hyper)
    wet_slow = respeed(music, 0.85)[int(8 * ASR): int(23 * ASR)]
    wet_slow = wet_slow + 0.75 * convolve(wet_slow, ir)
    assert reverb_score(wet_slow, music, 0.85) > REBUILD_MIN
    assert reverb_score(wet_slow, other, 0.85) < REBUILD_MIN
    assert speed_scan(clip, other)[0] < REBUILD_MIN
    print("selftest ok")


if __name__ == "__main__":
    selftest() if "--selftest" in sys.argv else main()
