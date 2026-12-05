# Musify

Your TikTok sounds as a music library on your iPhone: they play with the screen locked, on repeat, with
±10 s and a draggable slider on the lock screen. When you ask, your PC finds the full song in the exact
version of the edit (the released slowed/sped-up version, or the original rebuilt at the clip's measured
speed, pitch and reverb).

- **App:** `index.html`, `css/`, `js/`, served by GitHub Pages at https://saetwop.github.io/musify/
- **PC helper:** `helper/` (Python). Saves clips, runs Shazam + YouTube + the audio matching, then hands
  files to the phone and deletes its own copy. Only a tiny list of song recipes stays on the PC.

## One-time setup

1. **Tailscale** (free) on the PC and the iPhone, signed in to the same account.
   In the Tailscale admin console, under DNS, turn on **MagicDNS** and **HTTPS Certificates**.
2. On the PC, share the helper with your own devices (run once; it stays on):
   ```
   tailscale serve --bg 8787
   ```
3. Start the helper: double-click `helper/start-musify.bat`. The first run installs its Python packages.
   It prints a **pairing link**; open that link once in Safari on the iPhone.
4. Update the **Play Tiktok Audio** Shortcut so it opens Musify instead of the raw audio:
   1. Delete the last block, **Open Updated Text**.
   2. Add **URL Encode**, with **Updated Text** as input.
   3. Add **Text** and fill it with `https://saetwop.github.io/musify/#a=`, then the **URL Encoded Text**
      variable, then `&add=`, then the **URLs** variable (from Get URLs from Input).
   4. Add **Open URLs** with the **Text** as input.

## Using it

- TikTok → Share → More → **Play Tiktok Audio**. Musify opens in Safari and plays the sound. If the PC is
  on, the clip is saved to the phone (TikTok's links stop working after about a day).
- Tap **Find full song** on a song when you want the whole thing. Nothing is searched automatically.
  The PC tries, in order: the exact release Shazam names; a YouTube upload whose audio contains your clip
  unchanged (how edits and mashups are found); the original song rebuilt at the clip's speed, pitch and reverb.
  A result that doesn't sound like your clip (a mashup with no upload, heavy talking) is not saved.
- Settings → storage limit: over it, the full songs played longest ago are removed (clips stay) and can be
  made again from their recipe.

Use Musify as a Safari tab, not from the Home Screen: on iOS, Home Screen web apps keep separate storage
from Safari, and the Shortcut always opens Safari.

## Checks

```
helper\.venv\Scripts\python.exe -I helper\musify_helper.py --selftest
```

Downloading from YouTube and TikTok is against their terms of service. Musify is for personal listening.
