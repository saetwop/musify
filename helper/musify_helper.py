"""Musify helper: turns a TikTok link into a full-length song for the Musify app.

Runs on the PC. The phone reaches it through `tailscale serve` (HTTPS, only your own devices).
Finished files wait here until the phone has saved them, then the phone deletes them.
Only a small recipe list (data/library.json) stays on the PC so cleared songs can be rebuilt.

    python musify_helper.py            start the helper
    python musify_helper.py --stop     cancel the currently checked song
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
                 "8d", "bass boosted", "hour", "loop", "instrumental", "karaoke", "lyrics video",
                 "clean", "radio edit", "censored")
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
QUERY_STOP = {"slowed", "sped", "speed", "reverb", "reverbed", "remix", "tiktok", "mashup", "edit", "audio",
              "official", "lyric", "lyrics", "video", "song", "songs", "music", "version", "full", "the", "and",
              "for", "you", "with", "feat", "from", "instrumental", "nightcore", "ultra", "super", "bass",
              "boosted", "hq", "hd"}
# shazamio leaves its HTTP sessions for the garbage collector; hide that harmless noise
for name in ("asyncio", "aiohttp_retry", "aiohttp"):
    logging.getLogger(name).setLevel(logging.CRITICAL)


class Fail(Exception):
    """A job error with a message that is shown to the user as is."""


class Cancelled(Exception):
    """Raised when the user cancels the currently checked song."""


lock = threading.RLock()
work_q = queue.Queue()
library = {}
cancel_event = threading.Event()
current_tid = None
active_proc = None


def check_cancel():
    if cancel_event.is_set():
        raise Cancelled()


def cancel_job(tid=None):
    """Abort the currently running job (or a specific job if `tid` is given). Returns cancelled tid or None."""
    with lock:
        if not current_tid or (tid and current_tid != tid):
            return None
        target = current_tid
        cancel_event.set()
        proc = active_proc
    if proc is not None:
        try:
            proc.kill()
        except OSError:
            pass
    return target


# ---------------------------------------------------------------- small utilities

def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def http_get(url, ua=UA, timeout=25):
    req = urllib.request.Request(url, headers={"User-Agent": ua, "Accept-Language": "en-US,en;q=0.9"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def run(cmd, data=None, timeout=600):
    """Run a command and return stdout bytes; raises Cancelled if aborted or RuntimeError on failure."""
    global active_proc
    check_cancel()
    p = subprocess.Popen(cmd, stdin=subprocess.PIPE if data is not None else None,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    with lock:
        active_proc = p
        if cancel_event.is_set():
            p.kill()
    try:
        out, err_bytes = p.communicate(input=data, timeout=timeout)
    except subprocess.TimeoutExpired:
        p.kill()
        p.communicate()
        raise
    finally:
        with lock:
            if active_proc is p:
                active_proc = None
    check_cancel()
    if p.returncode != 0:
        err = err_bytes.decode("utf-8", "replace").strip().splitlines()[-3:]
        raise RuntimeError(" | ".join(err) or f"{Path(cmd[0]).name} failed")
    return out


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


def recreated_label(S, P, wet, matched_filter=False):
    parts = ["Recreated"]
    if abs(S - 1) >= 0.01:
        parts.append(f"{S:.2f}×")
        if abs(P - 1) < 0.01:
            parts.append("pitch kept")
    elif abs(P - 1) >= 0.01:
        parts.append(f"pitch {12 * math.log2(P):+.1f}")
    if matched_filter:
        parts.append("matched reverb" if wet > 0 else "matched filter")
    elif reverb_label(wet):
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


def fine_lag(ref_m, tgt_m, approx_idx, sr=SR, win_s=1.0, search_ms=80):
    """Exact sample index in `tgt_m` matching `ref_m[:win]` near `approx_idx`, and normalized waveform corr."""
    w = int(win_s * sr)
    if len(ref_m) < w or w <= 0:
        return max(0, min(len(tgt_m), approx_idx)), 0.0
    r = ref_m[:w]
    rad = int(search_ms / 1000 * sr)
    lo = max(0, approx_idx - rad)
    hi = min(len(tgt_m), approx_idx + w + rad)
    t = tgt_m[lo:hi]
    if len(t) < w:
        return max(0, min(len(tgt_m), approx_idx)), 0.0
    n = 1 << int(math.ceil(math.log2(len(t) + w)))
    cc = np.fft.irfft(np.fft.rfft(t, n) * np.conj(np.fft.rfft(r, n)), n)[: len(t) - w + 1]
    t2 = np.concatenate([[0.0], np.cumsum(t.astype(np.float64) ** 2)])
    en = np.sqrt(np.maximum(t2[w:] - t2[:-w], 1e-12)) * (float(np.linalg.norm(r)) + 1e-12)
    norm_cc = cc / en
    best_k = int(np.argmax(norm_cc))
    return lo + best_k, float(norm_cc[best_k])


def stitch_transition(clip_st, a_st, b_st, off_a, off_b, t_in, t_out, sr=SR, xf_s=0.6):
    """Stitch full Song A -> exact TikTok clip transition -> full Song B with sample-locked seams."""
    xf = max(1, int(xf_s * sr))
    c_in = max(0, min(clip_st.shape[1] - xf - 1, int(t_in * sr)))
    c_out = max(c_in + xf + 1, min(clip_st.shape[1] - xf, int(t_out * sr)))
    idx_a, wc_a = fine_lag(clip_st.mean(0)[c_in:], a_st.mean(0), int((off_a + t_in) * sr), sr=sr)
    idx_b, wc_b = fine_lag(clip_st.mean(0)[c_out:], b_st.mean(0), int((off_b + t_out) * sr), sr=sr)
    idx_a = max(0, min(a_st.shape[1] - xf, idx_a))
    idx_b = max(0, min(b_st.shape[1] - xf, idx_b))
    rms_c_in = float(np.sqrt((clip_st[:, c_in:c_in + xf] ** 2).mean())) or 1.0
    rms_a_in = float(np.sqrt((a_st[:, idx_a:idx_a + xf] ** 2).mean())) or 1.0
    rms_c_out = float(np.sqrt((clip_st[:, c_out:c_out + xf] ** 2).mean())) or 1.0
    rms_b_out = float(np.sqrt((b_st[:, idx_b:idx_b + xf] ** 2).mean())) or 1.0
    gain_a = max(0.25, min(4.0, rms_c_in / rms_a_in))
    gain_b = max(0.25, min(4.0, rms_c_out / rms_b_out))
    a_s, b_s = a_st * gain_a, b_st * gain_b
    t_ramp = np.linspace(0.0, 1.0, xf, dtype=np.float32)[None, :]
    w_in = t_ramp if wc_a > 0.35 else np.sin(0.5 * math.pi * t_ramp)
    w_in_inv = (1.0 - t_ramp) if wc_a > 0.35 else np.cos(0.5 * math.pi * t_ramp)
    w_out = t_ramp if wc_b > 0.35 else np.sin(0.5 * math.pi * t_ramp)
    w_out_inv = (1.0 - t_ramp) if wc_b > 0.35 else np.cos(0.5 * math.pi * t_ramp)
    seam1 = a_s[:, idx_a:idx_a + xf] * w_in_inv + clip_st[:, c_in:c_in + xf] * w_in
    seam2 = clip_st[:, c_out:c_out + xf] * w_out_inv + b_s[:, idx_b:idx_b + xf] * w_out
    full = np.concatenate([a_s[:, :idx_a], seam1, clip_st[:, c_in + xf:c_out], seam2, b_s[:, idx_b + xf:]], axis=1)
    return full.astype(np.float32), idx_a / sr - c_in / sr, wc_a, wc_b


def ir_reverb_metrics(clip, segment, sr=ASR):
    """Causal deconvolved IR ratio, wet estimate, and high-shelf spectral tilt (dB) vs dry segment."""
    if len(clip) >= 5 * sr and len(segment) >= 5 * sr:
        idx, wc = fine_lag(clip[2 * sr: 5 * sr], segment, 2 * sr, sr=sr, win_s=3.0, search_ms=150)
        shift = idx - 2 * sr
    else:
        shift, wc = 0, 0.0
    c, d = (clip[:len(segment) - shift], segment[shift:]) if shift >= 0 else (clip[-shift:], segment[:len(clip) + shift])
    N = min(len(c), len(d))
    if N < 4 * sr:
        return 1.0, 0.0, 0.0, wc
    c, d = c[:N] - c[:N].mean(), d[:N] - d[:N].mean()
    n_fft = 1 << int(math.ceil(math.log2(N * 2)))
    C, D = np.fft.rfft(c, n_fft), np.fft.rfft(d, n_fft)
    reg = 0.02 * float(np.mean(np.abs(D) ** 2))
    h = np.fft.irfft((C * np.conj(D)) / (np.abs(D) ** 2 + reg), n_fft)
    lo, hi = int(0.015 * sr), int(0.600 * sr)
    pos_e = float(np.sum(h[lo:hi] ** 2))
    neg_e = float(np.sum(h[-hi:-lo] ** 2)) + 1e-12
    dir_e = float(np.sum(h[:lo] ** 2) + np.sum(h[-lo:] ** 2)) + 1e-12
    causal_ratio = pos_e / neg_e
    wet_est = float(np.sqrt(max(0.0, pos_e - neg_e) / dir_e))
    freqs = np.fft.rfftfreq(n_fft, 1.0 / sr)
    m_lo, m_hi = (freqs >= 100) & (freqs <= 600), (freqs >= 2000) & (freqs <= 4800)
    c_ratio = (float(np.mean(np.abs(C[m_hi]))) + 1e-9) / (float(np.mean(np.abs(C[m_lo]))) + 1e-9)
    d_ratio = (float(np.mean(np.abs(D[m_hi]))) + 1e-9) / (float(np.mean(np.abs(D[m_lo]))) + 1e-9)
    tilt_db = float(20 * math.log10(c_ratio / d_ratio))
    return causal_ratio, wet_est, tilt_db, wc


def estimate_reverb(clip, segment, sr=ASR):
    """Pick the wet level whose rendering of the aligned segment looks most like the clip."""
    ir = make_ir(sr, channels=1)[0]
    wet = convolve(segment, ir)
    target = band_features(clip, sr)
    scores = [similarity(target, band_features(segment + w * wet, sr)) for w in WETS]
    best = int(np.argmax(scores))
    if scores[best] - scores[0] > 0.01:
        return WETS[best], scores
    cr, wet_est, _, wc = ir_reverb_metrics(clip, segment, sr)
    cr_rev, _, _, _ = ir_reverb_metrics(segment, clip, sr)
    if wc >= 0.45 and cr >= 2.0 and wet_est >= 0.12 and scores[1] >= scores[0] - 0.005 and not (cr_rev > max(2.2, cr * 1.25)):
        if cr >= 3.0 and wet_est >= 0.25:
            w = 0.3 if scores[2] >= scores[0] - 0.005 else 0.22
        else:
            w = 0.15
        return w, scores
    return 0.0, scores


def chroma_features(x, sr=ASR, hop=256, n_fft=2048, smooth=21):
    """Smoothed 12-tone log-magnitude chromagram isolating harmonic chord emphasis."""
    n = 1 + (len(x) - n_fft) // hop
    if n < 1:
        return np.zeros((12, 1), dtype=np.float32)
    idx = np.arange(n_fft)[None, :] + np.arange(n)[:, None] * hop
    win = np.hanning(n_fft).astype(np.float32)
    mag = np.log1p(np.abs(np.fft.rfft(x[idx] * win, axis=1)))
    freqs = np.fft.rfftfreq(n_fft, 1.0 / sr)
    mask = (freqs >= 80) & (freqs <= 2500)
    f_m, m_m = freqs[mask], mag[:, mask]
    semi = np.round(12 * np.log2(f_m / 440.0)).astype(int) % 12
    ch = np.zeros((12, n), dtype=np.float32)
    for k in range(12):
        if np.any(semi == k):
            ch[k] = m_m[:, semi == k].mean(axis=1)
    ch = np.maximum(0.0, ch - np.percentile(ch, 25, axis=0, keepdims=True))
    if smooth > 1 and n >= smooth:
        ker = np.ones(smooth, dtype=np.float32) / smooth
        for k in range(12):
            ch[k] = np.convolve(ch[k], ker, mode="same")
    ch /= (np.linalg.norm(ch, axis=0, keepdims=True) + 1e-9)
    return ch


def highpass_stereo(x, sr=SR, fc=190.0):
    """Smooth 2nd-order zero-phase FFT high-pass so overlay bass/kicks never clash with the host."""
    n = x.shape[1]
    if n <= 0:
        return x
    n_fft = 1 << int(math.ceil(math.log2(n)))
    freqs = np.fft.rfftfreq(n_fft, 1.0 / sr)
    h = (freqs ** 2) / (freqs ** 2 + fc ** 2)
    out = np.empty_like(x)
    for c in range(x.shape[0]):
        out[c] = np.fft.irfft(np.fft.rfft(x[c], n_fft) * h, n_fft)[:n]
    return out


def _bandpass_mono(x, sr=SR, f_lo=280.0, f_hi=3200.0):
    """Zero-phase FFT vocal-presence bandpass returning float64 length `len(x)`."""
    n = len(x)
    if n <= 0:
        return x.astype(np.float64)
    n_fft = 1 << int(math.ceil(math.log2(max(2, n))))
    f = np.fft.rfftfreq(n_fft, 1.0 / sr)
    h = (f ** 2 / (f ** 2 + f_lo ** 2)) * (1.0 / (1.0 + (f / f_hi) ** 4))
    return np.fft.irfft(np.fft.rfft(x.astype(np.float64), n_fft) * h, n_fft)[:n]


def _dj_blend_overlay(host_seg, ov_seg, sr=SR, gain=0.88, fade_s=1.2, duck_db=5.5, widen=1.18, hp_fc=200.0):
    """Studio DJ overlay blend: high-pass overlay bass, widen stereo, and dynamically carve host's Mid vocal pocket."""
    n = min(host_seg.shape[1], ov_seg.shape[1])
    if n <= 0:
        return host_seg
    h = host_seg[:, :n].astype(np.float64)
    ov = highpass_stereo(ov_seg[:, :n].astype(np.float64), sr=sr, fc=hp_fc)
    if widen != 1.0:
        om, os = 0.5 * (ov[0] + ov[1]), 0.5 * (ov[0] - ov[1])
        ov = np.stack([om + widen * os, om - widen * os])
    env = np.ones(n, dtype=np.float64)
    fn = min(int(fade_s * sr), n // 3)
    if fn > 0:
        env[:fn] = 0.5 - 0.5 * np.cos(np.linspace(0, math.pi, fn))
        env[-fn:] = 0.5 + 0.5 * np.cos(np.linspace(0, math.pi, fn))
    ov_env = ov * (gain * env[None, :])
    ov_voc = _bandpass_mono(ov_env.mean(0), sr, 280.0, 3200.0)
    win = max(16, int(0.070 * sr))
    pad = win // 2
    p2 = np.pad(ov_voc ** 2, (pad, win - 1 - pad))
    cs = np.concatenate([[0.0], np.cumsum(p2)])
    ov_rms = np.sqrt(np.maximum(0.0, (cs[win:] - cs[:-win]) / win))
    ref = float(np.percentile(ov_rms, 90)) + 1e-6
    act = np.clip(ov_rms / ref, 0.0, 1.0)
    min_g = 10.0 ** (-duck_db / 20.0)
    duck_g = 1.0 - (1.0 - min_g) * act
    hm, hs = 0.5 * (h[0] + h[1]), 0.5 * (h[0] - h[1])
    hm_voc = _bandpass_mono(hm, sr, 280.0, 3200.0)
    hm_carved = (hm - hm_voc) + hm_voc * duck_g
    h_carved = np.stack([hm_carved + hs, hm_carved - hs])
    return (h_carved + ov_env).astype(np.float32)


def measure_master_character(clip_st, dry_st, sr=SR):
    """Detect intentional stereo width or bus compression/punch difference between `clip_st` and aligned `dry_st`."""
    N = min(clip_st.shape[1], dry_st.shape[1])
    if N < int(4 * sr):
        return None
    w_lock = min(2 * sr, N // 2)
    idx, wc = fine_lag(clip_st.mean(0)[:w_lock], dry_st.mean(0)[:N], 0, sr=sr, win_s=w_lock / sr, search_ms=120)
    if wc < 0.35:
        return None
    c_seg = clip_st[:, :N - idx].astype(np.float64)
    d_seg = dry_st[:, idx:N].astype(np.float64)
    if c_seg.shape[1] < int(4 * sr):
        return None
    c_hi = highpass_stereo(c_seg, sr=sr, fc=140.0)
    d_hi = highpass_stereo(d_seg, sr=sr, fc=140.0)
    cm, cs = 0.5 * (c_hi[0] + c_hi[1]), 0.5 * (c_hi[0] - c_hi[1])
    dm, ds = 0.5 * (d_hi[0] + d_hi[1]), 0.5 * (d_hi[0] - d_hi[1])
    r_c = float(np.sqrt(np.mean(cs ** 2))) / (float(np.sqrt(np.mean(cm ** 2))) + 1e-9)
    r_d = float(np.sqrt(np.mean(ds ** 2))) / (float(np.sqrt(np.mean(dm ** 2))) + 1e-9)
    width = 1.0
    if r_d >= 0.04 and r_c >= 0.02:
        w_ratio = r_c / r_d
        if w_ratio >= 1.30 or w_ratio <= 0.65:
            width = round(max(0.25, min(2.2, w_ratio)), 2)
    cf_c = 20.0 * math.log10((float(np.percentile(np.abs(c_seg), 98)) + 1e-9) / (float(np.sqrt(np.mean(c_seg ** 2))) + 1e-9))
    cf_d = 20.0 * math.log10((float(np.percentile(np.abs(d_seg), 98)) + 1e-9) / (float(np.sqrt(np.mean(d_seg ** 2))) + 1e-9))
    punch_db = cf_d - cf_c
    punch = round(min(6.0, punch_db), 1) if punch_db >= 2.2 else 0.0
    return {"width": width, "punchDb": punch} if (width != 1.0 or punch > 0.0) else None


def apply_master_character(x_st, char, sr=SR):
    """Apply measured Mid/Side stereo width (>140 Hz) and bus punch/glue while preserving RMS."""
    if not char or x_st.shape[1] <= 0:
        return x_st
    out = x_st.astype(np.float64).copy()
    in_rms = float(np.sqrt(np.mean(out ** 2))) or 1.0
    w = float(char.get("width") or 1.0)
    if abs(w - 1.0) >= 0.05:
        hi = highpass_stereo(out, sr=sr, fc=140.0)
        lo = out - hi
        hm, hs = 0.5 * (hi[0] + hi[1]), 0.5 * (hi[0] - hi[1])
        out = lo + np.stack([hm + w * hs, hm - w * hs])
    punch_db = float(char.get("punchDb") or 0.0)
    if punch_db >= 1.5:
        win = max(16, int(0.025 * sr))
        pad = win // 2
        m2 = np.pad(out.mean(0) ** 2, (pad, win - 1 - pad))
        cs = np.concatenate([[0.0], np.cumsum(m2)])
        env = np.sqrt(np.maximum(0.0, (cs[win:] - cs[:-win]) / win))
        thr = max(0.5 * in_rms, float(np.percentile(env, 70)))
        ratio = 1.0 + 0.35 * min(6.0, punch_db)
        over = np.maximum(1.0, env / (thr + 1e-9))
        comp_g = over ** (1.0 / ratio - 1.0)
        out *= comp_g[None, :]
        sat_mix = 0.35 * min(6.0, punch_db) / 6.0
        lim = 2.2 * in_rms
        out = (1.0 - sat_mix) * out + sat_mix * (np.tanh(out / lim) * lim)
    out_rms = float(np.sqrt(np.mean(out ** 2))) or 1.0
    return (out * (in_rms / out_rms)).astype(np.float32)


def apply_eq_tilt(x, eq_tilt, sr=SR):
    """Apply a smooth 1st-order zero-phase 4.5 kHz high-shelf EQ tilt (dB) to stereo audio."""
    if eq_tilt >= -0.5 or x.shape[1] <= 0:
        return x
    n = x.shape[1]
    nf = 1 << int(math.ceil(math.log2(n)))
    f = np.fft.rfftfreq(nf, 1.0 / sr)
    g_hi = 10 ** (eq_tilt / 20.0)
    h_eq = (1.0 + g_hi * (f / 4500.0) ** 2) / (1.0 + (f / 4500.0) ** 2)
    return np.stack([np.fft.irfft(np.fft.rfft(x[c], nf) * h_eq, nf)[:n] for c in range(2)])


EQ_BANDS = (60.0, 125.0, 250.0, 500.0, 1000.0, 2000.0, 4000.0, 8000.0)


def measure_eq_curve(clip_m, dry_m, sr=SR):
    """8-band EQ curve (dB) matching `clip_m` to `dry_m`, or None if flat/clean."""
    N = min(len(clip_m), len(dry_m))
    if N < 2 * sr:
        return None
    n_fft, hop = 4096, 1024
    n_fr = 1 + (N - n_fft) // hop
    if n_fr < 4:
        return None
    idx = np.arange(n_fft)[None, :] + np.arange(n_fr)[:, None] * hop
    win = np.hanning(n_fft).astype(np.float32)
    mc = np.abs(np.fft.rfft(clip_m[idx] * win, axis=1)) ** 2
    md = np.abs(np.fft.rfft(dry_m[idx] * win, axis=1)) ** 2
    freqs = np.fft.rfftfreq(n_fft, 1.0 / sr)
    gains, last_g = [], 0.0
    for fc in EQ_BANDS:
        if fc > 0.45 * sr:
            gains.append(last_g)
            continue
        m = (freqs >= fc / math.sqrt(2)) & (freqs <= fc * math.sqrt(2))
        if not np.any(m):
            gains.append(last_g)
            continue
        ec = np.median(10.0 * np.log10(mc[:, m].mean(axis=1) + 1e-12))
        ed = np.median(10.0 * np.log10(md[:, m].mean(axis=1) + 1e-12))
        last_g = float(ec - ed)
        gains.append(last_g)
    ref = float(np.median(gains[2:6]))
    gains = [max(-18.0, min(10.0, g - ref)) for g in gains]
    if max(abs(g) for g in gains) < 2.8 or float(np.std(gains)) < 1.5:
        return None
    return [round(float(g), 1) for g in gains]


def apply_eq_curve(x, gains_db, sr=SR):
    """Apply an 8-band zero-phase FFT EQ curve (dB) to stereo audio while preserving RMS."""
    if not gains_db or x.shape[1] <= 0:
        return x
    n = x.shape[1]
    nf = 1 << int(math.ceil(math.log2(n)))
    freqs = np.fft.rfftfreq(nf, 1.0 / sr)
    db = np.interp(np.log2(np.maximum(freqs, 20.0)), np.log2(EQ_BANDS), gains_db)
    h = 10.0 ** (db / 20.0)
    in_rms = float(np.sqrt((x ** 2).mean())) or 1.0
    out = np.stack([np.fft.irfft(np.fft.rfft(x[c], nf) * h, nf)[:n] for c in range(2)])
    out_rms = float(np.sqrt((out ** 2).mean())) or 1.0
    return out * (in_rms / out_rms)


def _measure_edit_eq(clip_path, src, S, P, off):
    """Measure 8-band 44.1 kHz EQ filter between the TikTok clip and aligned `src` at `(S, P)`."""
    clip44 = load_audio(clip_path, SR, 1)
    dry44 = load_audio(src, SR, 1, speed_filter(S, P))
    if len(clip44) < 3 * SR or len(dry44) < 5 * SR:
        return None
    w = min(3 * SR, len(clip44))
    idx, wc = fine_lag(clip44[:w], dry44, int(off * SR), sr=SR, win_s=min(2.0, len(clip44) / SR), search_ms=150)
    if wc < 0.25:
        return None
    i0 = max(0, idx)
    seg = dry44[i0:i0 + len(clip44)]
    return measure_eq_curve(clip44[:len(seg)], seg, sr=SR)


def _downsample_to_asr(x_mono, sr):
    """Fast deterministic downsample from `sr` to `ASR` for `band_features` scoring."""
    if sr == ASR:
        return x_mono.astype(np.float32)
    if sr > ASR and sr % ASR == 0:
        q = sr // ASR
        n = len(x_mono)
        nfft = 1 << int(math.ceil(math.log2(max(n, 2))))
        freqs = np.fft.rfftfreq(nfft, 1.0 / sr)
        lpf = freqs <= 0.45 * ASR
        lp = np.fft.irfft(np.fft.rfft(x_mono.astype(np.float64), nfft) * lpf, nfft)[:n]
        return lp[::q].astype(np.float32)
    n_out = max(1, int(round(len(x_mono) * ASR / sr)))
    return np.interp(np.linspace(0, len(x_mono) - 1, n_out), np.arange(len(x_mono)), x_mono).astype(np.float32)


def _fit_welch_ir(dry_st, clip_st, sr=SR, ir_ms=1200, reg=1.5e-3, pre_ms=4.0, gate_k=1.15):
    """Fit a regularized causal stereo impulse response with Hi-Fi treble restoration via Welch deconvolution."""
    n = min(dry_st.shape[1], clip_st.shape[1])
    seg_len = min(n, int(6 * sr))
    hop = max(sr, seg_len // 3)
    nfft = 1 << int(math.ceil(math.log2(max(seg_len * 2, 2))))
    win = np.hanning(seg_len).astype(np.float64)
    n_ir = min(int(ir_ms * sr / 1000), max(int(0.25 * sr), n // 3))
    n_pre = int(pre_ms * sr / 1000)
    ir = np.zeros((2, n_pre + n_ir), dtype=np.float32)
    freqs = np.fft.rfftfreq(nfft, 1.0 / sr)
    hf_lo, hf_hi = min(17000.0, 0.44 * sr), min(19500.0, 0.49 * sr)
    band_mask = np.clip((hf_hi - freqs) / max(1.0, hf_hi - hf_lo), 0.0, 1.0) * np.clip((freqs - 18.0) / 10.0, 0.0, 1.0)
    starts = list(range(0, max(1, n - seg_len + 1), hop))
    if starts[-1] + seg_len < n:
        starts.append(n - seg_len)
    pb = (freqs >= 100.0) & (freqs <= min(6000.0, 0.40 * sr))
    fade = max(16, int(0.15 * n_ir))
    env_win = max(5, int(0.040 * sr))
    env_ker = np.ones(env_win, dtype=np.float64) / env_win
    df = sr / nfft
    sm_bins = max(9, int(round(250.0 / df)))
    sm_ker = np.ones(sm_bins, dtype=np.float64) / sm_bins

    for c in range(2):
        S_cd = np.zeros(nfft // 2 + 1, dtype=np.complex128)
        S_dd = np.zeros(nfft // 2 + 1, dtype=np.float64)
        S_cc = np.zeros(nfft // 2 + 1, dtype=np.float64)
        for st in starts:
            D = np.fft.rfft(dry_st[c, st:st + seg_len].astype(np.float64) * win, nfft)
            C = np.fft.rfft(clip_st[c, st:st + seg_len].astype(np.float64) * win, nfft)
            S_cd += C * np.conj(D)
            S_dd += D.real ** 2 + D.imag ** 2
            S_cc += C.real ** 2 + C.imag ** 2
        S_cd /= len(starts)
        S_dd /= len(starts)
        S_cc /= len(starts)
        mean_pow = float(np.mean(S_dd)) + 1e-12
        f_reg = reg * mean_pow * (1.0 + 15.0 * (freqs > min(15000.0, 0.42 * sr)) + 10.0 * (freqs < 30.0))
        H = (S_cd / (S_dd + f_reg)) * band_mask
        med_mag = (float(np.median(np.abs(H[pb]))) if np.any(pb) else float(np.median(np.abs(H)))) + 1e-6
        max_mag = 4.5 * med_mag
        mag = np.abs(H)
        over = mag > max_mag
        if np.any(over):
            H[over] *= max_mag / (mag[over] + 1e-12)
        h_full = np.fft.irfft(H, nfft)
        h_pre = h_full[-n_pre:] if n_pre > 0 else np.zeros(0, dtype=np.float64)
        h = np.concatenate([h_pre, h_full[:n_ir]])
        if n_pre > 4:
            h[:n_pre // 2] *= np.linspace(0.0, 1.0, n_pre // 2)
        h[-fade:] *= np.linspace(1.0, 0.0, fade) ** 2
        if gate_k > 0 and n_ir > int(0.12 * sr):
            ac_lo = int(nfft - min(2.0, nfft / sr * 0.4) * sr)
            ac_hi = int(nfft - 0.20 * sr)
            if ac_hi > ac_lo:
                noise_rms = float(np.sqrt(np.mean(h_full[ac_lo:ac_hi] ** 2)) + 1e-12)
                env = np.sqrt(np.convolve(h ** 2, env_ker, mode="same") + 1e-18)
                t_start = n_pre + int(0.080 * sr)
                if t_start < len(env):
                    tail_env = env[t_start:]
                    gain = np.clip((tail_env ** 2 - (gate_k * noise_rms) ** 2) / (tail_env ** 2 + 1e-18), 0.0, 1.0)
                    gain = np.convolve(gain, env_ker, mode="same")
                    gain = np.minimum.accumulate(np.clip(gain, 0.0, 1.0))
                    h[t_start:] *= gain
        # Coherence-loss high-frequency direct restoration (restores air/clarity without noise boost)
        if n_pre >= 32 and sr >= 22050:
            H_ir_pow = np.convolve(np.abs(np.fft.rfft(h, nfft)) ** 2, sm_ker, mode="same")
            S_dd_sm = np.convolve(S_dd, sm_ker, mode="same")
            S_cc_sm = np.convolve(S_cc, sm_ker, mode="same")
            M_sq = np.clip(S_cc_sm / (S_dd_sm + 1e-7 * mean_pow), 0.0, (2.5 * med_mag) ** 2)
            hf_blend = np.clip((freqs - 1000.0) / 1500.0, 0.0, 1.0) * band_mask
            delta_mag = np.sqrt(np.maximum(0.0, M_sq - H_ir_pow)) * hf_blend
            d_full = np.fft.irfft(delta_mag, nfft)
            rad = min(n_pre, 128)
            d_fir = np.concatenate([d_full[-rad:], d_full[:rad]]) * np.hanning(2 * rad)
            if n_pre - rad >= 0 and n_pre + rad <= len(h):
                h[n_pre - rad:n_pre + rad] += d_fir
        ir[c] = h.astype(np.float32)
    return ir, n_pre


def apply_filter_ir(x_st, ir, n_pre):
    """Convolve `(2, N)` stereo audio with `(2, L)` matched IR, compensating `n_pre` for 0-sample shift."""
    n = x_st.shape[1]
    if n <= 0 or ir.shape[1] <= 0:
        return x_st
    out = np.empty((2, n), dtype=np.float32)
    for c in range(2):
        padded = np.pad(x_st[c].astype(np.float64), (0, n_pre))
        z = convolve(padded, ir[c].astype(np.float64), block=1 << 16)
        out[c] = z[n_pre:n_pre + n].astype(np.float32)
    return out


def extract_filter_ir(clip_st, full_st, off, sr=SR):
    """Extract and split-half cross-validate a causal linear filter/room IR from `(2, N)` clip & full."""
    if clip_st.shape[1] < int(6 * sr) or full_st.shape[1] < clip_st.shape[1]:
        return None
    win_s = min(3.0, clip_st.shape[1] / sr * 0.4)
    i0, wc0 = fine_lag(clip_st.mean(0), full_st.mean(0), int(round(off * sr)), sr=sr, win_s=win_s, search_ms=250)
    if wc0 < 0.35:
        return None
    i0 = max(0, i0)
    n = min(clip_st.shape[1], full_st.shape[1] - i0)
    if n < int(6 * sr):
        return None
    dry = full_st[:, i0:i0 + n]
    clip = clip_st[:, :n]
    chunk = min(int(2.5 * sr), n // 3)
    lags = []
    dm_all, cm_all = dry.mean(0), clip.mean(0)
    for pos in (0, (n - chunk) // 2, n - chunk):
        idx_l, _ = fine_lag(cm_all[pos:pos + chunk], dm_all, pos, sr=sr, win_s=chunk / sr, search_ms=15)
        lags.append(idx_l - pos)
    drift = abs(lags[-1] - lags[0])
    if drift > max(8, int(0.0005 * sr)):
        return None
    c_asr = _downsample_to_asr(clip.mean(0), sr)
    d_asr = _downsample_to_asr(dry.mean(0), sr)
    cr_fwd, _, _, wc_ir = ir_reverb_metrics(c_asr, d_asr, sr=ASR)
    cr_rev, _, _, _ = ir_reverb_metrics(d_asr, c_asr, sr=ASR)
    if wc_ir >= 0.35 and cr_rev > max(2.2, cr_fwd * 1.25):
        return None

    half = n // 2
    ir1, np1 = _fit_welch_ir(dry[:, :half], clip[:, :half], sr=sr)
    pred2 = apply_filter_ir(dry, ir1, np1)[:, half:]
    ir2, np2 = _fit_welch_ir(dry[:, half:], clip[:, half:], sr=sr)
    pred1 = apply_filter_ir(dry, ir2, np2)[:, :half]
    pred_cv = np.concatenate([pred1, pred2], axis=1)

    fb_c = band_features(_downsample_to_asr(clip.mean(0), sr), ASR)
    bs_dry = similarity(fb_c, band_features(_downsample_to_asr(dry.mean(0), sr), ASR))
    bs_cv = similarity(fb_c, band_features(_downsample_to_asr(pred_cv.mean(0), sr), ASR))

    def _side_corr(a_st, b_st):
        sa = a_st[0] - a_st[1]
        sb = b_st[0] - b_st[1]
        if float(np.std(sa)) < 1e-6 or float(np.std(sb)) < 1e-6:
            return 0.0
        return float(np.corrcoef(sa, sb)[0, 1])

    side_dry = _side_corr(clip, dry)
    side_cv = _side_corr(clip, pred_cv)
    gain_bs = bs_cv - bs_dry
    gain_side = side_cv - side_dry
    if not ((gain_bs >= 0.015) or (gain_bs >= -0.002 and gain_side >= 0.20 and side_cv >= 0.45)):
        return None

    ir_full, np_full = _fit_welch_ir(dry, clip, sr=sr)
    pred_full = apply_filter_ir(dry, ir_full, np_full)
    bs_full = similarity(fb_c, band_features(_downsample_to_asr(pred_full.mean(0), sr), ASR))
    if (bs_full < bs_cv - 0.005 or bs_full < 0.72
            or not np.all(np.isfinite(ir_full))
            or float(np.sqrt((ir_full ** 2).mean())) <= 1e-6):
        return None
    return {
        "ir": ir_full,
        "n_pre": np_full,
        "bs_dry": bs_dry,
        "bs_cv": bs_cv,
        "bs_full": bs_full,
        "side_dry": side_dry,
        "side_cv": side_cv,
        "off": i0 / sr,
    }


def measure_matched_filter(clip_path, src, S, P, off):
    """Load 44.1 kHz stereo clip/source, refine sub-sample speed drift, and extract matched filter IR."""
    clip_st = load_audio(clip_path, SR, 2)
    full_st = load_audio(src, SR, 2, speed_filter(S, P))
    if clip_st.shape[1] < 6 * SR or full_st.shape[1] < clip_st.shape[1]:
        return None
    n = clip_st.shape[1]
    if abs(S - P) < 1e-4 and n >= 8 * SR:
        cm, fm = clip_st.mean(0), full_st.mean(0)
        idx_s, wc_s = fine_lag(cm[:3 * SR], fm, int(round(off * SR)), sr=SR, win_s=3.0, search_ms=250)
        idx_e, wc_e = fine_lag(cm[n - 3 * SR:], fm, int(round(off * SR)) + n - 3 * SR, sr=SR, win_s=3.0, search_ms=250)
        if wc_s >= 0.35 and wc_e >= 0.35:
            dt_exp = (n - 3 * SR) / SR
            dt_act = (idx_e - idx_s) / SR
            slope = (dt_act - dt_exp) / dt_exp
            if 1e-5 < abs(slope) < 0.004:
                S_new = float(S) * (1.0 + slope)
                full_st = load_audio(src, SR, 2, speed_filter(S_new, S_new))
                off = off * (S / S_new)
                S, P = S_new, S_new
    res = extract_filter_ir(clip_st, full_st, off, sr=SR)
    if res:
        res["speed"] = float(S)
        res["pitch"] = float(P)
    return res


def _onset_peaks(fc, fd, min_sep_s=4.0, limit=12, min_conf=4.0):
    """Top onset cross-correlation peaks separated by at least `min_sep_s` seconds."""
    oa, ob = onset_curve(fc), onset_curve(fd)
    if len(ob) < len(oa):
        return []
    n_fft = 1 << int(math.ceil(math.log2(len(ob) * 2)))
    cc = np.fft.irfft(np.fft.rfft(ob, n_fft) * np.conj(np.fft.rfft(oa, n_fft)), n_fft)[: len(ob) - len(oa) + 1]
    med = float(np.median(np.abs(cc))) + 1e-9
    min_sep = int(min_sep_s * ASR / 256)
    peaks = []
    for k in np.argsort(cc)[::-1]:
        if len(peaks) >= limit:
            break
        conf = float(cc[k]) / med
        if conf < min_conf:
            break
        k = int(k)
        if all(abs(k - p[0]) >= min_sep for p in peaks):
            s = similarity(fc, fd[:, k:k + fc.shape[1]])
            peaks.append((k, k * 256 / ASR, conf, s))
    return peaks


def _find_self_layer_pair(clip_hi, orig_hi, clip11, orig11, S, hi_sr=SR):
    """Identify and sample-lock two self-overlapping offsets in `orig_hi` that reproduce `clip_hi`."""
    fc, fd = band_features(clip11), band_features(orig11)
    peaks = _onset_peaks(fc, fd)
    if len(peaks) < 2:
        return None
    N = len(clip_hi)
    dur = N / hi_sr
    ratio = max(1, int(round(hi_sr / ASR)))
    best_pair = None
    for i in range(min(6, len(peaks))):
        for j in range(i + 1, min(8, len(peaks))):
            check_cancel()
            k1, t1 = peaks[i][0], peaks[i][1]
            k2, t2 = peaks[j][0], peaks[j][1]
            m = min(fc.shape[1], fd.shape[1] - max(k1, k2))
            if m < 40 or correlation(fd[:, k1:k1 + m], fd[:, k2:k2 + m]) > 0.78:
                continue

            def lock(t_approx):
                best_l = (int(round(t_approx * hi_sr)), 0.0)
                for tc in np.arange(1.0, max(2.0, dur - 2.5), 2.5):
                    idx, wc = fine_lag(clip_hi[int(tc * hi_sr):], orig_hi, int((t_approx + tc) * hi_sr),
                                       sr=hi_sr, win_s=2.0, search_ms=120)
                    if wc > best_l[1]:
                        best_l = (idx - int(tc * hi_sr), wc)
                return best_l

            idx1, wc1 = lock(t1)
            idx2, wc2 = lock(t2)
            if idx1 < 0 or idx2 < 0 or idx1 + N > len(orig_hi) or idx2 + N > len(orig_hi):
                continue
            if wc1 < 0.25 or wc2 < 0.20:
                continue
            x1, x2 = orig_hi[idx1:idx1 + N], orig_hi[idx2:idx2 + N]
            ws = []
            for s0 in range(0, N - hi_sr + 1, hi_sr):
                y = clip_hi[s0:s0 + hi_sr]
                A = np.column_stack([x1[s0:s0 + hi_sr], x2[s0:s0 + hi_sr]])
                coef, _, _, _ = np.linalg.lstsq(A, y, rcond=None)
                r2 = 1.0 - float(np.sum((y - A @ coef) ** 2) / (np.sum(y ** 2) + 1e-12))
                ws.append((s0 / hi_sr, float(coef[0]), float(coef[1]), r2))
            both = [w for w in ws if w[1] > 0.15 and w[2] > 0.15 and w[3] > 0.55]
            if len(both) < max(4, int(dur * 0.35)):
                continue
            a1_med = float(np.median([w[1] for w in both]))
            a2_med = float(np.median([w[2] for w in both]))
            r2_med = float(np.median([w[3] for w in both]))
            n1_active = sum(1 for w in ws if w[1] > 0.25)
            n2_active = sum(1 for w in ws if w[2] > 0.25)
            if n2_active > n1_active or (n2_active == n1_active and a2_med > a1_med):
                idx1, idx2 = idx2, idx1
                x1, x2 = x2, x1
                a1_med, a2_med = a2_med, a1_med
            g = a2_med / (a1_med + 1e-9)
            if not (0.25 <= g <= 2.5) or r2_med < 0.55:
                continue

            # Fine 0.25 s scan to measure exact Layer 2 active span [l2_start, l2_end]
            step_f, win_f = max(1, int(0.25 * hi_sr)), max(2, int(0.5 * hi_sr))
            l2_hits = []
            for s0 in range(0, N - win_f + 1, step_f):
                y = clip_hi[s0:s0 + win_f]
                A = np.column_stack([x1[s0:s0 + win_f], x2[s0:s0 + win_f]])
                coef, _, _, _ = np.linalg.lstsq(A, y, rcond=None)
                r2 = 1.0 - float(np.sum((y - A @ coef) ** 2) / (np.sum(y ** 2) + 1e-12))
                if coef[1] > 0.25 * a1_med and r2 > 0.50:
                    l2_hits.append(s0 / hi_sr)
            if not l2_hits:
                continue
            l2_start = 0.0 if min(l2_hits) <= 0.5 else min(l2_hits)
            l2_end = dur if dur - (max(l2_hits) + 0.5) <= 1.25 else max(l2_hits) + 0.5
            if l2_end - l2_start < 4.0:
                continue

            env = np.zeros(N, dtype=np.float32)
            i_s, i_e = int(round(l2_start * hi_sr)), min(N, int(round(l2_end * hi_sr)))
            env[i_s:i_e] = 1.0
            fade = int(0.35 * hi_sr)
            if l2_start > 0.0 and i_s + fade <= i_e:
                env[i_s:i_s + fade] = 0.5 - 0.5 * np.cos(np.linspace(0, math.pi, fade, dtype=np.float32))
            if l2_end < dur and i_e - fade >= i_s:
                env[i_e - fade:i_e] = 0.5 + 0.5 * np.cos(np.linspace(0, math.pi, fade, dtype=np.float32))
            recon11 = (x1 + g * env * x2).astype(np.float32)[::ratio]
            sim1 = similarity(fc, band_features(x1[::ratio]))
            sim2 = similarity(fc, band_features(recon11))
            wet, scores = estimate_reverb(clip11, recon11)
            sim2 = max(sim2, max(scores))
            if sim2 < REBUILD_MIN or not ((r2_med >= 0.72 and sim2 - sim1 >= 0.08) or (r2_med >= 0.55 and sim2 - sim1 >= 0.10)):
                continue
            sc = sim2 + 0.3 * r2_med
            if not best_pair or sc > best_pair[0]:
                best_pair = (sc, {
                    "S": S, "t1": idx1 / hi_sr, "t2": idx2 / hi_sr, "g": float(g),
                    "l2Start": float(l2_start), "l2End": float(l2_end), "wet": float(wet),
                    "sim1": float(sim1), "sim2": float(sim2), "r2": float(r2_med),
                })
    return best_pair[1] if best_pair else None


def detect_self_layer(clip_path, clip_audio, src, S_init):
    """Detect a 2-layer self-overlap in `src` at `S_init` (with 44.1 kHz drift refinement)."""
    dry11 = load_audio(src, ASR, 1, speed_filter(S_init, S_init))
    peaks = _onset_peaks(band_features(clip_audio), band_features(dry11))
    if len(peaks) < 2:
        return None
    clip44 = load_audio(clip_path, SR, 1)
    orig44 = load_audio(src, SR, 1, speed_filter(S_init, S_init))
    t_best = max(peaks, key=lambda p: p[3])[1]
    dur = len(clip44) / SR
    pts = []
    for tc in np.arange(2.0, max(2.5, dur - 2.0), 2.0):
        idx, wc = fine_lag(clip44[int(tc * SR):], orig44, int((t_best + tc) * SR), sr=SR, win_s=1.5, search_ms=120)
        if wc > 0.45:
            pts.append((float(tc), idx / SR - float(tc)))
    S_ref = S_init
    if len(pts) >= 3:
        slope = float(np.polyfit([p[0] for p in pts], [p[1] for p in pts], 1)[0])
        if abs(slope) < 0.005:
            S_ref = S_init * (1.0 + slope)
    if abs(S_ref - S_init) > 1e-4:
        orig44 = load_audio(src, SR, 1, speed_filter(S_ref, S_ref))
        dry11 = load_audio(src, ASR, 1, speed_filter(S_ref, S_ref))
    return _find_self_layer_pair(clip44, orig44, clip_audio, dry11, S_ref, hi_sr=SR)


def arrange_layers(orig11, anchor_t, anchor_src, dur_m, g_clip):
    """Choose musically compatible (in-key, beat-locked, non-cluttered) self-layer spots across the song."""
    fb = band_features(orig11)
    ch = chroma_features(orig11)
    ob = onset_curve(fb)
    hop = 256
    song_dur = len(orig11) / ASR
    n_fft = 1 << int(math.ceil(math.log2(len(ob) * 2)))
    ob_fft = np.fft.rfft(ob, n_fft)

    k1, k2 = int(round(anchor_t * ASR / hop)), int(round(anchor_src * ASR / hop))
    mf = int(round(dur_m * ASR / hop))
    if k1 < 0 or k2 < 0 or max(k1, k2) + mf > min(fb.shape[1], ch.shape[1]):
        return [{"t": round(anchor_t, 4), "srcT": round(anchor_src, 4), "dur": round(dur_m, 4),
                 "gain": round(g_clip, 4), "anchor": True}]
    a_chroma = float(np.mean(np.sum(ch[:, k2:k2 + mf] * ch[:, k1:k1 + mf], axis=0)))
    a_bass = correlation(fb[:6, k2:k2 + mf], fb[:6, k1:k1 + mf])

    def find_spots(src_t, relaxed=False):
        ks = int(round(src_t * ASR / hop))
        if ks < 0 or ks + mf > min(fb.shape[1], ch.shape[1]):
            return []
        fa, ca = fb[:, ks:ks + mf], ch[:, ks:ks + mf]
        oa = onset_curve(fa)
        cc = np.fft.irfft(ob_fft * np.conj(np.fft.rfft(oa, n_fft)), n_fft)[: len(ob) - len(oa) + 1]
        med = float(np.median(np.abs(cc))) + 1e-9
        min_sep = int(3.5 * ASR / hop)
        src_rms = float(np.sqrt(np.mean(orig11[int(src_t * ASR): int((src_t + dur_m) * ASR)] ** 2))) + 1e-9
        q_len = max(1, mf // 4)
        spots = []
        req_min_ch = 0.76 if relaxed else min(0.85, max(0.80, a_chroma + 0.01))
        req_ch = 0.80 if relaxed else min(0.88, max(0.83, a_chroma + 0.04))
        req_min_ba = 0.38 if relaxed else min(0.60, max(0.45, a_bass - 0.02))
        req_ba = 0.48 if relaxed else min(0.70, max(0.55, a_bass + 0.08))
        req_band = 0.68 if relaxed else 0.70
        for k in np.argsort(cc)[::-1]:
            if len(spots) >= 24:
                break
            conf = float(cc[k]) / med
            if conf < 6.5:
                break
            k = int(k)
            if not all(abs(k - p[0]) >= min_sep for p in spots):
                continue
            if k + mf > min(fb.shape[1], ch.shape[1]):
                continue
            t = k * hop / ASR
            if abs(t - src_t) < max(4.0, dur_m * 0.5):
                continue
            fdst, cdst = fb[:, k:k + mf], ch[:, k:k + mf]
            b_corr = correlation(fa, fdst)
            bass_c = correlation(fa[:6], fdst[:6])
            c_cos = float(np.mean(np.sum(ca * cdst, axis=0)))
            q_ch = [float(np.mean(np.sum(ca[:, i * q_len:(i + 1) * q_len] * cdst[:, i * q_len:(i + 1) * q_len], axis=0))) for i in range(4)]
            q_ba = [correlation(fa[:6, i * q_len:(i + 1) * q_len], fdst[:6, i * q_len:(i + 1) * q_len]) for i in range(4)]
            min_ch, min_ba = min(q_ch), min(q_ba)
            host_rms = float(np.sqrt(np.mean(orig11[int(t * ASR): int((t + dur_m) * ASR)] ** 2)))
            if (min_ch >= req_min_ch
                    and c_cos >= req_ch
                    and min_ba >= req_min_ba
                    and bass_c >= req_ba
                    and b_corr <= req_band
                    and host_rms / src_rms >= 0.55):
                sc = 0.45 * min_ch + 0.25 * c_cos + 0.20 * min_ba + 0.10 * bass_c - max(0.0, b_corr - 0.55) * 0.4
                spots.append((k, t, src_t, sc))
        return spots

    cands = find_spots(anchor_src) + find_spots(anchor_t)
    max_chosen = 5
    if not cands:
        cands = find_spots(anchor_src, relaxed=True) + find_spots(anchor_t, relaxed=True)
        max_chosen = 3
    chosen = [{"t": round(anchor_t, 4), "srcT": round(anchor_src, 4), "dur": round(dur_m, 4),
               "gain": round(g_clip, 4), "anchor": True}]
    for _, t, src_t, _ in sorted(cands, key=lambda x: x[3], reverse=True):
        if len(chosen) >= max_chosen:
            break
        if t < 20.0 or t + dur_m > song_dur - 1.5:
            continue
        if any(not (t + dur_m + (1.5 if p["anchor"] and t >= p["t"] + p["dur"] else 12.0) <= p["t"]
                    or t >= p["t"] + p["dur"] + (1.5 if p["anchor"] and t >= p["t"] + p["dur"] else 12.0))
               for p in chosen):
            continue
        chosen.append({"t": round(t, 4), "srcT": round(src_t, 4), "dur": round(dur_m, 4),
                       "gain": round(g_clip * 0.78, 4), "anchor": False})
    chosen.sort(key=lambda p: p["t"])
    # Let the anchor overlay finish its full vocal phrase and glide smoothly into the next section
    idx_a = next((i for i, p in enumerate(chosen) if p.get("anchor")), None)
    if idx_a is not None:
        anc = chosen[idx_a]
        max_dur = max(dur_m, min(song_dur - anc["t"], song_dur - anc["srcT"]) - 0.2)
        nxt = chosen[idx_a + 1] if idx_a + 1 < len(chosen) else None
        if nxt and 0.0 < nxt["t"] - (anc["t"] + anc["dur"]) <= 4.0:
            anc["dur"] = round(min(max_dur, (nxt["t"] - anc["t"]) + 0.9), 4)
        else:
            w1 = int(1.0 * ASR / hop)
            extra = 0.0
            for probe in np.arange(0.5, 3.01, 0.5):
                kd = int(round((anc["t"] + anc["dur"] + float(probe)) * ASR / hop))
                ks = int(round((anc["srcT"] + anc["dur"] + float(probe)) * ASR / hop))
                if kd + w1 > ch.shape[1] or ks + w1 > ch.shape[1]:
                    break
                if float(np.mean(np.sum(ch[:, kd:kd + w1] * ch[:, ks:ks + w1], axis=0))) < 0.72:
                    break
                extra = min(2.5, float(probe))
            if extra > 0:
                anc["dur"] = round(min(max_dur, anc["dur"] + extra), 4)
    return chosen


def mix_layered(orig_st, placements, sr=SR, wet=0.0, anchor_fade_in=0.35, eq_tilt=0.0, eq_curve=None):
    """Apply arranged self-layer placements onto stereo `orig_st` with high-passed non-anchor overlays."""
    out = orig_st.astype(np.float64).copy()
    orig_m = orig_st.mean(0)
    for p in placements:
        i_dst = int(round(p["t"] * sr))
        i_src = int(round(p["srcT"] * sr))
        n_seg = int(round(p["dur"] * sr))
        if not p.get("anchor"):
            idx_lock, wc = fine_lag(orig_m[i_src:i_src + 2 * sr], orig_m, i_dst, sr=sr, win_s=2.0, search_ms=50)
            if wc > 0.15:
                i_dst = idx_lock
        n_seg = min(n_seg, out.shape[1] - i_dst, orig_st.shape[1] - i_src)
        if i_dst < 0 or i_src < 0 or n_seg <= sr:
            continue
        ov = orig_st[:, i_src:i_src + n_seg].astype(np.float64)
        g = float(p["gain"])
        if p.get("anchor"):
            fade_in, fade_out = int(anchor_fade_in * sr), int(1.1 * sr)
            env = np.ones(n_seg, dtype=np.float64)
            fi, fo = min(fade_in, n_seg // 3), min(fade_out, n_seg // 3)
            if fi > 0:
                env[:fi] = 0.5 - 0.5 * np.cos(np.linspace(0, math.pi, fi))
            if fo > 0:
                env[-fo:] = 0.5 + 0.5 * np.cos(np.linspace(0, math.pi, fo))
            out[:, i_dst:i_dst + n_seg] = out[:, i_dst:i_dst + n_seg] + g * env[None, :] * ov
        else:
            out[:, i_dst:i_dst + n_seg] = _dj_blend_overlay(
                out[:, i_dst:i_dst + n_seg], ov, sr=sr, gain=g, fade_s=1.3, duck_db=4.5, widen=1.15, hp_fc=190.0
            )
    if wet > 0:
        ir = make_ir(sr)
        out = out + wet * np.stack([convolve(out[c], ir[c]) for c in range(2)])
    if eq_curve:
        out = apply_eq_curve(out, eq_curve, sr=sr)
    elif eq_tilt < -0.5:
        out = apply_eq_tilt(out, eq_tilt, sr=sr)
    return out


def find_best_mix_in(out_tail_fb, out_tail_ch, tgt_fb, tgt_ch, t_min, t_max, xf_s=5.0):
    """Best time in target `[t_min, t_max]` to mix in against `out_tail`: (t_sec, score, chroma, bass, conf) or None."""
    hop = 256
    mf = out_tail_fb.shape[1]
    oa, ob = onset_curve(out_tail_fb), onset_curve(tgt_fb)
    if len(ob) < len(oa) or mf < 10:
        return None
    n_fft = 1 << int(math.ceil(math.log2(len(ob) * 2)))
    cc = np.fft.irfft(np.fft.rfft(ob, n_fft) * np.conj(np.fft.rfft(oa, n_fft)), n_fft)[: len(ob) - len(oa) + 1]
    med = float(np.median(np.abs(cc))) + 1e-9
    k_lo = max(0, int(t_min * ASR / hop))
    k_hi = min(len(cc), min(tgt_fb.shape[1], tgt_ch.shape[1]) - mf + 1, int(t_max * ASR / hop))
    if k_hi <= k_lo:
        return None
    min_sep = int(1.5 * ASR / hop)
    peaks = []
    for rel in np.argsort(cc[k_lo:k_hi])[::-1]:
        if len(peaks) >= 16:
            break
        k = k_lo + int(rel)
        conf = float(cc[k]) / med
        if conf < 3.5:
            break
        if all(abs(k - p[0]) >= min_sep for p in peaks):
            c_cos = float(np.mean(np.sum(out_tail_ch * tgt_ch[:, k:k + mf], axis=0)))
            bass_c = correlation(out_tail_fb[:6], tgt_fb[:6, k:k + mf])
            sc = 0.45 * c_cos + 0.35 * bass_c + 0.20 * min(1.0, conf / 10.0)
            peaks.append((k, k * hop / ASR, sc, c_cos, bass_c, conf))
    if not peaks:
        return None
    best = max(peaks, key=lambda x: x[2])
    return best[1:]


def find_best_transition(a_fb, a_ch, b_fb, b_ch, a_out_lo, a_out_hi, b_in_lo, b_in_hi, xf_s=5.0):
    """Best `(t_out, t_in, score, chroma, bass, conf)` between two tracks over `xf_s` overlap."""
    hop = 256
    mf = int(xf_s * ASR / hop)
    max_t = min(a_fb.shape[1], a_ch.shape[1]) * hop / ASR - xf_s
    if a_out_hi < a_out_lo or max_t <= a_out_lo:
        return None
    best = None
    for t_out in np.arange(a_out_lo, min(a_out_hi, max_t) + 0.01, 2.5):
        k = int(round(float(t_out) * ASR / hop))
        m = find_best_mix_in(a_fb[:, k:k + mf], a_ch[:, k:k + mf], b_fb, b_ch, b_in_lo, b_in_hi, xf_s)
        if m and (not best or m[1] > best[2]):
            best = (float(t_out), m[0], m[1], m[2], m[3], m[4])
    return best


def dj_crossfade(seg_a, seg_b, xf_s=5.0, sr=SR):
    """3-band bass-swap DJ crossfade with +/-50 ms beat/phase micro-lock."""
    xf = min(int(xf_s * sr), seg_a.shape[1] // 2, seg_b.shape[1] // 2)
    if xf < sr:
        return np.concatenate([seg_a, seg_b], axis=1).astype(np.float32)
    a_tail_m = seg_a.mean(0)[-xf:]
    b_head_m = seg_b.mean(0)[:xf + int(0.1 * sr)]
    idx_b, wc = fine_lag(a_tail_m[:min(xf, 2 * sr)], b_head_m, int(0.05 * sr),
                         sr=sr, win_s=min(2.0, xf / sr), search_ms=50)
    if wc > 0.15 and 0 < idx_b and idx_b + xf < seg_b.shape[1]:
        seg_b = seg_b[:, idx_b:]
    a_ov = seg_a[:, -xf:].astype(np.float64)
    b_ov = seg_b[:, :xf].astype(np.float64)
    a_hi = highpass_stereo(a_ov, sr=sr, fc=200.0)
    b_hi = highpass_stereo(b_ov, sr=sr, fc=200.0)
    a_lo, b_lo = a_ov - a_hi, b_ov - b_hi
    t = np.linspace(0.0, 1.0, xf, dtype=np.float64)[None, :]
    w_hi_b, w_hi_a = np.sin(0.5 * math.pi * t), np.cos(0.5 * math.pi * t)
    u = np.clip((t - 0.40) / 0.20, 0.0, 1.0)
    w_lo_b = 0.5 - 0.5 * np.cos(math.pi * u)
    w_lo_a = 1.0 - w_lo_b
    blend = (a_hi * w_hi_a + b_hi * w_hi_b) + (a_lo * w_lo_a + b_lo * w_lo_b)
    return np.concatenate([seg_a[:, :-xf], blend.astype(np.float32), seg_b[:, xf:]], axis=1)


def stitch_dj_extended(clip_st, full_st, off, sr=SR):
    """Integrate `clip_st` seamlessly into its beat-locked home `off` inside `full_st` (0..END)."""
    clip_rms = float(np.sqrt((clip_st ** 2).mean())) or 0.1
    full_rms = float(np.sqrt((full_st ** 2).mean())) or 1.0
    gain = max(0.25, min(4.0, clip_rms / full_rms))
    full_s = (full_st * gain).astype(np.float32)
    c_m, f_m = clip_st.mean(0), full_s.mean(0)
    N_c, N_f = clip_st.shape[1], full_s.shape[1]
    dur_c, dur_f = N_c / sr, N_f / sr

    # Entry seam: full_s[:off] -> clip_st
    if off < 3.0:
        out, clip_off = clip_st.astype(np.float32), 0.0
    else:
        idx_in, wc_in = fine_lag(c_m[:min(2 * sr, N_c)], f_m, int(off * sr), sr=sr, win_s=min(1.0, dur_c * 0.5), search_ms=100)
        if wc_in >= 0.35 and idx_in >= int(0.8 * sr) and idx_in + int(0.6 * sr) <= N_f:
            xf = int(0.6 * sr)
            t_r = np.linspace(0.0, 1.0, xf, dtype=np.float32)[None, :]
            seam1 = full_s[:, idx_in:idx_in + xf] * (1.0 - t_r) + clip_st[:, :xf] * t_r
            out = np.concatenate([full_s[:, :idx_in], seam1, clip_st[:, xf:]], axis=1)
            clip_off = idx_in / sr
        else:
            xf_in = min(2.5, off * 0.5, dur_c * 0.25)
            i_in_dj = min(N_f, max(int(2 * sr), int((off + xf_in) * sr)))
            head = full_s[:, :i_in_dj]
            out = dj_crossfade(head, clip_st, xf_s=xf_in, sr=sr)
            clip_off = max(0.0, (head.shape[1] - int(xf_in * sr)) / sr)

    # Exit seam: out -> full_s[off + dur_c:]
    off_end = off + dur_c
    rem = dur_f - off_end
    if rem >= 3.0:
        win_e = min(2 * sr, N_c)
        approx_end = int((off_end - win_e / sr) * sr)
        idx_out, wc_out = fine_lag(c_m[-win_e:], f_m, approx_end, sr=sr, win_s=min(1.0, dur_c * 0.5), search_ms=100)
        end_idx = idx_out + win_e
        if wc_out >= 0.35 and int(0.6 * sr) < end_idx < N_f - int(1.0 * sr):
            xf = min(int(0.6 * sr), out.shape[1] // 4, (N_f - end_idx) // 2)
            t_r = np.linspace(0.0, 1.0, xf, dtype=np.float32)[None, :]
            seam2 = out[:, -xf:] * (1.0 - t_r) + full_s[:, end_idx - xf:end_idx] * t_r
            out = np.concatenate([out[:, :-xf], seam2, full_s[:, end_idx:]], axis=1)
        else:
            xf_out = min(2.5, rem * 0.5, dur_c * 0.25)
            i_out_dj = max(0, min(N_f - int(2 * sr), int((off_end - xf_out) * sr)))
            out = dj_crossfade(out, full_s[:, i_out_dj:], xf_s=xf_out, sr=sr)
    return out.astype(np.float32), float(clip_off)


def extract_clip_residual(clip_st, dry_st, sr=SR):
    """Extract genuine added SFX bursts or sustained instrumental accompaniment from `clip_st` vs `dry_st`."""
    N = min(clip_st.shape[1], dry_st.shape[1])
    if N < 4 * sr:
        return None
    w_lock = min(2 * sr, N // 2)
    idx, wc = fine_lag(clip_st.mean(0)[:w_lock], dry_st.mean(0)[:N], 0, sr=sr, win_s=w_lock / sr, search_ms=120)
    if wc < 0.30:
        return None
    c_seg = clip_st[:, :N - idx].astype(np.float64)
    d_seg = dry_st[:, idx:N].astype(np.float64)
    M = c_seg.shape[1]
    if M < 4 * sr:
        return None
    eq = measure_eq_curve(c_seg.mean(0), d_seg.mean(0), sr=sr)
    if eq:
        d_seg = apply_eq_curve(d_seg, eq, sr=sr)
    cm, dm = c_seg.mean(0), d_seg.mean(0)
    a = max(0.2, min(5.0, float(np.dot(cm, dm) / (np.dot(dm, dm) + 1e-12))))
    raw = c_seg - a * d_seg

    # Clean STFT soft Wiener residual masking
    n_fft, hop = 2048, 512
    win = np.hanning(n_fft).astype(np.float64)
    res = np.zeros_like(raw)
    wsum = np.zeros(M, dtype=np.float64)
    n_fr = 1 + (M - n_fft) // hop
    if n_fr < 4:
        return None
    idx_f = np.arange(n_fft)[None, :] + np.arange(n_fr)[:, None] * hop
    for ch_i in range(2):
        R_stft = np.fft.rfft(raw[ch_i][idx_f] * win, axis=1)
        C_stft = np.fft.rfft(c_seg[ch_i][idx_f] * win, axis=1)
        rho = (np.abs(R_stft) ** 2) / (np.abs(C_stft) ** 2 + 1e-12)
        mask = np.clip((rho - 0.28) / 0.45, 0.0, 1.0) ** 1.5
        frames = np.fft.irfft(R_stft * mask, n_fft) * win
        for f_i in range(n_fr):
            s0 = f_i * hop
            res[ch_i, s0:s0 + n_fft] += frames[f_i]
            if ch_i == 0:
                wsum[s0:s0 + n_fft] += win ** 2
    wsum = np.maximum(wsum, 1e-6)
    res /= wsum[None, :]
    clip_rms = float(np.sqrt((c_seg ** 2).mean())) or 1e-6
    res_rms = float(np.sqrt((res ** 2).mean()))
    if res_rms / clip_rms < 0.14:
        return None

    # Classify discrete SFX bursts vs sustained instrumental accompaniment
    win_e = max(1, int(0.10 * sr))
    res_m = res.mean(0)
    env = np.sqrt(np.convolve(res_m ** 2, np.ones(win_e) / win_e, mode="same"))
    active = env > 0.18 * clip_rms
    duty = float(np.mean(active))
    if duty < 0.45:
        segs, in_seg, s_on = [], False, 0
        for i, v in enumerate(active):
            if v and not in_seg:
                in_seg, s_on = True, i
            elif not v and in_seg:
                in_seg = False
                segs.append([s_on, i])
        if in_seg:
            segs.append([s_on, len(active)])
        merged = []
        for s in segs:
            if merged and s[0] - merged[-1][1] < int(0.30 * sr):
                merged[-1][1] = s[1]
            else:
                merged.append(s)
        events = []
        pad, fade = int(0.08 * sr), int(0.025 * sr)
        for s0, s1 in merged:
            dur_ev = (s1 - s0) / sr
            if 0.20 <= dur_ev <= 3.5:
                i0, i1 = max(0, s0 - pad), min(M, s1 + pad)
                ev = res[:, i0:i1].astype(np.float32).copy()
                f_n = min(fade, ev.shape[1] // 3)
                if f_n > 0:
                    ev[:, :f_n] *= np.linspace(0.0, 1.0, f_n, dtype=np.float32)[None, :]
                    ev[:, -f_n:] *= np.linspace(1.0, 0.0, f_n, dtype=np.float32)[None, :]
                events.append((float(np.sqrt((ev ** 2).mean())), i0 / sr, ev))
        if not events:
            return None
        events.sort(key=lambda x: x[0], reverse=True)
        return {"kind": "sfx", "events": [{"tClip": t_c, "audio": ev} for _, t_c, ev in events[:4]]}

    # Sustained accompaniment: verify tonal harmonicity before using
    ratio = max(1, int(round(sr / ASR)))
    ch_res = chroma_features(res_m[::ratio])
    if float(np.mean(np.max(ch_res, axis=0))) < 0.42:
        return None
    return {"kind": "accomp", "audio": highpass_stereo(res, sr=sr, fc=160.0).astype(np.float32)}


def estimate_beat_sec(orig11):
    """Estimate primary beat period (seconds, 0.35..0.75 s = 80..170 BPM) via onset autocorrelation."""
    ob = onset_curve(band_features(orig11))
    hop = 256
    n = len(ob)
    if n < 64:
        return 0.5
    nfft = 1 << int(math.ceil(math.log2(n * 2)))
    ac = np.fft.irfft(np.abs(np.fft.rfft(ob, nfft)) ** 2, nfft)[:n]
    lo = max(1, int(0.35 * ASR / hop))
    hi = min(n - 1, int(0.75 * ASR / hop))
    if hi <= lo:
        return 0.5
    return float((lo + int(np.argmax(ac[lo:hi]))) * hop / ASR)


def dj_club_master(x_st, sr=SR, sub_db=2.4, air_db=1.2, width=1.24, punch_db=2.2):
    """Club-grade master polish: tight mono sub-bass (<150 Hz), crisp air, wider stereo stage, and bus glue."""
    n = x_st.shape[1]
    if n <= 0:
        return x_st
    out = x_st.astype(np.float64).copy()
    in_rms = float(np.sqrt(np.mean(out ** 2))) or 1.0
    nfft = 1 << int(math.ceil(math.log2(max(2, n))))
    f = np.fft.rfftfreq(nfft, 1.0 / sr)
    g_sub = 10.0 ** (sub_db / 20.0)
    g_air = 10.0 ** (air_db / 20.0)
    h_sub = 1.0 + (g_sub - 1.0) * (1.0 / (1.0 + (f / 115.0) ** 4)) * (f ** 2 / (f ** 2 + 28.0 ** 2))
    h_air = 1.0 + (g_air - 1.0) * ((f / 7500.0) ** 2 / (1.0 + (f / 7500.0) ** 2)) * (1.0 / (1.0 + (f / 17000.0) ** 4))
    h_eq = h_sub * h_air
    for c in range(2):
        out[c] = np.fft.irfft(np.fft.rfft(out[c], nfft) * h_eq, nfft)[:n]
    hi = highpass_stereo(out, sr=sr, fc=150.0)
    lo = out - hi
    lm = 0.5 * (lo[0] + lo[1])
    lo_mono = np.stack([lm, lm])
    hm, hs = 0.5 * (hi[0] + hi[1]), 0.5 * (hi[0] - hi[1])
    out = lo_mono + np.stack([hm + width * hs, hm - width * hs])
    out = apply_master_character(out.astype(np.float32), {"width": 1.0, "punchDb": punch_db}, sr=sr).astype(np.float64)
    out_rms = float(np.sqrt(np.mean(out ** 2))) or 1.0
    return (out * (in_rms / out_rms)).astype(np.float32)


def add_pingpong_throw(x_st, ov_tail, end_idx, beat_s, sr=SR):
    """Throw 3 tempo-synced stereo ping-pong dub echoes off the end of an overlay phrase."""
    n_t = ov_tail.shape[1]
    if n_t < int(0.3 * sr):
        return
    m = _bandpass_mono(ov_tail.mean(0), sr, 350.0, 4200.0)
    fade = min(int(0.15 * sr), n_t // 3)
    if fade > 4:
        m[:fade] *= np.linspace(0.0, 1.0, fade)
        m[-fade:] *= np.linspace(1.0, 0.0, fade)
    d_samp = int(round(beat_s * sr))
    for k, (g, pan_l, pan_r, fc_hi) in enumerate([
        (0.46, 0.85, 0.25, 3400.0),
        (0.28, 0.25, 0.85, 2300.0),
        (0.15, 0.80, 0.30, 1600.0),
    ], start=1):
        i_d = end_idx - n_t + k * d_samp
        if i_d < 0 or i_d + n_t > x_st.shape[1]:
            continue
        rep = _bandpass_mono(m, sr, 350.0, fc_hi) * g
        x_st[0, i_d:i_d + n_t] += (rep * pan_l).astype(np.float32)
        x_st[1, i_d:i_d + n_t] += (rep * pan_r).astype(np.float32)


# ---------------------------------------------------------------- DJ mix: vocals layered on the song's own sections
# A layer is only ever the vocal stem (no drums or bass, so the beat never changes), from a part of the song whose chords
# match the host section beat for beat, sample-locked on a steady beat grid, ending exactly where the host section
# ends, so the song's own change covers the exit. Nothing qualifies -> no DJ mix rather than a forced one.

HOP = 256
FPS = ASR / HOP
_DEMUCS = None


def separate_stems(x_st, sr=SR):
    """Demucs (htdemucs) split of (2, N) 44.1 kHz audio -> {drums, bass, other, vocals}: (2, N) float32, or None."""
    global _DEMUCS
    os.environ.setdefault("HF_HUB_VERBOSITY", "error")  # the model comes from Hugging Face; no login needed or wanted
    try:
        import torch
        from demucs.apply import apply_model
        from demucs.pretrained import get_model
    except Exception as e:
        log("  stem split unavailable:", e)
        return None
    if _DEMUCS is None:
        _DEMUCS = get_model("htdemucs")
        _DEMUCS.eval()
    dev = "cuda" if torch.cuda.is_available() else "cpu"
    wav = torch.from_numpy(np.ascontiguousarray(x_st, dtype=np.float32))
    ref = wav.mean(0)
    mu, sd = float(ref.mean()), float(ref.std()) + 1e-8
    with torch.no_grad():
        est = apply_model(_DEMUCS, ((wav - mu) / sd)[None], device=dev, split=True, overlap=0.25, progress=False)[0]
    est = (est * sd + mu).cpu().numpy().astype(np.float32)
    if dev == "cuda":
        torch.cuda.empty_cache()
    return {name: est[i] for i, name in enumerate(_DEMUCS.sources)}


def track_beats(onset, period, tight=400.0):
    """Dynamic-programming beat tracker (Ellis 2007): beat frame indices along `onset`."""
    o = np.maximum(onset, 0.0)
    o = o / (o.std() + 1e-9)
    n = len(o)
    offs = np.arange(max(1, int(round(period / 2))), int(round(2 * period)) + 1)
    cost = -tight * np.log(offs / period) ** 2
    score = o.copy()
    back = np.full(n, -1)
    for i in range(int(offs[0]), n):
        js = i - offs
        ok = js >= 0
        c = score[js[ok]] + cost[ok]
        k = int(np.argmax(c))
        if c[k] > 0:
            score[i] = o[i] + c[k]
            back[i] = js[ok][k]
    p = int(round(period))
    i = n - 1 - p + int(np.argmax(score[n - 1 - p:]))
    beats = []
    while i >= 0:
        beats.append(i)
        i = back[i]
    return np.array(beats[::-1], dtype=int)


def tempo_period(onset):
    """Beat period in frames from onset autocorrelation, with a log-normal prior around 110 BPM."""
    o = np.maximum(onset, 0.0)
    o = o - o.mean()
    n = len(o)
    nfft = 1 << int(math.ceil(math.log2(2 * n)))
    ac = np.fft.irfft(np.abs(np.fft.rfft(o, nfft)) ** 2, nfft)[:n]
    lo, hi = int(FPS * 60 / 145), int(FPS * 60 / 60)  # fast songs count in half-time: bars stay bar-sized
    lags = np.arange(lo, hi)
    bpm = 60 * FPS / lags
    w = np.exp(-0.5 * (np.log2(bpm / 110.0) / 0.8) ** 2)
    k = int(np.argmax(ac[lo:hi] * w))
    # parabolic refinement for a fractional period
    if 0 < k < len(lags) - 1:
        a, b, c = ac[lo + k - 1], ac[lo + k], ac[lo + k + 1]
        d = 0.5 * (a - c) / (a - 2 * b + c + 1e-12)
        return float(lags[k] + max(-0.5, min(0.5, d)))
    return float(lags[k])


def steady_grid(onset, beats):
    """Studio songs sit on a click: fit one constant-tempo grid to the rhythm itself (tempo and phase that line up
    the most onsets). Kept only if the tracked beats agree with it (on the beat or the offbeat), so songs whose
    tempo really moves keep their tracked beats."""
    o = np.maximum(onset, 0.0)
    n = len(o)
    P0 = float(np.median(np.diff(beats)))
    best = (-1.0, P0, 0.0)
    for P in np.linspace(0.98 * P0, 1.02 * P0, 161):
        k = np.arange(int((n - 1 - P) / P) + 1)
        phis = np.arange(0.0, P, 0.5)
        idx = np.round(phis[:, None] + k[None, :] * P).astype(int)
        sc = o[np.minimum(idx, n - 1)].sum(1)
        j = int(np.argmax(sc))
        if sc[j] > best[0]:
            best = (float(sc[j]), float(P), float(phis[j]))
    _, P, phi = best
    rel = ((beats - phi) / P) % 1.0
    on_grid = np.minimum(rel, 1 - rel) < 0.15
    off_grid = np.abs(rel - 0.5) < 0.15
    agree = float(np.mean(on_grid | off_grid))
    if agree < 0.8:
        return beats, False
    grid = phi + P * np.arange(int((n - 1 - phi) / P) + 1)
    return np.round(grid).astype(int), True


def beat_sync(feat, beats):
    """Average (d, frames) features over each beat interval -> (d, n_beats - 1)."""
    out = np.empty((feat.shape[0], len(beats) - 1))
    for i in range(len(beats) - 1):
        a, b = beats[i], max(beats[i] + 1, beats[i + 1])
        out[:, i] = feat[:, a:b].mean(1)
    return out


def rms_frames(x11):
    n = 1 + (len(x11) - 1024) // HOP
    idx = np.arange(1024)[None, :] + HOP * np.arange(n)[:, None]
    return np.sqrt((x11[idx] ** 2).mean(1))[None, :]


def unit(v, axis=0):
    return v / (np.linalg.norm(v, axis=axis, keepdims=True) + 1e-9)


def analyze(full_st, stems, sr=SR):
    """Beat grid, bar grid and per-beat features of the song and its stems."""
    mono = lambda st: _downsample_to_asr(st.mean(0), sr)
    drums11 = mono(stems["drums"])
    inst11 = mono(stems["bass"] + stems["other"])
    voc11 = mono(stems["vocals"])
    full11 = mono(full_st)
    on_d = onset_curve(band_features(drums11))
    on_f = onset_curve(band_features(full11))
    onset = np.maximum(on_d, 0) / (on_d.std() + 1e-9) + 0.5 * np.maximum(on_f, 0) / (on_f.std() + 1e-9)
    period = tempo_period(onset)
    beats = track_beats(onset, period)
    n_fr = len(onset)
    beats, steady = steady_grid(onset, beats)
    log(f"  beat grid: {'steady' if steady else 'tracked (tempo moves)'}")
    ch_inst = chroma_features(inst11, smooth=1)
    ch_voc = chroma_features(voc11, smooth=1)
    m = min(n_fr, ch_inst.shape[1], ch_voc.shape[1])
    beats = beats[beats < m - 1]
    f = {
        "inst": unit(beat_sync(ch_inst[:, :m], beats)),
        "voc": unit(beat_sync(ch_voc[:, :m], beats)),
        "voc_e": beat_sync(rms_frames(voc11)[:, :m], beats)[0],
        "inst_e": beat_sync(rms_frames(inst11)[:, :m], beats)[0],
        "drum_e": beat_sync(rms_frames(drums11)[:, :m], beats)[0],
        "full_e": beat_sync(rms_frames(full11)[:, :m], beats)[0],
        "bands": beat_sync(band_features(full11)[:, :m], beats),
        "kick": beat_sync(band_features(drums11, bands=8)[:2, :m], beats).sum(0),
    }
    nb = len(beats) - 1
    # downbeat phase: chords change and kicks land on beat 1
    chg = np.r_[0.0, 1.0 - np.sum(f["inst"][:, 1:] * f["inst"][:, :-1], axis=0)]
    kz = (f["kick"] - f["kick"].mean()) / (f["kick"].std() + 1e-9)
    cz = (chg - chg.mean()) / (chg.std() + 1e-9)
    phase = int(np.argmax([np.mean(cz[p::4]) + 0.5 * np.mean(kz[p::4]) for p in range(4)]))
    bars = np.arange(phase, nb - 3, 4)  # beat index of each bar's beat 1
    t_beats = beats * HOP / ASR
    return {"beats": beats, "t": t_beats, "f": f, "bars": bars, "period_s": period / FPS, "nb": nb}


def sections(A):
    """Section boundaries (bar indices) from a bar-level self-similarity novelty curve."""
    f, bars = A["f"], A["bars"]
    nbar = len(bars)
    vg = A["f"]["voc_e"]
    vthr = 0.25 * np.percentile(vg, 90)
    bz = (f["bands"] - f["bands"].mean(1, keepdims=True)) / (f["bands"].std(1, keepdims=True) + 1e-9)
    feats = []
    for b in bars:
        s = slice(b, b + 4)
        feats.append(np.r_[
            unit(f["inst"][:, s].mean(1)) * 1.0,
            unit(bz[:, s].mean(1)) * 1.0,
            [2.0 * np.mean(vg[s] > vthr)],
            [np.log1p(f["drum_e"][s].mean() / (np.median(f["drum_e"]) + 1e-9))],
        ])
    X = np.array(feats)
    X = (X - X.mean(0)) / (X.std(0) + 1e-9)
    X = unit(X, axis=1)
    S = X @ X.T
    K = 4
    g = np.exp(-0.5 * (np.arange(-K, K) + 0.5) ** 2 / (K * 0.6) ** 2)
    ker = np.outer(g, g) * np.outer(np.sign(np.arange(-K, K) + 0.5), np.sign(np.arange(-K, K) + 0.5))
    Sp = np.pad(S, K, mode="edge")
    nov = np.array([np.sum(Sp[i:i + 2 * K, i:i + 2 * K] * ker) for i in range(nbar)])
    nov = np.maximum(nov, 0)
    thr = np.median(nov) + 0.4 * nov.std()
    bounds = [0]
    for i in range(2, nbar - 2):
        if nov[i] >= thr and nov[i] == nov[max(0, i - 2):i + 3].max() and i - bounds[-1] >= 4:
            bounds.append(i)
    if nbar - bounds[-1] < 4 and len(bounds) > 1:
        bounds.pop()
    bounds.append(nbar)
    return bounds, nov


def find_layers(A, bounds, skip=None, max_layers=3):
    """Score host-section x source-offset layer candidates. Overlay = the source's vocal stem only."""
    f, bars, t = A["f"], A["bars"], A["t"]
    nb, nbar = A["nb"], len(bars)
    v = f["voc_e"]
    v_thr = 0.25 * np.percentile(v, 90)
    v_on = v > v_thr
    full_e = f["full_e"]
    vc = f["voc"] - f["voc"][:, v_on].mean(1, keepdims=True)
    vc = unit(vc)
    cands = []
    secs = list(zip(bounds[:-1], bounds[1:]))
    for si, (h0, h1) in enumerate(secs):
        L = h1 - h0
        for k in sorted({min(L, 16), min(L, 8), min(L, 4)}, reverse=True):
            if k < 4:
                continue
            a0 = h1 - k  # a layer always ends where the host's section ends (its exit is masked by the change)
            hb0, hb1 = bars[a0], bars[a0] + 4 * k
            if hb1 > nb:
                continue
            t0, t1 = t[hb0], t[min(hb1, len(t) - 1)]
            if skip and not (t1 <= skip[0] or t0 >= skip[1]):
                continue
            # exit masked: the next section is at least as full, or the song ends
            if h1 < nbar:
                nxt = full_e[bars[h1]:bars[h1] + 8].mean()
                prv = full_e[hb1 - 8:hb1].mean()
                if nxt < 0.85 * prv:
                    continue
            for s0 in range(0, nbar - k + 1):
                if abs(s0 - a0) < k:
                    continue
                sb0 = bars[s0]
                sb1 = sb0 + 4 * k
                if sb1 > nb:
                    continue
                hs, ss = slice(hb0, hb1), slice(sb0, sb1)
                inst = np.sum(f["inst"][:, hs] * f["inst"][:, ss], axis=0)
                inst_bar = inst.reshape(k, 4).mean(1)
                src_v = v_on[ss].mean()
                if inst.mean() < 0.80 or inst_bar.min() < 0.62 or src_v < 0.40:
                    continue
                both = v_on[hs] & v_on[ss]
                clash = both.mean()
                same = float(np.mean(np.sum(vc[:, hs] * vc[:, ss], axis=0)[both])) if both.sum() >= 4 else 0.0
                if same > 0.6:
                    continue  # the same melody again: doubling, not a new layer
                # the source vocal against the host's chords (it fit its own; must fit here too)
                cons = float(np.mean(np.sum(f["voc"][:, ss] * f["inst"][:, hs], axis=0)[v_on[ss]]))
                cons_own = float(np.mean(np.sum(f["voc"][:, ss] * f["inst"][:, ss], axis=0)[v_on[ss]]))
                if cons < cons_own - 0.06:
                    continue
                host_quiet = 1.0 - v_on[hs].mean()
                score = (inst.mean() + 0.5 * inst_bar.min() + 0.25 * src_v + 0.3 * host_quiet - 0.45 * clash
                         + 0.5 * (cons - cons_own) + 0.04 * k / 4)
                cands.append({"score": score, "h0": a0, "k": k, "s0": s0, "inst": inst.mean(), "instMin": inst_bar.min(),
                              "srcV": src_v, "clash": clash, "same": same, "cons": cons - cons_own, "t0": t0, "t1": t1,
                              "src_t0": t[sb0], "sec": si})
    cands.sort(key=lambda c: c["score"], reverse=True)
    chosen = []
    for c in cands:
        if len(chosen) >= max_layers:
            break
        if any(not (c["h0"] + c["k"] + 4 <= q["h0"] or q["h0"] + q["k"] + 4 <= c["h0"]) for q in chosen):
            continue
        if any(abs(c["s0"] - q["s0"]) < 4 for q in chosen):
            continue  # vary the material
        chosen.append(c)
    return sorted(chosen, key=lambda c: c["h0"])


def _env(x_m, sr, win_s=0.05):
    w = max(8, int(win_s * sr))
    c = np.concatenate([[0.0], np.cumsum(x_m.astype(np.float64) ** 2)])
    e = np.sqrt(np.maximum(0.0, (c[w:] - c[:-w]) / w))
    return np.pad(e, (w // 2, len(x_m) - len(e) - w // 2), mode="edge")


def render_layers(full_st, stems, A, layers, sr=SR):
    """Club-master the song, then add each layer's source vocal, sample-locked on the drums, entering with its
    pickup and leaving with its last word (plus an echo-out), host vocal tucked 3 dB while both sing."""
    out = dj_club_master(full_st, sr=sr, sub_db=2.4, air_db=1.2, width=1.24, punch_db=2.2).astype(np.float64)
    voc = stems["vocals"].astype(np.float64)
    voc_m = voc.mean(0)
    env = _env(voc_m, sr)
    thr = 0.18 * float(np.percentile(env, 90))
    active = env > thr
    lead = float(np.median(env[active])) if active.any() else 1e-3
    inst = (stems["drums"] + stems["bass"] + stems["other"]).mean(0)
    t, bars = A["t"], A["bars"]
    beat_n = int(round(A["period_s"] * sr))
    ir = make_ir(sr, rt60=1.5, predelay=0.022)
    placed = 0
    for L in layers:
        hb0, sb0, nbt = bars[L["h0"]], bars[L["s0"]], 4 * L["k"]
        i_h, i_s = int(round(t[hb0] * sr)), int(round(t[sb0] * sr))
        lk, wc = fine_lag(inst[i_s:i_s + 4 * sr], inst, i_h, sr=sr, win_s=4.0, search_ms=50)
        off = (lk - i_s) if wc >= 0.3 else (i_h - i_s)  # beat grid alone when the instrumentals differ too much
        e = min(nbt, len(t) - 1 - max(hb0, sb0))
        drift = (t[sb0 + e] - t[sb0]) - (t[hb0 + e] - t[hb0])
        log(f"   layer @{t[hb0]:.1f}s <- {t[sb0]:.1f}s  {L['k']} bars  lock {wc:.2f} drift {drift * 1000:.0f} ms")
        if abs(drift) > 0.03:
            log("   skipped: tempo drifts between the two parts")
            continue
        s0 = i_s
        s1 = int(round(t[min(sb0 + nbt, len(t) - 1)] * sr))
        # pickup: a phrase that starts before the bar line comes in with its first word
        quiet = int(0.12 * sr)
        fi = int(0.04 * sr)
        if active[max(0, s0 - int(0.08 * sr)):s0].any():
            j = s0
            while j > s0 - 2 * beat_n and j > quiet and active[j - quiet:j].any():
                j -= int(0.01 * sr)
            if j > s0 - 2 * beat_n:
                s0 = j  # a pickup into the bar: start on its first word
            else:
                fi = beat_n  # mid-line at the bar: swell in over a beat instead of cutting in mid-word
        # exit: finish the last word, then echo it out
        echo = False
        if active[s1 - int(0.08 * sr):s1].any():
            j = s1
            while j < s1 + 2 * beat_n and j + quiet < len(active) and active[j:j + quiet].any():
                j += int(0.01 * sr)
            echo = j >= s1 + 2 * beat_n
            s1 = j
        s0, s1 = max(0, s0), min(voc.shape[1], s1, out.shape[1] - off)
        ov = highpass_stereo(voc[:, s0:s1], sr=sr, fc=140.0)
        n = ov.shape[1]
        fo = int((0.5 * beat_n) if echo else 0.05 * sr)
        ramp = np.ones(n)
        ramp[:fi] = np.linspace(0, 1, fi)
        ramp[-fo:] = np.cos(np.linspace(0, math.pi / 2, fo)) ** 2
        seg_act = active[s0:s1]
        lvl = float(np.median(env[s0:s1][seg_act])) if seg_act.any() else lead
        g = max(0.5, min(2.0, lead / (lvl + 1e-9))) * (0.72 if L["clash"] > 0.35 else 0.88)
        ov = ov * ramp[None, :] * g
        wet = np.stack([convolve(ov[c], ir[c]) for c in range(2)])
        ov = ov + 0.16 * wet
        d0 = s0 + off
        if L["clash"] > 0.2:  # tuck the host vocal ~3 dB while the layer sings
            ov_env = np.clip(_env(ov.mean(0), sr, 0.15) / (thr * g + 1e-9), 0, 1)
            out[:, d0:d0 + n] -= 0.29 * stems["vocals"][:, d0:d0 + n] * ov_env[None, :]
        out[:, d0:d0 + n] += ov
        if echo:
            add_pingpong_throw(out, ov[:, -beat_n:].astype(np.float32), d0 + n, A["period_s"], sr=sr)
        placed += 1
    return out.astype(np.float32), placed


def compose_dj_upgrade(full_st, anchor_off=None, clip_dur=0.0, sr=SR):
    """The DJ mix: split stems, find the song's beat grid and sections, then layer vocals from elsewhere in the song
    over sections whose chords they fit, each ending where the host section ends. Returns (audio, layers) or (None, 0)."""
    if sr != SR or full_st.shape[1] < 45 * sr:  # Demucs works at 44.1 kHz; short songs have nothing to borrow
        return None, 0
    stems = separate_stems(full_st, sr)
    if stems is None:
        return None, 0
    A = analyze(full_st, stems, sr)
    bounds, nov = sections(A)
    log(f"  tempo {60 / A['period_s']:.1f} BPM, {len(A['bars'])} bars, sections at",
        [round(float(A["t"][A["bars"][b]]), 1) for b in bounds[:-1]])
    skip = (anchor_off - 1.5, anchor_off + clip_dur + 1.5) if anchor_off is not None and clip_dur > 0 else None
    layers = find_layers(A, bounds, skip=skip)
    for L in layers:
        log(f"  chosen: host {L['t0']:.1f}-{L['t1']:.1f}s <- vocal from {L['src_t0']:.1f}s  ({L['k']} bars, score {L['score']:.2f})")
    if not layers:
        return None, 0
    return render_layers(full_st, stems, A, layers, sr)


# ---------------------------------------------------------------- DJ mix: a person-made remix first
# The versions that sound best (Say It as the Shlohmo remix, Night Work as a 12M-view layered slowed edit) were made by
# people, not generated. So the DJ mix is the most-played remix or "overlapped" (song layered with itself) version on
# YouTube that Shazam confirms is this song, set to the edit's tempo. Only when there is none does the vocal-layer
# composer above try, and when nothing fits there's no DJ mix.

REMIX_RE = re.compile(r"\b(remix|rmx|flip|bootleg|rework|refix|vip|club mix|extended mix|overlap\w*|mashup)\b", re.I)
NOT_REMIX_RE = re.compile(r"\b(instrumental|karaoke|acapella|a cappella|8d|nightcore|bass ?boost\w*|1 ?hour|hours|"
                          r"cover|live|reaction|tutorial|piano|guitar|type beat)\b", re.I)


def song_names(rec):
    """The song's plain title and main artist for searching its remixes ("Wine Pon You", "Doja Cat")."""
    title = re.sub(r"\s*[\(\[][^\)\]]*[\)\]]", "", clean_base_title(rec.get("title") or "")).strip()
    title = re.split(r"\s+(?:ft\.?|feat\.?)\s+", title, flags=re.I)[0].strip()
    yt = names_from(rec.get("youtubeTitle") or "")
    artist = yt["artist"] if yt and norm(title) and norm(title) in norm(yt["title"]) else (rec.get("artist") or "")
    artist = re.split(r",|&|\s+x\s+|\s+(?:feat\.?|ft\.?)\s+", artist, flags=re.I)[0].strip()
    return title, artist


def remix_candidates(title, artist, S=1.0, exclude=()):
    """Remix / overlapped uploads of the song, best first: layered-with-itself versions, then plays, then the
    edit's direction (a slowed edit prefers slowed versions)."""
    nb = norm(title)
    if not nb:
        return []
    found = {}
    for q in (f"{title} {artist} remix", f"{title} {artist} overlapped", f"{title} remix"):
        check_cancel()
        try:
            data = json.loads(yt_dlp("--flat-playlist", "-J", f"ytsearch12:{q}", timeout=120))
        except Cancelled:
            raise
        except Exception as e:
            log("  remix search failed:", q, e)
            continue
        for e in data.get("entries") or []:
            vid, name, d = e.get("id"), e.get("title") or "", e.get("duration") or 0
            if not vid or vid in exclude or not 100 <= d <= 600:
                continue
            nn = norm(name)
            if nb not in nn or not REMIX_RE.search(name) or NOT_REMIX_RE.search(name):
                continue
            c = found.setdefault(vid, {"id": vid, "title": name, "views": 0})
            c["views"] = max(c["views"], e.get("view_count") or 0)  # some searches leave the count out
    out = []
    for c in found.values():
        name, nn = c["title"], norm(c["title"])
        score = math.log10(c["views"] + 10)
        if re.search(r"overlap", name, re.I) or nn.count(nb) >= 2:
            score += 2.0
        elif re.search(r"\sx\s|mashup", name, re.I):
            score -= 1.0  # mixed with another song
        slow, fast = bool(re.search(r"slowed", name, re.I)), bool(re.search(r"sped|speed ?up", name, re.I))
        if (S < 0.97 and slow) or (S > 1.03 and fast):
            score += 0.5
        elif (S < 0.97 and fast) or (S > 1.03 and slow):
            score -= 1.5
        out.append(c | {"score": round(score, 2)})
    return sorted(out, key=lambda c: c["score"], reverse=True)


def remix_is_song(path, title, work):
    """Shazam two slices: a remix has to come back as this song (any version of it)."""
    want = norm(title)
    for at in (45, 100):
        probe = work / "remix_probe.wav"
        run([FFMPEG, "-v", "error", "-y", "-ss", str(at), "-t", "15", "-i", str(path), str(probe)])
        t = (shazam(probe) or {}).get("track") or {}
        probe.unlink(missing_ok=True)
        got = norm(t.get("title"))
        if got and want in got:
            return True
    return False


def bpm_of(x11):
    return 60 * FPS / tempo_period(onset_curve(band_features(x11)))


def remix_speed(remix11, full11, S):
    """Speed for the remix so it moves like the edit. `full11` is the full song already at the edit's speed S.
    The same song at about its own tempo (overlapped / slowed versions) is set to the edit's exact tempo;
    a remix re-produced at a new tempo just gets the edit's speed change."""
    r = bpm_of(remix11) / bpm_of(full11) * S  # remix tempo vs the original song's
    while r < 0.75:
        r *= 2
    while r > 1.4:
        r /= 2
    return max(0.7, min(1.3, S / r if abs(r - 1) <= 0.2 else S))


def make_dj_mix(tid, work, rec, clip_dur, target_rms):
    """Write dj.m4a after the full song: a verified person-made remix if there is one, else layered vocals.
    Returns the fields to save (which remix, so a rebuild reuses it)."""
    full_p, dj_p = work / "full.m4a", work / "dj.m4a"
    if not full_p.exists() or rec.get("transition") or rec.get("megamix"):
        return {}
    update(tid, stepText="Making the DJ mix")
    S = float(rec.get("speed") or 1.0)
    title, artist = song_names(rec)
    full11 = load_audio(full_p)
    picks = [rec["djRemix"]] if rec.get("djRemix") else remix_candidates(title, artist, S, {rec.get("youtubeId")})[:4]
    for c in picks:
        check_cancel()
        f = None
        try:
            f = download_youtube(c["id"], work, name="remix")
            sp = c.get("speed")
            if sp is None:  # a new pick: it must be this song, and not just the original re-uploaded
                if not remix_is_song(f, title, work):
                    log(f"  remix skipped (Shazam says another song): {c['title']}")
                    continue
                sp = remix_speed(load_audio(f), full11, S)
                y11 = load_audio(f, ASR, 1, speed_filter(sp, sp))
                if clip_match(y11[len(y11) // 2: len(y11) // 2 + 20 * ASR], full11)[0] >= 0.80:
                    log(f"  remix skipped (same audio as the full song): {c['title']}")
                    continue
            encode_m4a(load_audio(f, SR, 2, speed_filter(sp, sp)), dj_p, target_rms)
            log(f"  DJ mix: {c['title']} at {sp:.3f}x")
            return {"djRemix": {"id": c["id"], "title": c["title"], "speed": round(sp, 4)}, "djLabel": c["title"]}
        except Cancelled:
            raise
        except Exception as e:
            log("  remix failed:", c.get("id"), e)
        finally:
            if f:
                f.unlink(missing_ok=True)
    if rec.get("layered") and dj_p.exists():
        return {"djRemix": None, "djLabel": ""}  # the edit's own layering, already rendered
    dj_p.unlink(missing_ok=True)
    try:
        y, n = compose_dj_upgrade(load_audio(full_p, SR, 2), anchor_off=rec.get("clipOffset"), clip_dur=clip_dur)
        if n:
            encode_m4a(y, dj_p, target_rms)
            log(f"  DJ mix: {n} vocal layers (no remix found)")
    except Cancelled:
        raise
    except Exception as e:
        log("  dj mix skipped:", e)
    return {"djRemix": None, "djLabel": ""}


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
        except Cancelled:
            raise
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
            check_cancel()
            r = RATES[idx]
            src = path
            if r != 1.0:
                src = work / "probe.wav"
                run([FFMPEG, "-v", "error", "-y", "-i", str(path), "-af",
                     f"aresample={SR},asetrate={SR * r:.3f},aresample={SR}", str(src)])
            res = shazam(src)
            check_cancel()
            track = res.get("track")
            if track:
                key, tnorm = track.get("key"), norm(track.get("title"))
                if skip_keys and (key in skip_keys or (tnorm and tnorm in skip_keys)):
                    if cancel_event.wait(0.4):
                        raise Cancelled()
                    continue
                m = (res.get("matches") or [{}])[0]
                S, P = edit_from_skew(r, m.get("timeskew"), m.get("frequencyskew"))
                log(f"  shazam: {track.get('subtitle')} - {track.get('title')} at x{r} -> S={S:.3f} P={P:.3f}")
                return {"track": track, "S": S, "P": P, "rateIdx": idx}
            if cancel_event.wait(0.4):
                raise Cancelled()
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


def itunes_cover(artist, title):
    """Official high-res (600x600) iTunes cover URL for `artist` + `title`, or None."""
    if not title:
        return None
    try:
        q = urllib.parse.urlencode({"term": f"{artist or ''} {title}".strip(), "entity": "song", "limit": 8})
        res = json.loads(http_get("https://itunes.apple.com/search?" + q, ua="Musify/1.0")).get("results") or []
    except Exception:
        return None
    want, wa = norm(title), norm(artist).split(" ")[0] if artist else ""
    pick = next((r for r in res if norm(r.get("trackName")) == want and want), None)
    if not pick and wa:
        pick = next((r for r in res if wa in norm(r.get("artistName"))), None)
    art = (pick or {}).get("artworkUrl100")
    return art.replace("100x100bb", "600x600bb") if art else None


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
        if want_title and not entry_relevant(e, f"{artist} {title}", {"title": title, "subtitle": artist}):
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
    sugg = [clean_text(s) for s in info.get("suggested") or []]
    sugg.sort(key=lambda s: 0 if len(s.split()) >= 2 else 1)
    qs += sugg  # TikTok's own search suggestion (multi-word specific phrases before 1-word tags)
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
    return out[:6]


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
        check_cancel()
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
    for S in np.arange(0.50, 1.51, 0.015):
        best = max(best, (probe(float(S)), float(S)))
    for S in np.arange(best[1] - 0.012, best[1] + 0.013, 0.003):
        best = max(best, (probe(float(S)), float(S)))
    if best[0] < 0.55:
        return best
    exact = (0.0, best[1])
    for S in np.arange(best[1] - 0.003, best[1] + 0.0035, 0.001):
        check_cancel()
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


LOOP_RE = re.compile(r"\b(best\s+part|only\s+the\s+best|looped|loop|1\s*hour|on\s+repeat|snippet|teaser|preview|ringtone)\b", re.I)
NON_MUSIC_RE = re.compile(
    r"\b(trailer|gameplay|walkthrough|character\s+analysis|lore|unboxing|podcast|snl|benchmark|boss\s+fight|reaction|episode|tutorial)\b",
    re.I,
)
BOOTLEG_EDIT_RE = re.compile(
    r"\b(super\s+slowed|ultra\s+slowed|slowed(\s+down)?|sped\s+up|speed\s+up|reverb(ed)?|nightcore)\b",
    re.I,
)


def clean_base_title(title):
    """Strip slowed/sped-up/reverb bootleg tags from a track title to find its clean master."""
    s = BOOTLEG_EDIT_RE.sub(" ", title or "")
    s = re.sub(r"[\(\[]\s*[+&/\-\s]*[\)\]]", " ", s)
    s = re.sub(r"(^|\s)[+&/]+(\s|$)", " ", s)
    return re.sub(r"\s+", " ", s).strip(" -+&/")


def is_respeed_bootleg(title, speed):
    """True when re-speeding a slowed+reverb/sped-up bootleg instead of using the clean master."""
    if not title or re.search(r"\b(remix|mashup|instrumental|guitar|piano|acoustic|live|cover)\b", title, re.I):
        return False
    tl = title.lower()
    if ("slowed" in tl or "reverb" in tl) and speed > 1.08:
        return True
    if ("sped up" in tl or "speed up" in tl or "nightcore" in tl) and speed < 0.92:
        return True
    return False


def is_loop_upload(title, track=None):
    """True for '(best part loop)' / '(only the best part)' / '(looped)' / snippet uploads."""
    if track and LOOP_RE.search(track.get("title") or ""):
        return False
    return bool(LOOP_RE.search(title or ""))


def is_non_music(title, track=None):
    """True for clearly non-music YouTube videos (game trailers, lore, SNL skits) pulled in by video-edit captions."""
    if track and NON_MUSIC_RE.search(track.get("title") or ""):
        return False
    return bool(NON_MUSIC_RE.search(title or ""))


def entry_relevant(entry, query, track=None):
    """True when a YouTube search result actually matches the query or track title (skips random vlog/WWE hits)."""
    hay = norm((entry.get("title") or "") + " " + (entry.get("channel") or ""))
    hay_words = set(hay.split())

    def has_word(w):
        return w in hay_words if len(w) <= 3 else any(hw.startswith(w) or w.startswith(hw) for hw in hay_words if len(hw) >= 4)

    tnorm = norm(track.get("title")) if track else ""
    if tnorm and tnorm in norm(query):
        t_words = [w for w in tnorm.split() if len(w) >= 2 and w not in QUERY_STOP] or tnorm.split()
        return sum(has_word(w) for w in t_words) >= max(1, math.ceil(len(t_words) * 0.66))
    q_words = [w for w in norm(query).split() if len(w) >= 3 and w not in QUERY_STOP]
    if not q_words:
        return True
    return sum(has_word(w) for w in q_words) >= (1 if len(q_words) <= 2 else 2)


def _check_uploads(queries, clip_audio, work, seen=None, limit=10, track=None):
    """Search YouTube for `queries` and return (exact_hit, best_respeed_near)."""
    clip_len = len(clip_audio) / ASR
    per_query = []
    for q in queries:
        check_cancel()
        try:
            data = json.loads(yt_dlp("--flat-playlist", "-J", f"ytsearch5:{q}", timeout=120))
        except Cancelled:
            raise
        except Exception as e:
            log("  search failed:", q, e)
            continue
        cands_q = [e for e in data.get("entries") or []
                   if e.get("id") and e.get("duration") and clip_len + 15 <= e["duration"] <= 900
                   and entry_relevant(e, q, track)
                   and not is_loop_upload(e.get("title"), track)
                   and not is_non_music(e.get("title"), track)]
        cands_q.sort(key=lambda e: 0 if e["duration"] >= max(clip_len + 20, 75) else 1)
        per_query.append(cands_q)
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
        check_cancel()
        try:
            f = download_youtube(vid, work, "worstaudio")  # small download, enough to compare
            audio = load_audio(f)
            f.unlink(missing_ok=True)
            sim, _ = clip_match(clip_audio, audio)
        except Cancelled:
            raise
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


def find_exact_upload(info, track, S, clip_audio, work, seen=None, limit=10):
    """A YouTube upload whose audio contains this clip unchanged (the edit or mashup itself), or None.
    Also returns the best upload that matches once re-sped: (similarity, id, title, S) or None."""
    return _check_uploads(search_queries(info, track, S), clip_audio, work, seen=seen, limit=limit, track=track)


def verify_source(src, track, work, score):
    """Shazam a slice of the download: it must be the same track at the same speed."""
    probe = work / "verify.wav"
    run([FFMPEG, "-v", "error", "-y", "-ss", "60", "-t", "20", "-i", str(src), str(probe)])
    res = shazam(probe)
    t, m = res.get("track"), (res.get("matches") or [{}])[0]
    if not t:
        return score >= 4  # Shazam missed the slice; trust a strong search hit (official channel, right length)
    same = (t.get("key") == track.get("key")
            or norm(t.get("title")) == norm(track.get("title"))
            or (bool(clean_base_title(track.get("title")))
                and norm(clean_base_title(t.get("title"))) == norm(clean_base_title(track.get("title")))))
    return same and abs(m.get("frequencyskew") or 0) < 0.02


# ---------------------------------------------------------------- the job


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


def encode_m4a(x, out, target_rms, ref_slice=None):
    """Loudness-match `(2, N)` audio to the clip and write 192 kbps AAC (96k was audibly lossy)."""
    whole_rms = float(np.sqrt((x ** 2).mean())) or 1.0
    scale = target_rms / whole_rms
    if ref_slice is not None and x.shape[1] > SR:
        i0, i1 = max(0, ref_slice[0]), min(x.shape[1], ref_slice[1])
        if i1 - i0 >= 2 * SR:
            seg_rms = float(np.sqrt((x[:, i0:i1] ** 2).mean())) or whole_rms
            scale = max(0.5 * scale, min(2.0 * scale, target_rms / seg_rms))
    x = (x * scale).astype(np.float32)
    run([FFMPEG, "-v", "error", "-y", "-f", "f32le", "-ar", str(SR), "-ac", "2", "-i", "-",
         "-af", "alimiter=limit=0.95:level=false", "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart",
         str(out)], data=x.T.tobytes())


def render_full(src, S, P, wet, out, target_rms, eq_tilt=0.0, eq_curve=None, clip_path=None, clip_off=None, filter_ir=None, master_char=None):
    """Original -> edit speed/pitch -> matched IR or reverb+EQ filter -> master char -> full.m4a (normal) + dj.m4a (upgraded)."""
    x = load_audio(src, SR, 2, speed_filter(S, P))
    if filter_ir is not None:
        x = apply_filter_ir(x, filter_ir[0], filter_ir[1])
    else:
        if wet > 0:
            ir = make_ir(SR)
            x = x + wet * np.stack([convolve(x[c], ir[c]) for c in range(2)])
        if eq_curve:
            x = apply_eq_curve(x, eq_curve, sr=SR)
        elif eq_tilt < -0.5:
            x = apply_eq_tilt(x, eq_tilt, sr=SR)
    ref_slice = None
    x_normal = x
    if clip_path is not None and clip_off is not None:
        try:
            clip_st = load_audio(clip_path, SR, 2)
            i0 = max(0, int(round(clip_off * SR)))
            ref_slice = (i0, i0 + clip_st.shape[1])
            if master_char is None:
                master_char = measure_master_character(clip_st, x[:, i0:i0 + clip_st.shape[1]], sr=SR)
            if master_char:
                x = apply_master_character(x, master_char, sr=SR)
                x_normal = x
                log(f"  applied master character: {master_char}")
            res_info = extract_clip_residual(clip_st, x[:, i0:i0 + clip_st.shape[1]], sr=SR)
            if res_info:
                # the edit's own extras stay on the TikTok part only (copying them elsewhere added beats that then vanished)
                x_normal = x.astype(np.float64).copy()
                if res_info["kind"] == "accomp":
                    acc_st = res_info["audio"]
                    n_a = min(acc_st.shape[1], x_normal.shape[1] - i0)
                    if i0 >= 0 and n_a > SR:
                        x_normal[:, i0:i0 + n_a] = _dj_blend_overlay(
                            x_normal[:, i0:i0 + n_a], acc_st[:, :n_a], sr=SR,
                            gain=1.0, fade_s=0.35, duck_db=0.0, widen=1.0, hp_fc=160.0,
                        )
                elif res_info["kind"] == "sfx":
                    for ev in res_info["events"]:
                        i_ev = int(round((clip_off + ev["tClip"]) * SR))
                        ev_a = ev["audio"]
                        n_ev = min(ev_a.shape[1], x_normal.shape[1] - i_ev)
                        if i_ev >= 0 and n_ev > int(0.1 * SR):
                            x_normal[:, i_ev:i_ev + n_ev] += 0.95 * ev_a[:, :n_ev]
                x_normal = x_normal.astype(np.float32)
        except Exception as e:
            log("  residual artistry skipped:", e)
    elif master_char:
        x = apply_master_character(x, master_char, sr=SR)
        x_normal = x

    Path(out).with_name("dj.m4a").unlink(missing_ok=True)
    encode_m4a(x_normal, out, target_rms, ref_slice=ref_slice)
    return x_normal.shape[1] / SR


def render_transition(clip_path, src_a, src_b, S_a, P_a, S_b, P_b, off_a, off_b, t_in, t_out, out):
    """Render Full Song A -> exact TikTok clip transition -> Full Song B as 192 kbps AAC."""
    Path(out).with_name("dj.m4a").unlink(missing_ok=True)
    clip_st = load_audio(clip_path, SR, 2)
    a_st = load_audio(src_a, SR, 2, speed_filter(S_a, P_a))
    b_st = load_audio(src_b, SR, 2, speed_filter(S_b, P_b))
    full, clip_off, wc_a, wc_b = stitch_transition(clip_st, a_st, b_st, off_a, off_b, t_in, t_out)
    run([FFMPEG, "-v", "error", "-y", "-f", "f32le", "-ar", str(SR), "-ac", "2", "-i", "-",
         "-af", "alimiter=limit=0.95:level=false", "-c:a", "aac", "-b:a", "192k",
         str(out)], data=full.T.tobytes())
    return full.shape[1] / SR, clip_off, wc_a, wc_b


def render_layered(src, S, P, wet, placements, out, target_rms, anchor_fade_in=0.35, eq_tilt=0.0, eq_curve=None):
    """Render normal anchor-only full.m4a and multi-section DJ-layered dj.m4a, loudness-matched to the clip."""
    orig_st = load_audio(src, SR, 2, speed_filter(S, P))
    anc_only = [p for p in placements if p.get("anchor")] or placements[:1]
    full_normal = mix_layered(orig_st, anc_only, sr=SR, wet=wet, anchor_fade_in=anchor_fade_in, eq_tilt=eq_tilt, eq_curve=eq_curve)
    encode_m4a(full_normal, out, target_rms)
    dj_path = Path(out).with_name("dj.m4a")
    dj_path.unlink(missing_ok=True)
    if len(placements) > 1:
        full_dj = mix_layered(orig_st, placements, sr=SR, wet=wet, anchor_fade_in=anchor_fade_in, eq_tilt=eq_tilt, eq_curve=eq_curve)
        beat_s = estimate_beat_sec(_downsample_to_asr(orig_st.mean(0), SR))
        full_dj = dj_club_master(full_dj, sr=SR, sub_db=2.0, air_db=1.0, width=1.20, punch_db=1.8)
        for p in placements:
            if p.get("anchor"):
                continue
            i_d = int(round(p["t"] * SR))
            i_s = int(round(p["srcT"] * SR))
            n = int(round(p["dur"] * SR))
            tail_n = min(int(1.2 * SR), n // 3)
            if 0 <= i_s and i_s + n <= orig_st.shape[1] and tail_n > 0:
                add_pingpong_throw(full_dj, orig_st[:, i_s + n - tail_n:i_s + n], i_d + n, beat_s, sr=SR)
        encode_m4a(full_dj, dj_path, target_rms)
        log(f"  created DJ mix ({len(placements)} layered sections)")
    return full_normal.shape[1] / SR


def render_megamix(clip_path, seg_specs, seg_files, xf_s, out, target_rms):
    """Render an extended DJ megamix chaining `seg_specs` with bass-swap crossfades as 192 kbps AAC."""
    Path(out).with_name("dj.m4a").unlink(missing_ok=True)
    full = None
    for spec in seg_specs:
        if spec["type"] == "clip":
            seg = load_audio(clip_path, SR, 2).astype(np.float32)
        else:
            S = float(spec["speed"])
            st = load_audio(seg_files[spec["youtubeId"]], SR, 2, speed_filter(S, S))
            i0 = max(0, int(round(spec["start"] * SR)))
            i1 = min(st.shape[1], int(round(spec["end"] * SR)))
            seg = st[:, i0:i1].copy()
            r = float(np.sqrt((seg ** 2).mean())) or 1.0
            seg = (seg * (target_rms / r)).astype(np.float32)
            fi = min(int(round(spec.get("fadeIn", 0.0) * SR)), seg.shape[1] // 4)
            fo = min(int(round(spec.get("fadeOut", 0.0) * SR)), seg.shape[1] // 4)
            if fi > 0:
                seg[:, :fi] *= np.linspace(0.0, 1.0, fi, dtype=np.float32)[None, :]
            if fo > 0:
                seg[:, -fo:] *= np.linspace(1.0, 0.0, fo, dtype=np.float32)[None, :]
        full = seg if full is None else dj_crossfade(full, seg, xf_s=xf_s, sr=SR)
    run([FFMPEG, "-v", "error", "-y", "-f", "f32le", "-ar", str(SR), "-ac", "2", "-i", "-",
         "-af", "alimiter=limit=0.95:level=false", "-c:a", "aac", "-b:a", "192k",
         str(out)], data=full.T.tobytes())
    return full.shape[1] / SR


def render_dj_extended(clip_path, src, S, P, wet, eq_tilt, off, out, eq_curve=None, filter_ir=None, master_char=None):
    """Render full `src` (with edit speed/IR or reverb+EQ + master char + residual SFX/accomp artistry) around the TikTok clip."""
    clip_st = load_audio(clip_path, SR, 2)
    full_st = load_audio(src, SR, 2, speed_filter(S, P))
    if filter_ir is not None:
        full_st = apply_filter_ir(full_st, filter_ir[0], filter_ir[1])
    else:
        if wet > 0:
            ir = make_ir(SR)
            full_st = full_st + wet * np.stack([convolve(full_st[c], ir[c]) for c in range(2)])
        if eq_curve:
            full_st = apply_eq_curve(full_st, eq_curve, sr=SR)
        elif eq_tilt < -0.5:
            full_st = apply_eq_tilt(full_st, eq_tilt, sr=SR)
    i0 = max(0, int(round(off * SR)))
    if master_char is None:
        master_char = measure_master_character(clip_st, full_st[:, i0:i0 + clip_st.shape[1]], sr=SR)
    if master_char:
        full_st = apply_master_character(full_st, master_char, sr=SR)
        log(f"  applied master character (DJ): {master_char}")
    full, clip_off = stitch_dj_extended(clip_st, full_st, off, sr=SR)
    dj_path = Path(out).with_name("dj.m4a")
    dj_path.unlink(missing_ok=True)
    run([FFMPEG, "-v", "error", "-y", "-f", "f32le", "-ar", str(SR), "-ac", "2", "-i", "-",
         "-af", "alimiter=limit=0.95:level=false", "-c:a", "aac", "-b:a", "192k",
         str(out)], data=full.T.tobytes())
    return full.shape[1] / SR, clip_off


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
        except Cancelled:
            raise
        except Exception as e:
            log("  cover failed:", e)
    raw.unlink(missing_ok=True)


def cover_urls_for(rec, info=None):
    """Prioritized cover URLs: saved Shazam art -> iTunes official art -> YouTube thumbnail -> TikTok cover."""
    urls = [rec.get("coverUrl")]
    if rec.get("title") and (rec.get("shazamKey") or rec.get("artist")):
        urls.append(itunes_cover(rec.get("artist"), rec.get("title")))
    if rec.get("youtubeId"):
        urls.append(f"https://i.ytimg.com/vi/{rec['youtubeId']}/hqdefault.jpg")
    if info:
        urls += list(info.get("covers") or [])
    return [u for u in urls if u]


NOT_FOUND = "Couldn't find a full version of this sound, so only the TikTok clip is saved."


def sources(work, rec, info, clip_audio, seen_vids=None, alt_retry=False):
    """Candidate full songs, best bet first, searched only when the previous one didn't fit.
    Yields (file, kind, S, P, youtube id, youtube title)."""
    track, S, P = rec.get("_track"), rec["speed"], rec["pitch"]
    exact_release = bool(track) and abs(S - 1) < 0.01 and abs(P - 1) < 0.01

    near = []
    if seen_vids is None:
        seen_vids = set()

    def upload():
        if alt_retry and track:
            qs = search_queries({"desc": "", "musicTitle": "", "suggested": []}, track, S)
            hit, close = _check_uploads(qs, clip_audio, work, seen=seen_vids, limit=5, track=track)
        else:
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
            check_cancel()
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
            except Cancelled:
                raise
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
        if alt_retry:
            return
        qs = remix_queries(track, S)
        if qs:
            hit, close = _check_uploads(qs, clip_audio, work, seen=seen_vids, limit=8, track=track)
            if hit:
                yield download_youtube(hit[0], work), "upload", 1.0, 1.0, hit[0], hit[1]
                return
            if close:
                yield from best_respeed(close)
                return
        # Also try remix/slowed queries from TikTok multi-word suggestions (in case Shazam guessed wrong)
        sugg_qs = []
        for s in info.get("suggested") or []:
            base = re.sub(r"\s+\b(edit|glow\s+up|audio|sound)\b\s*$", "", clean_text(s), flags=re.I).strip()
            if len(base.split()) >= 2:
                sugg_qs += [f"{base} remix", f"{base} slowed"]
            if len(sugg_qs) >= 4:
                break
        if sugg_qs:
            hit, close = _check_uploads(sugg_qs, clip_audio, work, seen=seen_vids, limit=6, track=None)
            if hit:
                yield download_youtube(hit[0], work), "upload", 1.0, 1.0, hit[0], hit[1]
            elif close:
                yield from best_respeed(close)

    def original():
        if not track:
            return
        cands, seen_c = [], set()
        if BOOTLEG_EDIT_RE.search(track.get("title") or "") and abs(S - 1.0) > 0.04:
            base_t = clean_base_title(track["title"])
            if base_t and norm(base_t) != norm(track["title"]):
                for item in youtube_candidates(track["subtitle"], base_t):
                    if item[1] not in seen_c:
                        cands.append(item)
                        seen_c.add(item[1])
        for item in youtube_candidates(track["subtitle"], track["title"]):
            if item[1] not in seen_c:
                cands.append(item)
                seen_c.add(item[1])
        for score, cid, ctitle, _ in cands:
            check_cancel()
            try:
                f = download_youtube(cid, work)
            except Cancelled:
                raise
            except Exception as e:
                log("  youtube download failed:", e)
                continue
            if verify_source(f, track, work, score):
                yield f, ("release" if exact_release else "recreated"), S, P, cid, ctitle
                continue
            log(f"  rejected {cid} ({ctitle})")

    # an unchanged release is the best source; otherwise an upload of the edit itself beats a rebuild
    yield from (original() if exact_release else upload())
    yield from (upload() if exact_release else original())
    yield from respeeded()
    yield from remixes()


def make_full(tid, work, rec, clip_audio, clip_rms, info, rebuild, seen_vids=None, alt_retry=False):
    """Write full.m4a for this clip. Returns metadata updates (a note instead when nothing fits)."""
    step(tid, 2)
    if rebuild:  # same source and settings as last time
        if rec.get("transition"):
            tr = rec["transition"]
            src_a = download_youtube(rec["youtubeId"], work, name="src_a")
            src_b = download_youtube(tr["youtubeIdB"], work, name="src_b")
            step(tid, 3)
            duration, _, _, _ = render_transition(
                work / "clip.mp3", src_a, src_b,
                rec["speed"], rec["pitch"], tr["speedB"], tr["pitchB"],
                tr["offA"], tr["offB"], tr["tIn"], tr["tOut"], work / "full.m4a",
            )
            src_a.unlink(missing_ok=True)
            src_b.unlink(missing_ok=True)
            return {"fullDuration": round(duration, 2), "note": ""}
        if rec.get("layered"):
            lay = rec["layered"]
            src = download_youtube(rec["youtubeId"], work)
            step(tid, 3)
            s_lay = lay.get("speed", rec["speed"])
            duration = render_layered(
                src, s_lay, s_lay, rec.get("reverb") or 0.0,
                lay["placements"], work / "full.m4a", clip_rms,
                anchor_fade_in=lay.get("fadeIn", 0.35),
                eq_tilt=rec.get("eqTilt") or 0.0,
                eq_curve=lay.get("eqCurve") or rec.get("eqCurve"),
            )
            src.unlink(missing_ok=True)
            return {"fullDuration": round(duration, 2), "note": ""}
        if rec.get("djMix"):
            dm = rec["djMix"]
            src = download_youtube(rec["youtubeId"], work)
            step(tid, 3)
            mf_dj = measure_matched_filter(work / "clip.mp3", src, rec["speed"], rec["pitch"], dm["off"]) if rec.get("matchedFilter") else None
            duration, _ = render_dj_extended(
                work / "clip.mp3", src, mf_dj["speed"] if mf_dj else rec["speed"], mf_dj["pitch"] if mf_dj else rec["pitch"],
                rec.get("reverb") or 0.0, rec.get("eqTilt") or 0.0, mf_dj["off"] if mf_dj else dm["off"],
                work / "full.m4a", eq_curve=None if mf_dj else rec.get("eqCurve"),
                filter_ir=(mf_dj["ir"], mf_dj["n_pre"]) if mf_dj else None,
            )
            src.unlink(missing_ok=True)
            return {"fullDuration": round(duration, 2), "note": ""}
        if rec.get("megamix"):
            mm = rec["megamix"]
            vids = list({s["youtubeId"] for s in mm["segments"] if s.get("type") == "yt"})
            seg_files = {v: download_youtube(v, work, name=f"mm_{i}") for i, v in enumerate(vids)}
            step(tid, 3)
            try:
                duration = render_megamix(work / "clip.mp3", mm["segments"], seg_files, mm.get("xf", 5.0),
                                          work / "full.m4a", clip_rms)
            finally:
                for p in seg_files.values():
                    p.unlink(missing_ok=True)
            return {"fullDuration": round(duration, 2), "note": ""}
        src = download_youtube(rec["youtubeId"], work)
        step(tid, 3)
        out = {"note": ""}
        w_use = rec.get("reverb") or 0.0
        eq_use = rec.get("eqCurve")
        s_use, p_use = rec["speed"], rec["pitch"]
        need_probe = rec.get("kind") != "upload" and not rec.get("closest") and ("eqCurve" not in rec or "matchedFilter" not in rec)
        if rec.get("partStart") is None or need_probe or (rec.get("clipOffset") is None and rec.get("kind") != "upload"):
            dry = load_audio(src, ASR, 1, speed_filter(s_use, p_use))
            offset, conf = align(clip_audio, dry)
            if conf >= 4:
                seg = dry[int(offset * ASR): int(offset * ASR) + len(clip_audio)]
                if need_probe:
                    w_use, _ = estimate_reverb(clip_audio, seg)
                    eq_use = _measure_edit_eq(work / "clip.mp3", src, s_use, p_use, offset)
                    out |= {"reverb": w_use, "eqCurve": eq_use}
                    if rec.get("kind") == "recreated" or w_use > 0:
                        out |= {"kind": "recreated", "label": recreated_label(s_use, p_use, w_use)}
                if rec.get("partStart") is None or rec.get("clipOffset") is None:
                    seg_m = seg + w_use * convolve(seg, make_ir(ASR, channels=1)[0]) if w_use > 0 else seg
                    part = matched_part(clip_audio, seg_m, offset)
                    out |= {"clipOffset": offset, "partStart": round(part[0], 2), "partEnd": round(part[1], 2)}
        mf = None
        off_use = out.get("clipOffset", rec.get("clipOffset"))
        if rec.get("kind") != "upload" and not rec.get("closest") and off_use is not None and (rec.get("matchedFilter") or need_probe):
            mf = measure_matched_filter(work / "clip.mp3", src, s_use, p_use, off_use)
            if mf:
                s_use, p_use = mf["speed"], mf["pitch"]
                eq_use = None
                out |= {
                    "matchedFilter": True, "speed": round(s_use, 6), "pitch": round(p_use, 6),
                    "clipOffset": mf["off"], "eqCurve": None, "kind": "recreated",
                    "label": recreated_label(s_use, p_use, w_use, matched_filter=True),
                }
                log(f"  matched filter IR (rebuild): band_sim {mf['bs_dry']:.3f} -> CV {mf['bs_cv']:.3f} / full {mf['bs_full']:.3f} (S={s_use:.6f}x)")
            elif need_probe:
                out["matchedFilter"] = False
        duration = render_full(src, s_use, p_use, w_use, work / "full.m4a", clip_rms,
                               eq_tilt=rec.get("eqTilt") or 0.0, eq_curve=eq_use,
                               clip_path=work / "clip.mp3" if rec.get("kind") != "upload" else None,
                               clip_off=off_use if rec.get("kind") != "upload" else None,
                               filter_ir=(mf["ir"], mf["n_pre"]) if mf else None)
        src.unlink(missing_ok=True)
        out["fullDuration"] = round(duration, 2)
        if rec.get("closest"):  # the user asked for the closest version despite the failed sound check
            out |= {"kind": "recreated", "label": f"Closest version · {rec['speed']:.2f}×", "closest": False}
        return out

    rejected, closest, best_cand = None, None, None
    for src, kind, S, P, vid, ytitle in sources(work, rec, info, clip_audio, seen_vids=seen_vids, alt_retry=alt_retry):
        check_cancel()
        step(tid, 3)
        dry = load_audio(src, ASR, 1, speed_filter(S, P))
        offset, conf = align(clip_audio, dry)
        wet, eq_tilt, best, part = 0.0, 0.0, 0.0, (offset, offset + len(clip_audio) / ASR)
        if conf >= 4:
            seg = dry[int(offset * ASR): int(offset * ASR) + len(clip_audio)]
            if kind == "upload":
                best = 1.0  # already proven by find_exact_upload; long extended mixes repeat sections, so a
                # second alignment can land on a near-copy of the chorus and score lower than the real match
            else:
                wet, scores = estimate_reverb(clip_audio, seg)
                best = max(scores)
                _, _, tilt_db, wc_ir = ir_reverb_metrics(clip_audio, seg)
                eq_tilt = round(max(-6.0, min(0.0, tilt_db * 1.8)), 1) if (wc_ir >= 0.45 and tilt_db <= -1.5) else 0.0
            seg_m = seg + wet * convolve(seg, make_ir(ASR, channels=1)[0]) if wet > 0 else seg
            part = matched_part(clip_audio, seg_m, offset)
        log(f"  {kind} {ytitle}: clip at {offset:.1f}s, confidence {conf:.1f}, match {best:.3f}, reverb {wet}")
        rs_scan = 0.0
        if best < REBUILD_MIN and kind in ("release", "recreated"):
            # Shazam can match an unofficial sped/slowed DB entry and report the wrong skew
            orig_audio = load_audio(src)
            rs_scan, rS = speed_scan(clip_audio, orig_audio)
            if 0.65 <= rs_scan < REBUILD_MIN:
                rs_scan = max(rs_scan, reverb_score(clip_audio, orig_audio, rS))
            if rs_scan >= REBUILD_MIN:
                S, P, kind = rS, rS, "recreated"
                dry = load_audio(src, ASR, 1, speed_filter(S, P))
                offset, conf = align(clip_audio, dry)
                if conf >= 4:
                    seg = dry[int(offset * ASR): int(offset * ASR) + len(clip_audio)]
                    wet, scores = estimate_reverb(clip_audio, seg)
                    best = max(scores)
                    _, _, tilt_db, wc_ir = ir_reverb_metrics(clip_audio, seg)
                    eq_tilt = round(max(-6.0, min(0.0, tilt_db * 1.8)), 1) if (wc_ir >= 0.45 and tilt_db <= -1.5) else 0.0
                    seg_m = seg + wet * convolve(seg, make_ir(ASR, channels=1)[0]) if wet > 0 else seg
                    part = matched_part(clip_audio, seg_m, offset)
                log(f"  {kind} (speed-scan {S:.3f}x) {ytitle}: clip at {offset:.1f}s, confidence {conf:.1f}, match {best:.3f}, reverb {wet}")
            elif rs_scan > best + 0.15:
                S, P = rS, rS
        if 0.62 <= best < REBUILD_MIN and conf >= 4 and kind != "upload":
            mf_rescue = measure_matched_filter(work / "clip.mp3", src, S, P, offset)
            if mf_rescue and mf_rescue["bs_full"] >= REBUILD_MIN:
                S, P, offset = mf_rescue["speed"], mf_rescue["pitch"], mf_rescue["off"]
                best = mf_rescue["bs_full"]
                if kind == "release":
                    kind = "recreated"
                log(f"  matched filter IR rescued track: {mf_rescue['bs_dry']:.3f} -> {best:.3f}")
        if best < REBUILD_MIN:  # this song alone doesn't sound like the clip: a mashup, or heavy talking
            rec["_bestMatch"] = max(rec.get("_bestMatch", 0.0), best, rs_scan)
            src.unlink(missing_ok=True)
            rejected = rejected or (rec.get("_track") or {}).get("title")
            if kind in ("release", "recreated") and not closest:  # Shazam-verified song: the user may still want it
                closest = {"youtubeId": vid, "youtubeTitle": ytitle, "speed": round(S, 4), "pitch": round(P, 4),
                           "reverb": wet, "closest": True}
            if best_cand:
                break
            step(tid, 2)
            continue
        if kind in ("release", "recreated") and best < 0.93:
            # A censored/clean official upload can score 0.80-0.92; check if the next official copy is uncensored
            if not best_cand or best > best_cand[0]:
                keep = work / f"best_orig{src.suffix}"
                keep.unlink(missing_ok=True)
                src.replace(keep)
                best_cand = (best, keep, kind, S, P, wet, eq_tilt, offset, part, vid, ytitle)
            else:
                src.unlink(missing_ok=True)
            step(tid, 2)
            continue
        if best_cand:
            if best <= best_cand[0]:
                src.unlink(missing_ok=True)
                _, src, kind, S, P, wet, eq_tilt, offset, part, vid, ytitle = best_cand
            else:
                best_cand[1].unlink(missing_ok=True)
            best_cand = None
        mf = measure_matched_filter(work / "clip.mp3", src, S, P, offset) if kind != "upload" else None
        if mf:
            S, P, offset = mf["speed"], mf["pitch"], mf["off"]
            eq_curve = None
            filter_ir = (mf["ir"], mf["n_pre"])
            log(f"  matched filter IR: band_sim {mf['bs_dry']:.3f} -> CV {mf['bs_cv']:.3f} / full {mf['bs_full']:.3f} (S={S:.6f}x)")
        else:
            filter_ir = None
            eq_curve = _measure_edit_eq(work / "clip.mp3", src, S, P, offset) if kind != "upload" else None
        duration = render_full(src, S, P, wet, work / "full.m4a", clip_rms, eq_tilt=eq_tilt, eq_curve=eq_curve,
                               clip_path=work / "clip.mp3" if kind != "upload" else None,
                               clip_off=offset if kind != "upload" else None, filter_ir=filter_ir)
        src.unlink(missing_ok=True)
        names = {}
        if kind == "respeed":  # a different song than Shazam named: take its name from the upload
            names = names_from(ytitle)
            kind = "recreated"
        if kind == "release" and (wet > 0 or mf):  # the release with reverb/filter added on top
            kind = "recreated"
        if kind == "upload":
            label = "Full version from YouTube"
        elif kind == "release":
            tag = version_tag(rec["_track"]["title"])
            label = "Official release" + (f" · {tag}" if tag else "")
        else:
            label = recreated_label(S, P, wet, matched_filter=bool(mf))
        return {"kind": kind, "label": label, "youtubeId": vid, "youtubeTitle": ytitle, "reverb": wet, "eqTilt": eq_tilt,
                "eqCurve": eq_curve, "matchedFilter": bool(mf), "speed": round(S, 6), "pitch": round(P, 6), "clipOffset": offset,
                "partStart": round(part[0], 2), "partEnd": round(part[1], 2), "fullDuration": round(duration, 2), "note": ""} | names
    if best_cand:
        _, src, kind, S, P, wet, eq_tilt, offset, part, vid, ytitle = best_cand
        mf = measure_matched_filter(work / "clip.mp3", src, S, P, offset) if kind != "upload" else None
        if mf:
            S, P, offset = mf["speed"], mf["pitch"], mf["off"]
            eq_curve = None
            filter_ir = (mf["ir"], mf["n_pre"])
            log(f"  matched filter IR: band_sim {mf['bs_dry']:.3f} -> CV {mf['bs_cv']:.3f} / full {mf['bs_full']:.3f} (S={S:.6f}x)")
        else:
            filter_ir = None
            eq_curve = _measure_edit_eq(work / "clip.mp3", src, S, P, offset) if kind != "upload" else None
        duration = render_full(src, S, P, wet, work / "full.m4a", clip_rms, eq_tilt=eq_tilt, eq_curve=eq_curve,
                               clip_path=work / "clip.mp3" if kind != "upload" else None,
                               clip_off=offset if kind != "upload" else None, filter_ir=filter_ir)
        src.unlink(missing_ok=True)
        label = ("Official release" + (f" · {version_tag(rec['_track']['title'])}" if version_tag(rec["_track"]["title"]) else "")) if (kind == "release" and wet == 0 and not mf) else recreated_label(S, P, wet, matched_filter=bool(mf))
        if kind == "release" and (wet > 0 or mf):
            kind = "recreated"
        return {"kind": kind, "label": label, "youtubeId": vid, "youtubeTitle": ytitle, "reverb": wet, "eqTilt": eq_tilt,
                "eqCurve": eq_curve, "matchedFilter": bool(mf), "speed": round(S, 6), "pitch": round(P, 6), "clipOffset": offset,
                "partStart": round(part[0], 2), "partEnd": round(part[1], 2), "fullDuration": round(duration, 2), "note": ""}
    if rejected and closest:
        return {"note": f"Shazam says this is {rejected}, but the clip sounds different from every version found "
                        f"(an altered or re-made copy, or a mashup). You can still make the closest version.", **closest}
    if rejected:
        return {"note": f"This clip mixes in other audio (like a mashup), and no upload of it was found on "
                        f"YouTube. {rejected} alone wouldn't match it, so only the TikTok clip is saved."}
    return {"note": NOT_FOUND}


def make_transition(tid, work, clip_path, clip_audio, hit_a, info):
    """If the clip is a 2-song transition (head=Song A, tail=Song B), stitch Full Song A -> clip -> Full Song B."""
    dur = len(clip_audio) / ASR
    if dur < 14:
        return None
    check_cancel()
    if not hit_a:
        head_wav = work / "head.wav"
        run([FFMPEG, "-v", "error", "-y", "-ss", "0", "-t", f"{min(10.0, dur * 0.5):.2f}", "-i", str(clip_path), str(head_wav)])
        hit_a = identify(head_wav, work)
        if not hit_a:
            return None
    track_a = hit_a["track"]
    skip_a = {k for k in (track_a.get("key"), norm(track_a.get("title"))) if k}
    t_len = min(12.0, dur * 0.55)
    tail_wav = work / "tail.wav"
    tail_end_wav = work / "tail_end.wav"
    run([FFMPEG, "-v", "error", "-y", "-ss", f"{max(0.0, dur - min(7.0, dur * 0.4)):.2f}", "-t", f"{min(7.0, dur * 0.4):.2f}", "-i", str(clip_path), str(tail_end_wav)])
    tail_res = shazam(tail_end_wav)
    tail_end_wav.unlink(missing_ok=True)
    tail_tr = tail_res.get("track")
    if tail_tr:
        if tail_tr.get("key") in skip_a or norm(tail_tr.get("title")) in skip_a:
            return None
        tm = (tail_res.get("matches") or [{}])[0]
        S_b0, P_b0 = edit_from_skew(1.0, tm.get("timeskew"), tm.get("frequencyskew"))
        hit_b = {"track": tail_tr, "S": S_b0, "P": P_b0, "rateIdx": 0}
        log(f"  shazam tail: {tail_tr.get('subtitle')} - {tail_tr.get('title')} at x1.0 -> S={S_b0:.3f} P={P_b0:.3f}")
    else:
        run([FFMPEG, "-v", "error", "-y", "-ss", f"{max(0.0, dur - t_len):.2f}", "-t", f"{t_len:.2f}", "-i", str(clip_path), str(tail_wav)])
        hit_b = identify(tail_wav, work, skip_keys=skip_a)
    if not hit_b:
        return None
    track_b = hit_b["track"]
    if norm(track_b.get("title")) == norm(track_a.get("title")):
        return None

    def clean_mix_title(t):
        return re.sub(r"\s*[\(\[]\s*mixed\s*[\)\]]", "", t or "", flags=re.I).strip()

    def official_cands(track, prefix):
        for i, (score, cid, ctitle, _) in enumerate(youtube_candidates(track["subtitle"], clean_mix_title(track["title"]))):
            check_cancel()
            try:
                f = download_youtube(cid, work, name=f"{prefix}{i}")
                if verify_source(f, track, work, score):
                    yield f, cid, ctitle
                    continue
                f.unlink(missing_ok=True)
            except Cancelled:
                raise
            except Exception as e:
                log("  transition source check failed:", cid, e)

    try:
        step(tid, 2)
        fc = band_features(clip_audio)
        w2 = int(2.0 * ASR / 256)
        clip44_m = load_audio(clip_path, SR, 1)

        # Seam A: evaluate verified Song A uploads and prefer the uncensored/exact master
        head_seg = clip_audio[:int(min(6.0, dur * 0.35) * ASR)]
        cands_a = [(hit_a["S"], hit_a["P"])]
        if abs(hit_a["S"] - 1.0) < 0.04 and abs(hit_a["P"] - 1.0) < 0.04:
            cands_a.append((1.0, 1.0))
        best_a = None  # (score, best_r, wc_a, f, vid, ytitle, S_a, P_a, off_a, t_in)
        for f_a, cid_a, ctitle_a in official_cands(track_a, "tr_a"):
            a44_m = load_audio(f_a, SR, 1)
            cand_for_f = None
            for S_a, P_a in cands_a:
                check_cancel()
                dry_a = load_audio(f_a, ASR, 1, speed_filter(S_a, P_a))
                off_a, conf_a = align(head_seg, dry_a)
                if conf_a < 4:
                    continue
                i0 = int(off_a * ASR)
                if i0 + len(head_seg) > len(dry_a):
                    continue
                fd = band_features(dry_a[i0: i0 + len(clip_audio)])
                best_t, best_r = None, -1.0
                for t in np.arange(0.25, min(4.0, dur * 0.25) + 0.01, 0.25):
                    k = int(t * ASR / 256)
                    if k + w2 <= min(fc.shape[1], fd.shape[1]):
                        r = correlation(fc[:, k:k + w2], fd[:, k:k + w2])
                        if r > best_r:
                            best_r, best_t = r, float(t)
                        if r >= 0.78 and best_t is not None:
                            break
                if best_r >= 0.72 and off_a + best_t >= 5.0:
                    a_m = a44_m if (S_a == 1.0 and P_a == 1.0) else load_audio(f_a, SR, 1, speed_filter(S_a, P_a))
                    _, wc_a = fine_lag(clip44_m[int(best_t * SR):], a_m, int((off_a + best_t) * SR), sr=SR)
                    sc = best_r + 0.5 * max(0.0, wc_a)
                    if not cand_for_f or sc > cand_for_f[0]:
                        cand_for_f = (sc, best_r, wc_a, f_a, cid_a, ctitle_a, S_a, P_a, off_a, best_t)
            if cand_for_f and (not best_a or cand_for_f[0] > best_a[0]):
                if best_a:
                    best_a[3].unlink(missing_ok=True)
                best_a = cand_for_f
            else:
                f_a.unlink(missing_ok=True)
            if best_a and best_a[1] >= 0.93 and best_a[2] >= 0.85:
                break
        if not best_a:
            return None
        _, _, _, src_a, vid_a, ytitle_a, S_a, P_a, off_a, t_in = best_a

        # Seam B: evaluate verified Song B uploads, preferring 1.00x (Spotify Mix ramps back) & uncensored masters
        t_end = max(dur - 1.5, dur * 0.85)
        t_start = max(t_in + 2.0, t_end - 4.5)
        tail_seg = clip_audio[int(t_start * ASR): int(t_end * ASR)]
        cands_b = []
        if abs(hit_b["S"] - 1.0) < 0.05 and abs(hit_b["P"] - 1.0) < 0.02:
            cands_b.append((1.0, 1.0))
        cands_b.append((hit_b["S"], hit_b["P"]))
        best_b = None  # (score, best_r, wcorr, f, vid, ytitle, S_b, P_b, off_b, t_out)

        def eval_b(f_b, S_b, P_b):
            dry_b = load_audio(f_b, ASR, 1, speed_filter(S_b, P_b))
            sub_off, conf_b = align(tail_seg, dry_b)
            if conf_b < 4:
                return None
            off_b = sub_off - t_start
            if off_b + dur > len(dry_b) / ASR - 10.0:
                return None
            lo = max(0, int((off_b + t_in) * ASR))
            hi = min(len(dry_b), int((off_b + dur) * ASR))
            fd_b = band_features(dry_b[lo:hi])
            base_k = int(t_in * ASR / 256)
            best_t, best_r = None, -1.0
            for t in np.arange(max(t_in + 3.0, dur - 8.0), dur - 1.5 + 0.01, 0.25):
                kc = int(t * ASR / 256)
                kd = kc - base_k
                if 0 <= kd and kd + w2 <= fd_b.shape[1] and kc + w2 <= fc.shape[1]:
                    r = correlation(fc[:, kc:kc + w2], fd_b[:, kd:kd + w2])
                    if r > best_r:
                        best_r, best_t = r, float(t)
            if best_r < 0.72 or best_t is None:
                return None
            b44_m = load_audio(f_b, SR, 1, speed_filter(S_b, P_b))
            _, wcorr = fine_lag(clip44_m[int(best_t * SR):], b44_m, int((off_b + best_t) * SR), sr=SR)
            bonus = 0.08 if (S_b == 1.0 and P_b == 1.0 and best_r >= 0.78 and wcorr >= 0.70) else 0.0
            return (best_r + 0.5 * max(0.0, wcorr) + bonus, best_r, wcorr, S_b, P_b, off_b, best_t)

        for f_b, cid_b, ctitle_b in official_cands(track_b, "tr_b"):
            cand_for_f = None
            for S_b, P_b in cands_b:
                check_cancel()
                ev = eval_b(f_b, S_b, P_b)
                if ev and (not cand_for_f or ev[0] > cand_for_f[0]):
                    cand_for_f = (ev[0], ev[1], ev[2], f_b, cid_b, ctitle_b, ev[3], ev[4], ev[5], ev[6])
            if not cand_for_f:
                rs, rS = speed_scan(tail_seg, load_audio(f_b))
                if rs >= REBUILD_MIN:
                    ev = eval_b(f_b, rS, rS)
                    if ev:
                        cand_for_f = (ev[0], ev[1], ev[2], f_b, cid_b, ctitle_b, ev[3], ev[4], ev[5], ev[6])
            if cand_for_f and (not best_b or cand_for_f[0] > best_b[0]):
                if best_b:
                    best_b[3].unlink(missing_ok=True)
                best_b = cand_for_f
            else:
                f_b.unlink(missing_ok=True)
            if best_b and best_b[1] >= 0.93 and best_b[2] >= 0.85:
                break
        if not best_b:
            return None
        _, _, wc_b, src_b, vid_b, ytitle_b, S_b, P_b, off_b, t_out = best_b
        step(tid, 3)
        if t_out <= t_in + 1.5:
            return None

        duration, _, wc_a, wc_b = render_transition(
            clip_path, src_a, src_b, S_a, P_a, S_b, P_b, off_a, off_b, t_in, t_out, work / "full.m4a"
        )
        full11 = load_audio(work / "full.m4a", ASR, 1)
        sim, off = clip_match(clip_audio, full11)
        log(f"  transition {ytitle_a} × {ytitle_b}: match {sim:.3f}, seams wcorr=({wc_a:.2f}, {wc_b:.2f})")
        if sim < EXACT_MIN:
            (work / "full.m4a").unlink(missing_ok=True)
            return None
        part = matched_part(clip_audio, full11[int(off * ASR): int(off * ASR) + len(clip_audio)], off)
        ta, tb = clean_mix_title(track_a.get("title")), clean_mix_title(track_b.get("title"))
        aa, ab = track_a.get("subtitle") or "", track_b.get("subtitle") or ""
        artist = aa if norm(aa) == norm(ab) else f"{aa} & {ab}".strip(" &")
        return {
            "kind": "recreated",
            "label": "Transition",
            "title": f"{ta} × {tb}",
            "artist": artist,
            "youtubeId": vid_a,
            "youtubeTitle": f"{ytitle_a} × {ytitle_b}",
            "speed": round(S_a, 4),
            "pitch": round(P_a, 4),
            "reverb": 0.0,
            "clipOffset": off,
            "partStart": round(part[0], 2),
            "partEnd": round(part[1], 2),
            "fullDuration": round(duration, 2),
            "note": "",
            "transition": {
                "youtubeIdB": vid_b,
                "speedB": round(S_b, 4),
                "pitchB": round(P_b, 4),
                "offA": round(off_a, 4),
                "offB": round(off_b, 4),
                "tIn": round(t_in, 3),
                "tOut": round(t_out, 3),
            },
        }
    finally:
        for p in list(work.glob("tr_a*")) + list(work.glob("tr_b*")):
            p.unlink(missing_ok=True)


def make_layered(tid, work, rec, clip_path, clip_audio, clip_rms, hit, closest):
    """If the clip layers two sections of the same song together, recreate it and layer compatible sections."""
    cands, seen = [], set()
    if closest and closest.get("youtubeId"):
        cands.append((closest["youtubeId"], closest.get("youtubeTitle") or "", float(closest.get("speed") or 1.0)))
        seen.add(closest["youtubeId"])
    track = hit["track"] if hit else None
    if track:
        for _, cid, ctitle, _ in youtube_candidates(track["subtitle"], track["title"]):
            if cid not in seen:
                cands.append((cid, ctitle, float(hit.get("S") or 1.0)))
                seen.add(cid)
    if not cands:
        return None

    best = None  # (score, det, f, vid, ytitle)
    try:
        step(tid, 2)
        log("  checking self-layering...")
        for i, (vid, ytitle, s_hint) in enumerate(cands[:2]):
            check_cancel()
            try:
                f = download_youtube(vid, work, name=f"lay_{i}")
                if i > 0 and track and not verify_source(f, track, work, 4):
                    f.unlink(missing_ok=True)
                    continue
                rS = s_hint
                if abs(s_hint - 1.0) < 0.015:
                    rs, rS = speed_scan(clip_audio, load_audio(f))
                    if rs < 0.45:
                        f.unlink(missing_ok=True)
                        continue
                det = detect_self_layer(clip_path, clip_audio, f, rS)
            except Cancelled:
                raise
            except Exception as e:
                log("  self-layer check failed:", vid, e)
                continue
            if not det:
                f.unlink(missing_ok=True)
                continue
            sc = det["sim2"] + 0.3 * det["r2"]
            if not best or sc > best[0]:
                if best:
                    best[2].unlink(missing_ok=True)
                best = (sc, det, f, vid, ytitle)
            else:
                f.unlink(missing_ok=True)
            if det["r2"] >= 0.85 and det["sim2"] >= 0.82:
                break

        if not best:
            return None
        _, det, best_f, vid, ytitle = best
        step(tid, 3)
        S = det["S"]
        log(f"  arranging layers for {ytitle} (@ {S:.3f}x, R2={det['r2']:.2f})...")
        orig11 = load_audio(best_f, ASR, 1, speed_filter(S, S))
        anchor_t = det["t1"] + det["l2Start"]
        anchor_src = det["t2"] + det["l2Start"]
        dur_m = det["l2End"] - det["l2Start"]
        placements = arrange_layers(orig11, anchor_t, anchor_src, dur_m, det["g"])
        eq_curve = _measure_edit_eq(clip_path, best_f, S, S, det["t1"]) if det["r2"] >= 0.75 else None
        duration = render_layered(best_f, S, S, det["wet"], placements, work / "full.m4a", clip_rms, eq_curve=eq_curve)
        full11 = load_audio(work / "full.m4a", ASR, 1)
        sim, off = clip_match(clip_audio, full11)
        log(f"  layered {ytitle} ({len(placements)} sections @ {S:.3f}x): match {sim:.3f}, R2={det['r2']:.2f}")
        if sim < REBUILD_MIN:
            (work / "full.m4a").unlink(missing_ok=True)
            return None
        part = matched_part(clip_audio, full11[int(off * ASR): int(off * ASR) + len(clip_audio)], off)
        label = "Layered" + (f" · {S:.2f}×" if abs(S - 1) > 0.02 else "") + (" · reverb" if det["wet"] > 0 else "")
        return {
            "kind": "recreated",
            "label": label,
            "youtubeId": vid,
            "youtubeTitle": ytitle,
            "speed": round(S, 4),
            "pitch": round(S, 4),
            "reverb": det["wet"],
            "eqCurve": eq_curve,
            "clipOffset": off,
            "partStart": round(part[0], 2),
            "partEnd": round(part[1], 2),
            "fullDuration": round(duration, 2),
            "note": "",
            "closest": False,
            "layered": {"speed": float(S), "placements": placements, "fadeIn": 0.35, "eqCurve": eq_curve},
        }
    finally:
        for p in work.glob("lay_*"):
            p.unlink(missing_ok=True)


def scan_megamix_tracks(clip_path, dur, work):
    """Quickly Shazam sliding 10 s windows across a megamix clip to discover its constituent songs."""
    if dur < 18.0:
        return []
    n_win = min(7, max(2, int(dur // 9)))
    starts = np.linspace(0.0, max(0.0, dur - 10.0), n_win)
    found, by_key = [], {}
    seg_wav = work / "mm_seg.wav"
    probe_wav = work / "mm_probe.wav"
    try:
        for t0 in starts:
            check_cancel()
            run([FFMPEG, "-v", "error", "-y", "-ss", f"{float(t0):.2f}", "-t", "10", "-i", str(clip_path), str(seg_wav)])
            for r in (1.0, 1.12, 0.88):
                check_cancel()
                src = seg_wav
                if r != 1.0:
                    run([FFMPEG, "-v", "error", "-y", "-i", str(seg_wav), "-af",
                         f"aresample={SR},asetrate={SR * r:.3f},aresample={SR}", str(probe_wav)])
                    src = probe_wav
                res = shazam(src)
                tr = res.get("track")
                if tr:
                    m = (res.get("matches") or [{}])[0]
                    S, _ = edit_from_skew(r, m.get("timeskew"), m.get("frequencyskew"))
                    k = tr.get("key") or norm(tr.get("title"))
                    if k not in by_key:
                        entry = {"track": tr, "S": S, "windows": [float(t0)]}
                        by_key[k] = entry
                        found.append(entry)
                    else:
                        by_key[k]["windows"].append(float(t0))
                    break
                if cancel_event.wait(0.25):
                    raise Cancelled()
    finally:
        seg_wav.unlink(missing_ok=True)
        probe_wav.unlink(missing_ok=True)
    return found if len(found) >= 2 else []


def make_megamix(tid, work, rec, clip_path, clip_audio, clip_rms, info):
    """Build an extended DJ megamix from constituent songs when no full megamix upload exists."""
    dur = len(clip_audio) / ASR
    log("  scanning clip for megamix songs...")
    found = scan_megamix_tracks(clip_path, dur, work)
    if len(found) < 2:
        return None
    log(f"  megamix songs found: {', '.join(x['track'].get('title', '?') for x in found[:4])}")
    crate, seg_files = [], {}
    try:
        step(tid, 2)
        for i, item in enumerate(found[:4]):
            check_cancel()
            tr = item["track"]
            title, artist = tr.get("title") or "", tr.get("subtitle") or ""
            if not title:
                continue
            try:
                data = json.loads(yt_dlp("--flat-playlist", "-J", f"ytsearch5:{title} {artist}", timeout=120))
            except Cancelled:
                raise
            except Exception:
                continue
            cands = [e for e in (data.get("entries") or [])
                     if e.get("id") and e.get("duration") and 90 <= e["duration"] <= 420
                     and entry_relevant(e, f"{title} {artist}", tr)
                     and not is_loop_upload(e.get("title"), tr)
                     and not is_non_music(e.get("title"), tr)]
            if not cands:
                continue
            vid = cands[0]["id"]
            if vid in seg_files:
                continue
            try:
                f = download_youtube(vid, work, name=f"mm_{i}")
                a11 = load_audio(f, ASR, 1)
            except Cancelled:
                raise
            except Exception:
                continue
            t0 = item["windows"][0]
            seg = clip_audio[int(t0 * ASR): int(min(dur, t0 + 12.0) * ASR)]
            rs, rS = speed_scan(seg, a11)
            S_i = rS if (rs >= 0.30 and 0.70 <= rS <= 1.35) else item["S"]
            if not (0.70 <= S_i <= 1.35):
                f.unlink(missing_ok=True)
                continue
            a11_s = a11 if abs(S_i - 1.0) < 0.005 else load_audio(f, ASR, 1, speed_filter(S_i, S_i))
            if len(a11_s) / ASR < 75.0:
                f.unlink(missing_ok=True)
                continue
            seg_files[vid] = f
            crate.append({
                "vid": vid, "title": title, "artist": artist, "S": S_i,
                "fb": band_features(a11_s), "ch": chroma_features(a11_s), "dur": len(a11_s) / ASR,
            })

        if len(crate) < 2:
            return None
        step(tid, 3)
        log(f"  arranging extended megamix from {len(crate)} tracks...")
        xf_s, hop = 5.0, 256
        mf = int(xf_s * ASR / hop)
        clip_fb, clip_ch = band_features(clip_audio), chroma_features(clip_audio)

        seg_specs = []
        t0 = crate[0]
        lead = find_best_mix_in(clip_fb[:, :mf], clip_ch[:, :mf], t0["fb"], t0["ch"],
                                25.0, min(95.0, t0["dur"] - 8.0), xf_s)
        if lead and lead[1] >= 0.35 and lead[2] >= 0.45:
            lead_end = lead[0] + xf_s
            lead_start = 0.0 if lead_end <= 75.0 else max(0.0, lead_end - 50.0)
            seg_specs.append({"type": "yt", "youtubeId": t0["vid"], "speed": round(t0["S"], 4),
                              "start": round(lead_start, 3), "end": round(lead_end, 3),
                              "fadeIn": 1.0 if lead_start > 2.0 else 0.0, "fadeOut": 0.0})
        seg_specs.append({"type": "clip"})

        pool = crate[1:] if len(crate) >= 3 else crate[1:] + [t0]
        used_vids = set()
        prev = None
        for step_idx in range(min(3, len(pool))):
            best_cand = None
            for tr in pool:
                if tr["vid"] in used_vids and len(pool) > len(used_vids):
                    continue
                if prev is None:
                    m = find_best_mix_in(clip_fb[:, -mf:], clip_ch[:, -mf:], tr["fb"], tr["ch"],
                                         10.0, max(15.0, tr["dur"] - 45.0), xf_s)
                    if m and m[1] >= 0.35 and m[2] >= 0.45 and (not best_cand or m[1] > best_cand[0]):
                        best_cand = (m[1], tr, m[0], None)
                else:
                    p_tr, p_spec = prev
                    tr_res = find_best_transition(
                        p_tr["fb"], p_tr["ch"], tr["fb"], tr["ch"],
                        p_spec["start"] + 38.0, min(p_tr["dur"] - 8.0, p_spec["start"] + 62.0),
                        12.0, max(18.0, tr["dur"] - 45.0), xf_s,
                    )
                    if tr_res and tr_res[2] >= 0.35 and tr_res[3] >= 0.45 and (not best_cand or tr_res[2] > best_cand[0]):
                        best_cand = (tr_res[2], tr, tr_res[1], tr_res[0])
            if not best_cand:
                break
            _, tr, s_in, t_out = best_cand
            if prev is not None and t_out is not None:
                prev[1]["end"] = round(t_out + xf_s, 3)
            used_vids.add(tr["vid"])
            spec = {"type": "yt", "youtubeId": tr["vid"], "speed": round(tr["S"], 4),
                    "start": round(s_in, 3), "end": round(min(tr["dur"], s_in + 55.0), 3),
                    "fadeIn": 0.0, "fadeOut": 0.0}
            seg_specs.append(spec)
            prev = (tr, spec)

        if len(seg_specs) < 2:
            return None
        last = seg_specs[-1]
        if last["type"] == "yt":
            last_dur = next(t["dur"] for t in crate if t["vid"] == last["youtubeId"])
            last["end"] = round(min(last_dur, last["start"] + 90.0), 3)
            if last_dur - last["end"] <= 15.0:
                last["end"] = round(last_dur, 3)
                last["fadeOut"] = 0.0
            elif last["end"] < last_dur - 2.0:
                last["fadeOut"] = 3.0

        duration = render_megamix(clip_path, seg_specs, seg_files, xf_s, work / "full.m4a", clip_rms)
        full11 = load_audio(work / "full.m4a", ASR, 1)
        sim, off = clip_match(clip_audio, full11)
        log(f"  megamix ({len(seg_specs) - 1} songs + clip, {duration:.0f}s): match {sim:.3f}")
        if sim < EXACT_MIN:
            (work / "full.m4a").unlink(missing_ok=True)
            return None
        part = matched_part(clip_audio, full11[int(off * ASR): int(off * ASR) + len(clip_audio)], off)
        return {
            "kind": "recreated",
            "label": "Extended Megamix",
            "youtubeId": crate[0]["vid"],
            "youtubeTitle": " × ".join(t["title"] for t in crate[:3]),
            "speed": round(crate[0]["S"], 4),
            "pitch": round(crate[0]["S"], 4),
            "reverb": 0.0,
            "clipOffset": off,
            "partStart": round(part[0], 2),
            "partEnd": round(part[1], 2),
            "fullDuration": round(duration, 2),
            "note": "",
            "closest": False,
            "megamix": {"xf": xf_s, "segments": seg_specs},
        }
    finally:
        for p in work.glob("mm_*"):
            p.unlink(missing_ok=True)


def make_dj_extended(tid, work, rec, clip_path, clip_audio, hit, closest):
    """Tier 5 fallback: seamlessly DJ-integrate a heavily filtered/SFX/remixed clip into its full base song."""
    cands, seen = [], set()
    if closest and closest.get("youtubeId"):
        cands.append((closest["youtubeId"], closest.get("youtubeTitle") or "", float(closest.get("speed") or 1.0)))
        seen.add(closest["youtubeId"])
    track = hit["track"] if hit else None
    if track:
        for _, cid, ctitle, _ in youtube_candidates(track["subtitle"], track["title"]):
            if cid not in seen:
                cands.append((cid, ctitle, float(hit.get("S") or 1.0)))
                seen.add(cid)
    if not cands:
        return None
    try:
        step(tid, 2)
        for i, (vid, ytitle, s_hint) in enumerate(cands[:2]):
            check_cancel()
            try:
                f = download_youtube(vid, work, name=f"dj_{i}")
                if i > 0 and track and not verify_source(f, track, work, 4):
                    f.unlink(missing_ok=True)
                    continue
                rs, rS = speed_scan(clip_audio, load_audio(f))
                if rs < 0.42:
                    f.unlink(missing_ok=True)
                    continue
                dry = load_audio(f, ASR, 1, speed_filter(rS, rS))
                if len(dry) / ASR < len(clip_audio) / ASR + 20.0:
                    f.unlink(missing_ok=True)
                    continue
                off, conf = align(clip_audio, dry)
                if conf < 5.0:
                    f.unlink(missing_ok=True)
                    continue
                seg = dry[int(off * ASR): int(off * ASR) + len(clip_audio)]
                wet, _ = estimate_reverb(clip_audio, seg)
                mf_dj = measure_matched_filter(clip_path, f, rS, rS, off)
                if mf_dj:
                    rS, off = mf_dj["speed"], mf_dj["off"]
                    eq_curve = None
                    filter_ir_dj = (mf_dj["ir"], mf_dj["n_pre"])
                else:
                    filter_ir_dj = None
                    eq_curve = _measure_edit_eq(clip_path, f, rS, rS, off)
                step(tid, 3)
                log(f"  dj-integrating clip into full song {ytitle} (@ {rS:.3f}x, offset {off:.1f}s)...")
                duration, clip_off = render_dj_extended(
                    clip_path, f, rS, rS, wet, 0.0, off, work / "full.m4a",
                    eq_curve=eq_curve, filter_ir=filter_ir_dj,
                )
                full11 = load_audio(work / "full.m4a", ASR, 1)
                sim, chk_off = clip_match(clip_audio, full11)
                if sim < EXACT_MIN:
                    (work / "full.m4a").unlink(missing_ok=True)
                    f.unlink(missing_ok=True)
                    continue
                part = matched_part(clip_audio, full11[int(chk_off * ASR): int(chk_off * ASR) + len(clip_audio)], chk_off)
                label = "DJ Mix" + (f" · {rS:.2f}×" if abs(rS - 1) > 0.02 else "")
                return {
                    "kind": "recreated",
                    "label": label,
                    "youtubeId": vid,
                    "youtubeTitle": ytitle,
                    "speed": round(rS, 6),
                    "pitch": round(rS, 6),
                    "reverb": wet,
                    "eqCurve": eq_curve,
                    "matchedFilter": bool(mf_dj),
                    "clipOffset": chk_off,
                    "partStart": round(part[0], 2),
                    "partEnd": round(part[1], 2),
                    "fullDuration": round(duration, 2),
                    "note": "",
                    "closest": False,
                    "djMix": {"off": round(off, 4)},
                }
            except Cancelled:
                raise
            except Exception as e:
                log("  dj-extended failed:", vid, e)
                continue
        return None
    finally:
        for p in work.glob("dj_*"):
            p.unlink(missing_ok=True)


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
            if not (work / "cover.jpg").exists():
                save_cover(cover_urls_for(rec, info), work / "cover.jpg")
            names = {} if rec.get("shazamKey") else tiktok_names
            update(tid, status="done", step=4, stepText=STEPS[4], kind=rec.get("kind") or "clip",
                   label=rec.get("label") or "TikTok clip", **(meta | names))
            return
        rebuild = mode == "rebuild" and bool(rec.get("youtubeId"))
        hit, seen_vids = None, set()
        rec["_bestMatch"] = 0.0
        if rebuild and not rec.get("closest") and is_loop_upload(rec.get("youtubeTitle")):
            log("  old rebuild was a loop/snippet upload; re-searching...")
            rebuild = False
        if rebuild and not rec.get("closest") and is_respeed_bootleg(rec.get("youtubeTitle"), rec.get("speed") or 1.0):
            log("  old rebuild was re-speeding a slowed/reverb bootleg upload; re-searching for clean master...")
            rebuild = False
        if rebuild:
            if not (work / "cover.jpg").exists():
                save_cover(cover_urls_for(rec, info), work / "cover.jpg")
            extra = make_full(tid, work, rec, clip_audio, clip_rms, info, True, seen_vids=seen_vids)
            if not rec.get("closest") and (work / "full.m4a").exists():
                sim_rb, _ = clip_match(clip_audio, load_audio(work / "full.m4a", ASR, 1))
                if sim_rb < REBUILD_MIN:
                    log(f"  rebuild match {sim_rb:.3f} (< {REBUILD_MIN:.2f}); re-searching with upgraded engine...")
                    (work / "full.m4a").unlink(missing_ok=True)
                    rebuild = False
                else:
                    log(f"  rebuild verified: match {sim_rb:.3f}")
        if not rebuild:
            for k in ("youtubeId", "youtubeTitle", "reverb", "eqTilt", "eqCurve", "matchedFilter", "masterChar", "clipOffset", "partStart", "partEnd", "note", "closest", "transition", "layered", "megamix", "djMix"):  # fresh search
                rec.pop(k, None)
            step(tid, 1)
            hit = identify(clip, work)
            if hit:
                track = hit["track"]
                images = track.get("images") or {}
                cov = images.get("coverarthq") or images.get("coverart")
                save_cover([cov] + info["covers"], work / "cover.jpg")
                meta.update(title=track.get("title"), artist=track.get("subtitle"), shazamKey=track.get("key"),
                            appleMusicUrl=first_url(track, "https://music.apple.com"), speed=round(hit["S"], 4),
                            pitch=round(hit["P"], 4), kind="clip", label="TikTok clip",
                            **({"coverUrl": cov} if cov else {}))
                rec["_track"] = track
            else:  # Shazam doesn't know it: an upload of the exact sound may still exist
                save_cover(info["covers"], work / "cover.jpg")
                meta.update(tiktok_names, speed=1.0, pitch=1.0, kind="clip", label="TikTok clip")
                rec["_track"] = None
            update(tid, **meta)
            extra = make_full(tid, work, rec, clip_audio, clip_rms, info, False, seen_vids=seen_vids)
        if not rebuild and hit and not (work / "full.m4a").exists() and rec.get("_bestMatch", 0.0) < 0.50:
            tried_keys = set()
            for _ in range(5):
                check_cancel()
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
                alt_extra = make_full(tid, work, rec, clip_audio, clip_rms, info, False, seen_vids=seen_vids, alt_retry=True)
                if (work / "full.m4a").exists():
                    images = track.get("images") or {}
                    cov = images.get("coverarthq") or images.get("coverart")
                    save_cover([cov] + info["covers"], work / "cover.jpg")
                    meta.update(title=track.get("title"), artist=track.get("subtitle"), shazamKey=track.get("key"),
                                appleMusicUrl=first_url(track, "https://music.apple.com"),
                                speed=rec["speed"], pitch=rec["pitch"],
                                **({"coverUrl": cov} if cov else {}))
                    extra = alt_extra
                    break
                if not extra.get("closest") and alt_extra.get("closest"):
                    extra = alt_extra
        if not rebuild and not (work / "full.m4a").exists():
            trans = make_transition(tid, work, clip, clip_audio, hit, info)
            if trans:
                extra = trans
        if not rebuild and not (work / "full.m4a").exists():
            lay = make_layered(tid, work, rec, clip, clip_audio, clip_rms, hit, extra if extra.get("closest") else None)
            if lay:
                extra = lay
        if not rebuild and not (work / "full.m4a").exists():
            mm = make_megamix(tid, work, rec, clip, clip_audio, clip_rms, info)
            if mm:
                extra = mm
        if not rebuild and not (work / "full.m4a").exists():
            dj = make_dj_extended(tid, work, rec, clip, clip_audio, hit, extra if extra.get("closest") else None)
            if dj:
                extra = dj
        dj = make_dj_mix(tid, work, rec | meta | extra, len(clip_audio) / ASR, clip_rms)
        rec.pop("_track", None)
        rec.pop("_bestMatch", None)
        update(tid, status="done", step=4, stepText=STEPS[4], **(meta | extra | dj))
    except Cancelled:
        rec.pop("_track", None)
        rec.pop("_bestMatch", None)
        update(tid, status="done", step=4, stepText=STEPS[4], note="Cancelled on the PC.")
        log(f"  cancelled {tid}")
    except Fail as e:
        rec.pop("_track", None)
        rec.pop("_bestMatch", None)
        update(tid, status="failed", error=str(e))
    except Exception as e:
        rec.pop("_track", None)
        rec.pop("_bestMatch", None)
        traceback.print_exc()
        update(tid, status="failed", error=f"Something went wrong on the PC: {e}")
    finally:
        for f in work.glob("*"):
            if f.name not in ("clip.mp3", "full.m4a", "dj.m4a", "cover.jpg"):
                f.unlink(missing_ok=True)
        r = library.get(tid) or {}
        log(f"done {tid}: {r.get('status', 'deleted')} {r.get('label', '')}")


def worker():
    global current_tid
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
        with lock:
            current_tid = tid
            cancel_event.clear()
        try:
            process(tid, mode)
        except Exception:  # one bad job must never stop the queue
            traceback.print_exc()
        finally:
            with lock:
                current_tid = None
                cancel_event.clear()


def files_of(tid):
    d = JOBS / tid
    return {k: (d / f).stat().st_size for k, f in (("clip", "clip.mp3"), ("full", "full.m4a"), ("dj", "dj.m4a"), ("cover", "cover.jpg"))
            if (d / f).exists()}


def public(rec):
    return {k: v for k, v in rec.items() if not k.startswith("_")} | {"files": files_of(rec["id"])}


# ---------------------------------------------------------------- HTTP API

FILES = {"clip": ("clip.mp3", "audio/mpeg"), "full": ("full.m4a", "audio/mp4"), "dj": ("dj.m4a", "audio/mp4"), "cover": ("cover.jpg", "image/jpeg")}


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
        if p == ["api", "cancel"]:
            return self.send(200, {"ok": True, "cancelled": cancel_job()})
        if len(p) == 4 and p[:2] == ["api", "jobs"] and ID_RE.match(p[2]) and p[3] == "cancel":
            return self.send(200, {"ok": True, "cancelled": cancel_job(p[2])})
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
            cancel_job(tid)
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


def console_commands():
    """Read interactive commands ('stop'/'skip'/'cancel', 'status') from the helper console."""
    while True:
        try:
            line = sys.stdin.readline()
        except Exception:
            break
        if not line:
            break
        cmd = line.strip().lower()
        if cmd in ("stop", "skip", "cancel", "s", "x"):
            tid = cancel_job()
            if tid:
                title = (library.get(tid) or {}).get("title") or tid
                log(f"Cancelling {title} ({tid})...")
            else:
                log("Nothing is currently being checked.")
        elif cmd == "status":
            with lock:
                tid = current_tid
                qsize = work_q.qsize()
            if tid:
                title = (library.get(tid) or {}).get("title") or tid
                log(f"Currently checking: {title} ({tid}), {qsize} queued.")
            else:
                log(f"Idle ({qsize} queued).")


def stop_remote():
    """Ask a running Musify helper on this PC to cancel whatever it is currently checking."""
    req = urllib.request.Request(f"http://127.0.0.1:{PORT}/api/cancel", data=b"{}", method="POST",
                                 headers={"Content-Type": "application/json"})
    try:
        res = json.loads(urllib.request.urlopen(req, timeout=5).read())
    except Exception as e:
        print(f"Couldn't reach Musify helper on port {PORT}: {e}")
        sys.exit(1)
    tid = res.get("cancelled")
    print(f"Cancelled {tid}" if tid else "Nothing is currently being checked.")


def main():
    JOBS.mkdir(parents=True, exist_ok=True)
    if LIB_FILE.exists():
        library.update(json.loads(LIB_FILE.read_text(encoding="utf-8")))
    for tid, rec in library.items():  # finish jobs interrupted by a restart
        if rec.get("status") in ("queued", "working"):
            work_q.put((tid, rec.get("mode", "clip")))
    threading.Thread(target=worker, daemon=True).start()
    if sys.stdin and sys.stdin.isatty():
        threading.Thread(target=console_commands, daemon=True).start()
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Api)
    log(f"Musify helper {VERSION} listening on http://127.0.0.1:{PORT}")
    url = tailscale_url()
    if url:
        log("Phone address:", url)
        log("Pair your phone by opening:", APP_URL + "#pc=" + urllib.parse.quote(url, safe=""))
    else:
        log("Tailscale isn't signed in yet, so your phone can't reach this PC.")
    log("Commands: type 'stop' (or 'skip') + Enter to cancel the current check, or 'status'.")
    server.serve_forever()


# ---------------------------------------------------------------- self-checks

def selftest():
    assert norm("BABY (feat. CAMO & JEY) [Slowed]") == "baby"
    assert version_tag("BABY (feat. CAMO & JEY) [Slowed]") == "Slowed"
    assert "clean" in VERSION_WORDS and "radio edit" in VERSION_WORDS and version_tag("Trust Issues (Clean)") == "Clean"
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
    assert ir_reverb_metrics(clip, clip)[0] < 1.5
    syn25 = clip + 0.25 * convolve(clip, ir)
    assert ir_reverb_metrics(syn25, clip)[0] > 3.0 and estimate_reverb(syn25, clip)[0] in (0.15, 0.22, 0.3)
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
    a_st = np.stack([music, music * 0.9]).astype(np.float32)
    b_st = np.stack([other, other * 0.9]).astype(np.float32)
    tr_xf = int(4.0 * ASR)
    ramp = np.linspace(0.0, 1.0, tr_xf, dtype=np.float32)[None, :]
    tr_clip = np.concatenate([
        a_st[:, int(10 * ASR): int(14 * ASR)],
        a_st[:, int(14 * ASR): int(18 * ASR)] * (1.0 - ramp) + b_st[:, int(15 * ASR): int(19 * ASR)] * ramp,
        b_st[:, int(19 * ASR): int(25 * ASR)],
    ], axis=1)
    stitched, _, wc_a, wc_b = stitch_transition(tr_clip, a_st, b_st, 10.0, 11.0, 0.25, 11.5, sr=ASR, xf_s=0.4)
    assert wc_a > 0.9 and wc_b > 0.9, (wc_a, wc_b)
    assert clip_match(tr_clip.mean(0), stitched.mean(0))[0] > EXACT_MIN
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
    assert not entry_relevant({"title": "Olivia Rodrigo - expectations", "channel": "OliviaRodrigo"}, "Hold on Rowen Drew", {"title": "Hold on"})
    assert not entry_relevant({"title": "Bobby lashley WWE Drew McIntyre", "channel": "WWE"}, "Hold on Rowen Drew", {"title": "Hold on"})
    assert not entry_relevant({"title": "Trying Balboni's Donut Shop London", "channel": "Food"}, "Rowen Drew - Hold on", {"title": "Hold on"})
    assert not entry_relevant({"title": "Original maori haka dance", "channel": "NZ"}, "Haka - Enjoy ur life", {"title": "Enjoy ur life"})
    assert not entry_relevant({"title": "Tory Lanez - The Color Violet", "channel": "Tory Lanez"}, "Say It Tory Lanez", {"title": "Say It"})
    assert entry_relevant({"title": "Tory Lanez - Say It (Shlohmo Remix)", "channel": "Tory Lanez"}, "Say It Tory Lanez remix", {"title": "Say It"})
    assert entry_relevant({"title": "Partition x Streets (TikTok Version)", "channel": "Mix"}, "Partition Beyoncé mashup", {"title": "Partition"})
    assert entry_relevant({"title": "BJ Lips - Love Potions ft. Princess Paparazzi", "channel": "BJ Lips"}, "Love Potions Kryos remix", {"title": "Love Potions (Instrumental Slowed)"})
    assert entry_relevant({"title": "so bitter (instrumental) [super slowed]", "channel": "Stxlkin"}, "so bitter (instrumental) [super slowed] Stxlkin", {"title": "so bitter (instrumental) [super slowed]"})
    global current_tid
    assert cancel_job() is None
    current_tid = "test-job"
    cancel_event.clear()
    assert cancel_job("other") is None and not cancel_event.is_set()
    assert cancel_job() == "test-job" and cancel_event.is_set()
    for fn in (check_cancel, lambda: run([sys.executable, "-c", "pass"])):
        try:
            fn()
            assert False, "expected Cancelled"
        except Cancelled:
            pass
    current_tid = None
    cancel_event.clear()
    ch = chroma_features(music[: 10 * ASR])
    assert ch.shape[0] == 12 and ch.shape[1] > 10 and np.all(np.isfinite(ch))
    t_hp = np.arange(ASR * 2, dtype=np.float32) / ASR
    s60 = np.stack([np.sin(2 * math.pi * 60 * t_hp), np.sin(2 * math.pi * 60 * t_hp)])
    s1k = np.stack([np.sin(2 * math.pi * 1000 * t_hp), np.sin(2 * math.pi * 1000 * t_hp)])
    assert np.sqrt((highpass_stereo(s60, sr=ASR, fc=190.0) ** 2).mean()) < 0.15
    assert np.sqrt((highpass_stereo(s1k, sr=ASR, fc=190.0) ** 2).mean()) > 0.65
    l2_env = np.ones(14 * ASR, dtype=np.float32)
    l2_env[: 3 * ASR] = 0.0
    syn_clip = (music[20 * ASR: 34 * ASR] + 0.8 * l2_env * music[4 * ASR: 18 * ASR]).astype(np.float32)
    syn_det = _find_self_layer_pair(syn_clip, music, syn_clip, music, 1.0, hi_sr=ASR)
    assert syn_det and syn_det["r2"] >= 0.90 and syn_det["sim2"] >= REBUILD_MIN, syn_det
    assert abs(syn_det["t1"] - 20.0) < 0.05 and abs(syn_det["t2"] - 4.0) < 0.05 and abs(syn_det["g"] - 0.8) < 0.1, syn_det
    bad_clip = (music[20 * ASR: 34 * ASR] + 0.8 * l2_env * other[4 * ASR: 18 * ASR]).astype(np.float32)
    assert _find_self_layer_pair(bad_clip, music, bad_clip, music, 1.0, hi_sr=ASR) is None
    syn_st = np.stack([music, music * 0.95]).astype(np.float32)
    mixed = mix_layered(syn_st, [{"t": 23.0, "srcT": 7.0, "dur": 11.0, "gain": 0.8, "anchor": True}], sr=ASR, anchor_fade_in=0.05)
    assert clip_match(syn_clip, mixed.mean(0))[0] > REBUILD_MIN
    dj = dj_crossfade(a_st[:, : 15 * ASR], b_st[:, : 15 * ASR], xf_s=2.0, sr=ASR)
    assert dj.shape[0] == 2 and np.all(np.isfinite(dj)) and 27 * ASR <= dj.shape[1] <= 29 * ASR
    assert clip_match(b_st.mean(0)[3 * ASR: 14 * ASR], dj.mean(0))[0] > EXACT_MIN
    fb_m, ch_m = band_features(music), chroma_features(music)
    k_tgt = int(18.0 * ASR / 256)
    k_w = int(4.0 * ASR / 256)
    mix_hit = find_best_mix_in(fb_m[:, k_tgt:k_tgt + k_w], ch_m[:, k_tgt:k_tgt + k_w], fb_m, ch_m, 10.0, 30.0, xf_s=4.0)
    assert mix_hit and abs(mix_hit[0] - 18.0) < 0.15, mix_hit
    assert is_loop_upload("I get lonely x Coconut (tiktok remix) (best part loop)")
    assert is_loop_upload("Tory Lanez - Say It (only the best part / slowed + reverbed + looped)")
    assert not is_loop_upload("Sailorr x Drake - Coconut x I Get Lonely (Mashup Edit)")
    assert not is_loop_upload("Loop Song (Official Audio)", {"title": "Loop Song"})
    assert is_loop_upload("Drake - Track (snippet)") and is_loop_upload("Song (teaser)")
    assert is_non_music("FINAL FANTASY XIV Benchmark Trailer") and is_non_music("Uber Eats Wrapped - SNL")
    assert not is_non_music("Hard 2 Face Reality (Official Audio)")
    assert measure_eq_curve(clip, clip, sr=ASR) is None
    muffled = apply_eq_curve(np.stack([music[: 10 * ASR], music[: 10 * ASR]]), [0, 0, 0, -2, -6, -10, -10, -10], sr=ASR)
    eq_m = measure_eq_curve(muffled.mean(0), music[: 10 * ASR], sr=ASR)
    assert eq_m is not None and eq_m[5] < -5.0, eq_m
    assert extract_clip_residual(syn_st[:, : 10 * ASR], syn_st[:, : 10 * ASR], sr=ASR) is None
    sfx_clip = syn_st[:, 10 * ASR: 20 * ASR].copy()
    t_sfx = np.arange(int(0.8 * ASR), dtype=np.float32) / ASR
    burst = 0.8 * np.sin(2 * math.pi * 1200 * t_sfx) * np.exp(-t_sfx * 4)
    sfx_clip[:, 3 * ASR: 3 * ASR + len(burst)] += burst[None, :]
    res_sfx = extract_clip_residual(sfx_clip, syn_st[:, 10 * ASR: 20 * ASR], sr=ASR)
    assert res_sfx and res_sfx["kind"] == "sfx" and len(res_sfx["events"]) >= 1, res_sfx
    acc_clip = syn_st[:, 10 * ASR: 20 * ASR].copy()
    t_acc = np.arange(acc_clip.shape[1], dtype=np.float32) / ASR
    acc_tone = 0.45 * np.sin(2 * math.pi * 440 * t_acc) + 0.35 * np.sin(2 * math.pi * 660 * t_acc)
    acc_clip += acc_tone[None, :]
    res_acc = extract_clip_residual(acc_clip, syn_st[:, 10 * ASR: 20 * ASR], sr=ASR)
    assert res_acc and res_acc["kind"] == "accomp", res_acc
    dj_ext, dj_off = stitch_dj_extended(sfx_clip, syn_st, 10.0, sr=ASR)
    assert abs(dj_ext.shape[1] - syn_st.shape[1]) < 2 * ASR and clip_match(sfx_clip.mean(0), dj_ext.mean(0))[0] > EXACT_MIN
    assert cover_urls_for({"coverUrl": "https://a/c.jpg", "youtubeId": "abc123"}, {"covers": ["https://b/t.jpg"]}) == [
        "https://a/c.jpg", "https://i.ytimg.com/vi/abc123/hqdefault.jpg", "https://b/t.jpg"
    ]
    room_ir = np.zeros((2, int(0.45 * ASR)), dtype=np.float32)
    room_ir[:, 0] = 1.0
    room_ir[0, int(0.008 * ASR)] = -0.25
    room_ir[1, int(0.008 * ASR)] = 0.25
    room_ir[0, int(0.023 * ASR)] = 0.20
    room_ir[1, int(0.023 * ASR)] = -0.20
    room_ir[:, int(0.120 * ASR)] = 0.18
    t_tail = np.arange(room_ir.shape[1] - int(0.030 * ASR), dtype=np.float32) / ASR
    room_ir[:, int(0.030 * ASR):] += 0.04 * np.exp(-t_tail * 8.0)[None, :]
    filt_st = apply_filter_ir(syn_st, room_ir, 0)
    mf_syn = extract_filter_ir(filt_st[:, 10 * ASR: 26 * ASR], syn_st, 10.0, sr=ASR)
    assert mf_syn is not None and mf_syn["bs_cv"] > mf_syn["bs_dry"] + 0.015 and mf_syn["bs_full"] > 0.90, mf_syn
    rec_unseen = apply_filter_ir(syn_st[:, : 10 * ASR], mf_syn["ir"], mf_syn["n_pre"])
    assert similarity(band_features(filt_st[:, : 10 * ASR].mean(0), ASR), band_features(rec_unseen.mean(0), ASR)) > 0.90
    assert extract_filter_ir(syn_st[:, 10 * ASR: 26 * ASR], syn_st, 10.0, sr=ASR) is None
    mash_st = syn_st[:, 10 * ASR: 26 * ASR] + 0.55 * np.stack([other[: 16 * ASR], other[: 16 * ASR]])
    assert extract_filter_ir(mash_st, syn_st, 10.0, sr=ASR) is None
    sq_multi = search_queries(
        {"desc": "", "musicTitle": "original sound", "suggested": ["Lancey", "lancey or lancey edit", "black cat"]},
        {"title": "Tayi Shiru", "subtitle": "Abba Jinjina"}, 1.05,
    )
    assert "lancey or lancey edit" in sq_multi and sq_multi.index("lancey or lancey edit") < sq_multi.index("Lancey"), sq_multi
    assert extract_filter_ir(syn_st[:, 10 * ASR: 26 * ASR], filt_st, 10.0, sr=ASR) is None
    assert clean_base_title("Wine Pon you Super Slowed + Reverb") == "Wine Pon you"
    assert is_respeed_bootleg("Doja cat - Wine Pon you Super Slowed + Reverb", 1.3235)
    assert not is_respeed_bootleg("Lancey Faux - Lancey or Lancey (slowed x guitar remix + intro)", 1.052)
    assert not is_respeed_bootleg("Doja Cat - Wine Pon You (Official Audio)", 0.90)
    bl = _dj_blend_overlay(syn_st[:, : 8 * ASR], syn_st[:, 10 * ASR: 18 * ASR], sr=ASR, gain=0.85, duck_db=5.5)
    assert bl.shape == (2, 8 * ASR) and np.all(np.isfinite(bl))
    sub_in = float(np.sqrt(np.mean((syn_st[:, : 8 * ASR] - highpass_stereo(syn_st[:, : 8 * ASR], sr=ASR, fc=190.0)) ** 2)))
    sub_out = float(np.sqrt(np.mean((bl - highpass_stereo(bl, sr=ASR, fc=190.0)) ** 2)))
    assert abs(sub_out - sub_in) / (sub_in + 1e-9) < 0.15
    stereo_src = np.stack([music[: 10 * ASR], 0.75 * music[: 10 * ASR] + 0.25 * other[: 10 * ASR]]).astype(np.float32)
    assert measure_master_character(stereo_src, stereo_src, sr=ASR) is None
    wide_st = apply_master_character(stereo_src, {"width": 1.65, "punchDb": 0.0}, sr=ASR)
    mc_w = measure_master_character(wide_st, stereo_src, sr=ASR)
    assert mc_w is not None and mc_w["width"] >= 1.30, mc_w
    noise_st = np.random.default_rng(11).normal(0, 0.05, (2, 50 * ASR)).astype(np.float32)
    assert compose_dj_upgrade(noise_st, sr=ASR) == (None, 0)
    assert song_names({"title": "Wine Pon You Reverb Slowed", "artist": "ahleleas",
                       "youtubeTitle": "Doja Cat - Wine Pon You (Lyrics) ft. Konshens"}) == ("Wine Pon You", "Doja Cat")
    assert song_names({"title": "Love Me Harder", "artist": "Ariana Grande & The Weeknd"}) == ("Love Me Harder", "Ariana Grande")
    clicks = np.zeros(40 * ASR, np.float32)  # beat grid: a 100 BPM click with accents on beat 1
    for i in range(64):
        j = int((0.3 + i * 0.6) * ASR)
        clicks[j:j + 200] += (1.0 if i % 4 == 0 else 0.5) * np.hanning(200) * np.sin(np.arange(200) * 0.9)
    on_c = onset_curve(band_features(clicks))
    bt_c, steady_c = steady_grid(on_c, track_beats(on_c, tempo_period(on_c)))
    assert steady_c and abs(np.median(np.diff(bt_c)) * HOP / ASR - 0.6) < 0.01
    assert "dj" in FILES
    beat_m = estimate_beat_sec(music)
    assert 0.35 <= beat_m <= 0.75, beat_m
    cm_s = dj_club_master(stereo_src, sr=ASR)
    assert cm_s.shape == stereo_src.shape and np.all(np.isfinite(cm_s))
    r_in = float(np.sqrt(np.mean(stereo_src ** 2)))
    r_out = float(np.sqrt(np.mean(cm_s ** 2)))
    assert abs(r_out - r_in) / (r_in + 1e-9) < 0.05
    print("selftest ok")


def restore_covers():
    """Populate `JOBS/<tid>/cover.jpg` for every done song missing one so the phone app pulls all covers on sync."""
    JOBS.mkdir(parents=True, exist_ok=True)
    if not LIB_FILE.exists():
        print("No library.json found.")
        return
    lib = json.loads(LIB_FILE.read_text(encoding="utf-8"))
    restored = 0
    for tid, rec in lib.items():
        if rec.get("status") != "done":
            continue
        work = JOBS / tid
        cov_out = work / "cover.jpg"
        if cov_out.exists():
            continue
        work.mkdir(parents=True, exist_ok=True)
        urls = cover_urls_for(rec)
        save_cover(urls, cov_out)
        if not cov_out.exists() and rec.get("tiktokUrl"):
            try:
                info = resolve_tiktok(rec["tiktokUrl"])
                save_cover(info["covers"], cov_out)
            except Exception as e:
                log(f"  cover resolve failed for {tid}:", e)
        if cov_out.exists():
            restored += 1
            log(f"  restored cover: {rec.get('title', tid)}")
    print(f"Restored {restored} cover(s).")


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        selftest()
    elif "--stop" in sys.argv or "--cancel" in sys.argv:
        stop_remote()
    elif "--restore-covers" in sys.argv:
        restore_covers()
    else:
        main()
