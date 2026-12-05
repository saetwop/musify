# Product

<!-- impeccable:product-schema 1 -->

## Platform

web

## Stack

Plain static HTML/CSS/JS, no framework or build step (user's choice). Hosted on GitHub Pages at `saetwop.github.io/musify`. A Python helper (`helper/`) runs on the user's Windows PC and is reached from the phone through Tailscale HTTPS.

## Users

One person: the owner, listening on an iPhone in Safari. They find songs on TikTok, mostly slowed, sped-up, reverb and remix edits of songs that are hard or impossible to find elsewhere, and want to keep listening to exactly those versions like they would in Spotify: screen locked, app in the background, on repeat.

## Product Purpose

Musify turns a TikTok sound into a song in a personal music library. From TikTok: Share → More → the "Play Tiktok Audio" Shortcut sends the post to Musify, which plays it immediately; when the PC is on it saves the clip to the phone. Only when the user taps **Find full song** does the helper identify the song with Shazam and produce a full-length version of that exact edit: the released version when one exists, otherwise the original song recreated at the clip's measured speed, pitch and reverb. The user decided this must never run automatically on share. Success: any TikTok edit the user loves becomes a full-length, loopable track that plays with the screen locked.

## Positioning

It plays the exact TikTok edit, not the closest official song. Spotify and Apple Music only offer released versions; Musify measures the edit (Shazam speed/pitch skew) and rebuilds it full-length.

## Operating Context

- Adding: TikTok share sheet → iOS Shortcut → opens Musify in Safari with the TikTok link and the clip's direct audio link.
- Listening: mostly with the phone locked or Musify in the background; control comes from the lock screen / Control Center (play/pause, ±10 s, drag-to-scrub) as much as from the app.
- The PC is only needed while a song is being made. Finished songs move to the phone and the PC deletes its copy.
- Away from home the phone reaches the PC through Tailscale.

## Capabilities and Constraints

- Repeat-one is on by default.
- Seeking: ±10 s buttons in the app and on the lock screen, plus a draggable lock-screen slider (Media Session `seekto`).
- Versions per track: the TikTok clip (always) and a full version (when found or recreated). Labels must say which is which: "TikTok clip", "Official [version] release", "Recreated · 0.89× + reverb".
- Storage: songs are stored on the phone (IndexedDB) up to a cap the user sets; every track keeps a small recipe so cleared full versions can be rebuilt by the PC. The PC keeps no audio, only the recipe list.
- Can't run on the phone alone: YouTube download, Shazam fingerprinting and audio processing need the PC. Web pages can't read TikTok's audio bytes (no CORS), so saving a clip also needs the PC.
- TikTok audio links expire after about 31 hours.
- Real remixes (new beats, mashups) can't be recreated; slowed/sped-up edits can, reverb approximately. Mashups and fan edits are found when someone uploaded them to YouTube: an upload counts only if its audio contains the clip unchanged. A full song that doesn't match the clip is never saved; the user gets the clip and a note instead.
- Musify is used in a Safari tab, not added to the Home Screen: the Shortcut opens Safari, and Home Screen web apps have separate storage on iOS.

## Brand Commitments

Name: **Musify** (user's choice). No other brand assets exist. It must not use Spotify's or TikTok's logos or brand text.

## Evidence on Hand

None beyond the user's own library. No testimonials, users or metrics exist.

## Product Principles

1. The exact edit is the product. Never silently swap it for a different version; always say which version is playing.
2. Locked-screen listening is the main mode, so lock-screen controls get the same care as in-app ones.
3. Nothing piles up. The PC keeps no audio, and phone storage stays under the user's cap.
4. Adding a song is one share action. Finding the full song is the user's choice, one tap, and shows its progress station by station.

## Visual Direction (user-pinned)

The user supplied a direction to follow: true obsidian black canvas (#0B0B0E), an aura colour extracted from the playing song's cover used as a diffused glow and for active states, frosted-glass floating elements (pill mini player, sheets) with a 1px translucent border, Plus Jakarta Sans with white titles and #8A8A93 secondary text, spring motion, play/pause morph, a scrubber that thickens while dragging. Desktop-only parts of that brief (three-pane layout, hover lifts, lyrics, tour dates) were translated to phone equivalents or dropped.

## Accessibility & Inclusion

No specific requirement given. Baseline: readable contrast on dark surfaces, labelled controls for VoiceOver, touch targets at least 44 px.
