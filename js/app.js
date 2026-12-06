import * as DB from "./db.js";
import * as PC from "./pc.js";
import { auraFromBlob, auraFromId } from "./color.js";

const $ = (id) => document.getElementById(id);
const audio = $("audio");
const ms = "mediaSession" in navigator ? navigator.mediaSession : null;
const STATIONS = ["TikTok", "Identify", "Find", "Match", "Ready"];
const ACTIVE = new Set(["waiting", "queued", "working", "saving"]);
const DEFAULTS = { helperUrl: "", capMB: 500, repeat: "one", sort: "added", shuffle: false };
const VIEWS = { all: "Your songs", full: "Full songs", clip: "Clips only", making: "Being made", search: "Search" };
const SORTS = {
  added: ["Recently added", (a, b) => b.addedAt - a.addedAt],
  title: ["A–Z", (a, b) => a.title.localeCompare(b.title)],
  played: ["Most played", (a, b) => (b.plays || 0) - (a.plays || 0) || b.addedAt - a.addedAt],
};
const motionOk = () => !matchMedia("(prefers-reduced-motion: reduce)").matches;

const S = {
  tracks: [],
  settings: { ...DEFAULTS },
  tab: "home", // bottom bar: home | search | playlists
  homeFilter: "all", // the category chip picked on Home
  openPl: null, // the playlist open in the Playlists tab
  filter: "all", // what the song list shows: a category, "pl:<id>", "search", or "none" (playlist overview)
  query: "",
  playlists: [], // [{ id, name, ids: [track ids in order], createdAt }]
  queue: null, // what next/previous walk through: { label, order: [ids as listed], ids: [ids in play order] }
  currentId: null,
  ver: "full",
  pc: "unset",
  urls: new Map(), // object URLs for blobs, keyed "id:kind"
};

// ---------------------------------------------------------------- helpers

function h(tag, props = {}, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(props)) {
    if (v == null || v === false) continue;
    if (k === "class") el.className = v;
    else if (k === "style") el.style.cssText = v;
    else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else el.setAttribute(k, v === true ? "" : v);
  }
  for (const kid of kids.flat()) if (kid != null && kid !== false) el.append(kid);
  return el;
}

function icon(name) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("aria-hidden", "true");
  const use = document.createElementNS("http://www.w3.org/2000/svg", "use");
  use.setAttribute("href", `#i-${name}`);
  svg.append(use);
  return svg;
}

const fmt = (s) => (Number.isFinite(s) && s >= 0 ? `${Math.floor(s / 60)}:${String(Math.floor(s % 60)).padStart(2, "0")}` : "0:00");
const mb = (b) => (b >= 1e9 ? `${(b / 1e9).toFixed(1)} GB` : `${Math.max(0.1, b / 1e6).toFixed(1)} MB`);
const bytesOf = (t) => (t.clipBytes || 0) + (t.fullBytes || 0) + (t.djBytes || 0) + (t.coverBytes || 0);
const current = () => S.tracks.find((t) => t.id === S.currentId);
const byId = (id) => S.tracks.find((t) => t.id === id);
const playable = (t) => t.hasClip || t.hasFull || (t.streamUrl && Date.now() < (t.streamExpires || 0));
// a playlist entry is a song id, or "id#full" / "id#dj" to pin that version
const entryId = (e) => e.split("#")[0];
const entryVer = (e) => e.split("#")[1] || null;
const entryOf = (t, ver) => (ver ? `${t.id}#${ver}` : t.id);
const playlistOf = (f = S.filter) => (f.startsWith("pl:") ? S.playlists.find((p) => p.id === f.slice(3)) : null);
const viewName = () => playlistOf()?.name || VIEWS[S.filter] || VIEWS.all;
// the list follows the tab: Home shows its category, Search everything, Playlists the open playlist (or none)
const syncFilter = () => (S.filter = S.tab === "home" ? S.homeFilter : S.tab === "search" ? "search" : S.openPl ? `pl:${S.openPl}` : "none");
const sorted = () => [...S.tracks].sort((SORTS[S.settings.sort] || SORTS.added)[1]);
// Two kinds of PC work: saving the clip (automatic on share) and making the full song (only when asked).
const isMaking = (t) => ACTIVE.has(t.status) && t.want === "full";
const isSaving = (t) => ACTIVE.has(t.status) && t.want !== "full";

let toastTimer;
function toast(msg) {
  const el = $("toast");
  el.textContent = msg;
  el.classList.add("show");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.remove("show"), 2800);
}

async function patch(t, changes) {
  Object.assign(t, changes);
  await DB.putTrack(t);
}

async function blobUrl(t, kind) {
  const key = `${t.id}:${kind}`;
  if (S.urls.has(key)) return S.urls.get(key);
  const blob = await DB.getBlob(key);
  if (!blob) return null;
  const u = URL.createObjectURL(blob);
  S.urls.set(key, u);
  return u;
}

function dropUrl(t, kind) {
  const key = `${t.id}:${kind}`;
  if (S.urls.has(key)) URL.revokeObjectURL(S.urls.get(key));
  S.urls.delete(key);
}

/** Only TikTok links may come in through the address bar. */
function tiktokUrl(text, cdn = false) {
  try {
    const u = new URL(text);
    const ok = cdn
      ? /(^|\.)(tiktok\.com|tiktokcdn\.com|tiktokcdn-[a-z]+\.com|ibytedtos\.com)$/.test(u.hostname)
      : /(^|\.)tiktok\.com$/.test(u.hostname);
    return u.protocol === "https:" && ok ? u.href : null;
  } catch {
    return null;
  }
}

// ---------------------------------------------------------------- cover art

function artEl(t, cls) {
  const [a1, a2] = t.aura || auraFromId(t.id);
  const el = h("span", { class: `art ${cls}`, style: `--a1:${a1};--a2:${a2}`, "aria-hidden": "true" });
  if (t.hasCover) {
    el.ready = blobUrl(t, "cover").then((u) => {
      if (!u) return;
      const img = h("img", { src: u, alt: "", width: 480, height: 480 });
      el.replaceChildren(img);
      return img.decode().catch(() => {});
    });
  } else {
    el.append(h("span", { class: "art-glyph" }, icon("note")));
  }
  el.ready ??= Promise.resolve();
  return el;
}

function applyAura(t) {
  const [a, b] = t?.aura || (t ? auraFromId(t.id) : ["#6c63ff", "#2b2f7a"]);
  document.documentElement.style.setProperty("--aura", a);
  document.documentElement.style.setProperty("--aura2", b);
}

// ---------------------------------------------------------------- status words

function badge(t) {
  if (t.status === "failed") return ["err", t.want === "full" ? "Couldn't make" : "Couldn't save"];
  if (ACTIVE.has(t.status) && t.status === "waiting" && S.pc !== "on") return ["wait", "Waiting for PC"];
  if (isSaving(t)) return ["wait", "Saving"];
  if (t.hasFull) return t.kind === "recreated" ? ["full", "Recreated"] : ["full", "Full"];
  return ["clip", "Clip"];
}

/** Label for the Find full song button, or null when there's nothing to find. */
function findLabel(t) {
  if (t.hasFull || isMaking(t)) return null;
  if (t.fullCleared && t.youtubeId) return "Get full song again";
  if (t.status === "failed" && t.want === "full") return "Try again";
  if (t.note) return "Search again";
  return "Find full song";
}

function stepOf(t) {
  if (t.status === "done") return 4;
  if (t.status === "saving") return 4;
  return t.step || 0;
}

function makingLine(t, labels) {
  const step = stepOf(t);
  return h("div", { class: `making-line${labels ? " labels" : ""}`, style: `--p:${step / 4}`, "aria-hidden": "true" },
    STATIONS.map((name, i) => h("span", { class: `station ${i < step ? "done" : i === step ? "now" : ""}` }, h("i"), h("span", {}, name))));
}

function stepText(t) {
  if (t.status === "waiting") return S.pc === "on" ? "Sending to your PC…" : "Will start when your PC is on";
  if (t.status === "saving") return "Saving to this phone…";
  if (isSaving(t)) return "Saving the clip…";
  return t.stepText ? `${t.stepText}…`.replace("Ready…", "Ready") : "Waiting for the PC…";
}

// ---------------------------------------------------------------- library

/** What the list shows: { t, entry, ver } rows. A playlist row can pin a version, so a song can be in it twice. */
function visibleRows() {
  const pl = playlistOf();
  if (pl) return pl.ids.map((entry) => ({ t: byId(entryId(entry)), entry, ver: entryVer(entry) })).filter((r) => r.t);
  return visible().map((t) => ({ t, entry: t.id, ver: null }));
}

function visible() {
  if (S.filter === "none") return [];
  const q = S.filter === "search" ? S.query.trim().toLowerCase() : "";
  return sorted().filter((t) => {
    if (S.filter === "full" && !t.hasFull) return false;
    if (S.filter === "clip" && (t.hasFull || isMaking(t))) return false;
    if (S.filter === "making" && !isMaking(t)) return false;
    return !q || `${t.title} ${t.artist}`.toLowerCase().includes(q);
  });
}

function trackSub(t, isCur, ver) {
  if (isMaking(t)) {
    return h("span", { class: "track-sub making-sub" },
      h("span", { class: "row-progress", style: `--p:${Math.max(0.08, stepOf(t) / 4)}`, "aria-hidden": "true" }),
      h("span", {}, stepText(t)));
  }
  const [cls, word] = ver === "dj" && t.hasDj ? ["full", "DJ mix"] : ver === "full" && t.hasFull ? ["full", "Full"] : badge(t);
  const len = t.hasFull && t.fullDuration ? t.fullDuration : t.clipDuration;
  return h("span", { class: "track-sub" },
    isCur ? h("span", { class: "eq", "aria-hidden": "true" }, h("i"), h("i"), h("i")) : null,
    h("span", { class: `tag ${cls}` }, word),
    h("span", { class: "sub-text" }, [t.artist, len ? fmt(len) : ""].filter(Boolean).join(" · ")));
}

function renderLibrary() {
  syncFilter();
  const rows = S.filter === "none" ? [] : visibleRows();
  const list = rows.map((r) => r.t);
  const { tab } = S;
  document.querySelectorAll(".tab").forEach((b) => (b.dataset.tab === tab ? b.setAttribute("aria-current", "page") : b.removeAttribute("aria-current")));
  $("searchBox").hidden = tab !== "search";
  $("chips").hidden = tab !== "home";
  $("plView").hidden = S.filter !== "none";
  $("plBack").hidden = !(tab === "playlists" && S.openPl);
  $("tracks").hidden = S.filter === "none";
  if (S.filter === "none") renderPlaylists();
  const playing = !audio.paused;
  $("tracks").replaceChildren(...rows.map(({ t, entry, ver }) => {
    const isCur = t.id === S.currentId && (!ver || ver === S.ver);
    const art = artEl(t, "art-row");
    return h("li", { class: `track${isCur && !playing ? " paused" : ""}`, "aria-current": isCur ? "true" : null },
      art,
      h("span", { class: "track-text" }, h("span", { class: "track-title" }, t.title), trackSub(t, isCur, ver)),
      h("button", { class: "track-open", type: "button", "aria-label": `Play ${t.title}`, onclick: () => openTrack(t, art, rows, viewName(), entry) }),
      h("button", { class: "icon-btn", type: "button", "aria-label": `Options for ${t.title}`, onclick: () => trackMenu(t, entry) }, icon("more")));
  }));

  // "Jump back in": the songs you played last, as big covers
  const browsing = tab === "home" && S.filter === "all";
  const recent = [...S.tracks].filter((t) => t.lastPlayed).sort((a, b) => b.lastPlayed - a.lastPlayed).slice(0, 8);
  $("shelf").hidden = !(browsing && recent.length >= 3);
  if (!$("shelf").hidden) {
    $("shelfRow").replaceChildren(...recent.map((t) => {
      const art = artEl(t, "art-tile");
      const isCur = t.id === S.currentId;
      return h("button", { class: `tile${isCur ? " current" : ""}${isCur && !playing ? " paused" : ""}`, type: "button",
        "aria-label": `Play ${t.title}`, onclick: () => openTrack(t, art, sorted(), VIEWS.all) },
        h("span", { class: "tile-art" }, art,
          isCur ? h("span", { class: "tile-eq eq", "aria-hidden": "true" }, h("i"), h("i"), h("i")) : null),
        h("span", { class: "tile-title" }, t.title),
        h("span", { class: "tile-sub" }, t.artist || ""));
    }));
  }

  const pl = playlistOf();
  const searching = S.filter === "search";
  $("secHead").hidden = !S.tracks.length || S.filter === "none";
  $("secName").textContent = searching ? (S.query.trim() ? "Results" : "All songs") : viewName();
  $("count").textContent = String(list.length);
  $("sortText").textContent = (SORTS[S.settings.sort] || SORTS.added)[0];
  $("sort").hidden = !!pl; // a playlist keeps the order you built it in
  $("plMore").hidden = !pl;
  $("playRow").hidden = searching || !list.some(playable);
  const counts = { all: S.tracks.length, full: S.tracks.filter((t) => t.hasFull).length,
    clip: S.tracks.filter((t) => !t.hasFull && !isMaking(t)).length, making: S.tracks.filter(isMaking).length };
  document.querySelectorAll(".chip[data-filter]").forEach((c) => {
    c.setAttribute("aria-pressed", String(c.dataset.filter === S.homeFilter));
    c.dataset.count = counts[c.dataset.filter] || "";
  });
  $("empty").hidden = S.tracks.length > 0 || tab !== "home";
  $("plEmpty").hidden = !(pl && S.tracks.length && !rows.length);
  $("noResults").hidden = !(S.tracks.length && !list.length && $("plEmpty").hidden && S.filter !== "none");
}

function chooseView(f) {
  S.homeFilter = VIEWS[f] ? f : "all";
  renderLibrary();
  document.querySelector(`.chip[data-filter="${S.homeFilter}"]`)?.scrollIntoView({ block: "nearest", inline: "nearest", behavior: motionOk() ? "smooth" : "auto" });
}

// ---------------------------------------------------------------- tabs

const tabScroll = {};
function goTab(tab) {
  if (tab === S.tab) {
    if (tab === "playlists" && S.openPl) S.openPl = null; // tapping Playlists again goes back to the list
    else if (tab === "search") $("search").focus();
    scrollTo({ top: 0, behavior: motionOk() ? "smooth" : "auto" });
    renderLibrary();
    return;
  }
  tabScroll[S.tab] = scrollY;
  S.tab = tab;
  renderLibrary();
  scrollTo(0, tabScroll[tab] || 0);
  if (tab === "search") $("search").focus(); // inside the tap, so iOS raises the keyboard
}

function openPlaylist(id) {
  if (S.tab !== "playlists") tabScroll[S.tab] = scrollY;
  S.tab = "playlists";
  S.openPl = id;
  renderLibrary();
  scrollTo(0, 0);
}

/** A playlist's cover: four of its songs as a mosaic, one song's art, or an empty tile. */
function playlistCover(songs) {
  if (songs.length >= 4) return h("span", { class: "pl-cover mosaic", "aria-hidden": "true" }, songs.slice(0, 4).map((t) => artEl(t, "art-q")));
  if (songs.length) return h("span", { class: "pl-cover", "aria-hidden": "true" }, artEl(songs[0], "art-q"));
  return h("span", { class: "pl-cover", "aria-hidden": "true" }, icon("list"));
}

function renderPlaylists() {
  $("plCount").textContent = S.playlists.length ? String(S.playlists.length) : "";
  $("plList").replaceChildren(
    h("li", {}, h("button", { class: "pl-row", type: "button", onclick: () => newPlaylist() },
      h("span", { class: "pl-cover new", "aria-hidden": "true" }, icon("plus")),
      h("span", { class: "track-text" }, h("span", { class: "track-title" }, "New playlist"),
        h("span", { class: "track-sub" }, "Group songs your way")))),
    ...S.playlists.map((p) => {
      const entries = p.ids.filter((e) => byId(entryId(e)));
      const songs = [...new Set(entries.map(entryId))].map(byId);
      return h("li", {}, h("button", { class: "pl-row", type: "button", onclick: () => openPlaylist(p.id) },
        playlistCover(songs),
        h("span", { class: "track-text" }, h("span", { class: "track-title" }, p.name),
          h("span", { class: "track-sub" }, `${entries.length} song${entries.length === 1 ? "" : "s"}`))));
    }));
}

function renderPc() {
  const pill = $("pcPill");
  pill.dataset.state = S.pc;
  $("pcText").textContent = { unset: "Set up PC", on: "PC on", off: "PC offline" }[S.pc];
}

// ---------------------------------------------------------------- player

let positionTimer = 0;
function syncPosition() {
  const d = audio.duration;
  const ok = Number.isFinite(d) && d > 0;
  const seek = $("seek");
  if (!seek.matches(":active") && !$("scrub").classList.contains("dragging")) seek.value = audio.currentTime;
  seek.max = ok ? d : 0;
  const shown = $("scrub").classList.contains("dragging") ? +seek.value : audio.currentTime;
  seek.style.setProperty("--p", ok ? `${(shown / d) * 100}%` : "0%");
  $("cur").textContent = fmt(shown);
  $("dur").textContent = fmt(d);
  $("miniBar").style.width = ok ? `${(audio.currentTime / d) * 100}%` : "0%";
  const now = Date.now();
  if (ms && ok && now - positionTimer > 900) {
    positionTimer = now;
    // Telling iOS the length and position is what makes the lock-screen slider draggable.
    try { ms.setPositionState({ duration: d, position: Math.min(audio.currentTime, d), playbackRate: audio.playbackRate || 1 }); } catch {}
  }
}

function jump(t) {
  if (!Number.isFinite(audio.duration)) return;
  audio.currentTime = Math.max(0, Math.min(audio.duration - 0.05, t));
  positionTimer = 0;
  syncPosition();
}

async function sourceFor(t, ver) {
  const dj = ver === "dj" && t.hasDj && (await blobUrl(t, "dj"));
  if (dj) return { url: dj, ver: "dj" };
  const full = (ver === "full" || ver === "dj") && t.hasFull && (await blobUrl(t, "full"));
  if (full) return { url: full, ver: "full" };
  const clip = t.hasClip && (await blobUrl(t, "clip"));
  if (clip) return { url: clip, ver: "clip" };
  if (t.streamUrl && Date.now() < (t.streamExpires || 0)) return { url: t.streamUrl, ver: "clip" };
  return null;
}

async function artworkFor(t) {
  if (!t.hasCover) return [];
  const blob = await DB.getBlob(`${t.id}:cover`);
  if (!blob) return [];
  const data = await new Promise((r) => { const fr = new FileReader(); fr.onload = () => r(fr.result); fr.readAsDataURL(blob); });
  return [{ src: data, sizes: "480x480", type: blob.type || "image/jpeg" }];
}

async function playTrack(id, { ver, at = 0, autoplay = true, open = false, from = null } = {}) {
  const t = S.tracks.find((x) => x.id === id);
  if (!t) return;
  const want = ver || (t.prefer === "dj" && t.hasDj ? "dj" : t.hasFull && t.prefer !== "clip" ? "full" : "clip");
  const src = await sourceFor(t, want);
  if (!src) {
    toast(S.pc === "on" ? "Still saving this one. Try again in a moment." : "This clip's link expired. Turn your PC on to save it.");
    return;
  }
  const prev = current();
  if (prev && prev.id !== id) { dropUrl(prev, "clip"); dropUrl(prev, "full"); dropUrl(prev, "dj"); }
  S.currentId = id;
  S.ver = src.ver;
  DB.setKV("current", id);
  audio.src = src.url;
  audio.loop = S.settings.repeat === "one";
  if (at > 0) audio.addEventListener("loadedmetadata", () => jump(at), { once: true });
  applyAura(t);
  if (autoplay) audio.play().catch(() => toast("Tap play to start"));
  if (open) openNowPlaying(from);
  patch(t, { lastPlayed: Date.now(), plays: (t.plays || 0) + 1 });
  if (ms) {
    ms.metadata = new MediaMetadata({ title: t.title, artist: t.artist || "", album: t.label || "Musify", artwork: await artworkFor(t) });
  }
  renderAll();
}

// ---------------------------------------------------------------- queue: what plays next

function shuffled(ids, first) {
  const a = ids.filter((id) => id !== first);
  for (let i = a.length - 1; i > 0; i--) {
    const j = Math.floor(Math.random() * (i + 1));
    [a[i], a[j]] = [a[j], a[i]];
  }
  return first ? [first, ...a] : a;
}

/** Next/previous now walk these songs (the category or playlist you played from), shuffled if shuffle is on. */
function setQueue(list, label, first) {
  const order = list.map((x) => x.entry || x.id);
  S.entry = first;
  S.queue = { label, order, ids: S.settings.shuffle ? shuffled(order, first) : order };
  DB.setKV("queue", S.queue);
}

/** The big Play / Shuffle buttons: play everything you're looking at. */
async function playView(shuffle) {
  const list = visibleRows().filter((r) => playable(r.t));
  if (!list.length) return;
  S.settings.shuffle = shuffle;
  S.settings.repeat = "all"; // play through the list, not one song on repeat
  audio.loop = false;
  await DB.setKV("settings", S.settings);
  const first = shuffle ? list[Math.floor(Math.random() * list.length)] : list[0];
  setQueue(list, viewName(), first.entry);
  await playTrack(first.t.id, { ver: first.ver });
  toast(`${shuffle ? "Shuffling" : "Playing"} ${viewName()}`);
}

async function toggleShuffle() {
  S.settings.shuffle = !S.settings.shuffle;
  if (S.settings.shuffle && S.settings.repeat === "one") { S.settings.repeat = "all"; audio.loop = false; } // or it would only loop this song
  await DB.setKV("settings", S.settings);
  if (S.queue) {
    S.queue.ids = S.settings.shuffle ? shuffled(S.queue.order, curEntry()) : S.queue.order;
    DB.setKV("queue", S.queue);
  }
  renderNowPlaying();
}

/** Tapping a song: the one already loaded keeps its place (and resumes if paused); any other starts fresh.
 *  `list` is what it was tapped in, which becomes the queue. */
function openTrack(t, from, list, label, entry = t.id) {
  setQueue(list, label, entry);
  const ver = entryVer(entry);
  const minimized = !$("mini").hidden; // something's already playing in the bar: stay there, the bar opens it
  if (t.id === S.currentId && audio.src && ver && ver !== S.ver) {
    switchVersion(ver).then(() => audio.play().catch(() => {}));
    if (!minimized) openNowPlaying(from);
    return;
  }
  if (t.id === S.currentId && audio.src) {
    if (audio.paused) audio.play().catch(() => {});
    if (!minimized) openNowPlaying(from);
    return;
  }
  playTrack(t.id, { ver, open: !minimized, from });
}

function togglePlay() {
  if (!S.currentId) {
    const first = sorted()[0];
    if (first) playTrack(first.id);
    return;
  }
  if (!audio.src) return playTrack(S.currentId);
  audio.paused ? audio.play().catch(() => {}) : audio.pause();
}

/** The queue entry that's playing (the same song can be in a playlist twice, once per version). */
function curEntry() {
  const ids = S.queue?.order || [];
  return ids.includes(S.entry) && entryId(S.entry) === S.currentId ? S.entry : ids.find((e) => entryId(e) === S.currentId);
}

function step(dir) {
  const ids = (S.queue?.ids || sorted().map((t) => t.id)).filter((e) => { const t = byId(entryId(e)); return t && playable(t); });
  if (!ids.length) return;
  const i = ids.indexOf(curEntry());
  const next = i < 0 ? ids[0] : ids[(i + dir + ids.length) % ids.length];
  S.entry = next;
  playTrack(entryId(next), { ver: entryVer(next) || undefined });
}

/** Switch clip <-> full <-> dj and land on the same moment of the song. */
function switchVersion(ver) {
  const t = current();
  if (!t || ver === S.ver) return;
  const off = t.clipOffset;
  let at = 0;
  if (S.ver !== "clip" && ver !== "clip") {
    at = audio.currentTime;
  } else if (off != null) {
    at = ver === "clip" ? Math.max(0, audio.currentTime - off) : off + audio.currentTime;
  }
  if (ver === "clip" && t.clipDuration && at > t.clipDuration) at = 0;
  patch(t, { prefer: ver });
  playTrack(t.id, { ver, at, autoplay: !audio.paused });
}

function renderPlayState() {
  const playing = !audio.paused;
  for (const id of ["play", "miniPlay"]) {
    const b = $(id);
    b.setAttribute("aria-label", playing ? "Pause" : "Play");
    b.replaceChildren(icon(playing ? "pause" : "play"));
  }
  $("np").classList.toggle("playing", playing);
  document.body.classList.toggle("is-playing", playing);
  document.querySelectorAll(".track[aria-current]").forEach((el) => el.classList.toggle("paused", !playing));
  if (ms) ms.playbackState = playing ? "playing" : "paused";
}

function renderMini() {
  const t = current();
  $("mini").hidden = !t;
  if (!t) return;
  $("miniArt").replaceWith(Object.assign(artEl(t, "art-sm"), { id: "miniArt" }));
  $("miniTitle").textContent = t.title;
  $("miniSub").textContent = [t.artist, S.ver === "dj" ? "DJ mix" : S.ver === "full" ? "Full song" : "TikTok clip"].filter(Boolean).join(" · ");
}

// ---------------------------------------------------------------- now playing

function fact(label, value) {
  return value ? [h("dt", {}, label), h("dd", {}, value)] : [];
}

/** Where the TikTok part sits in the full song: the stretch that matched (an edit can open with another section). */
const partOf = (t) => [t.partStart ?? t.clipOffset ?? 0, t.partEnd ?? (t.clipOffset ?? 0) + (t.clipDuration || 0)];

function renderNowPlaying() {
  const t = current();
  if (!t) return;
  $("npArt").replaceWith(Object.assign(artEl(t, "art-xl"), { id: "npArt" }));
  $("npTitle").textContent = t.title;
  $("npTitle").classList.toggle("long", t.title.length > 38);
  $("npTitle").title = t.title;
  $("npArtist").textContent = t.artist || "";
  // full song present: version switch; being made: the line of stations; otherwise: Find full song
  const vers = $("versions");
  vers.hidden = !(t.hasFull || t.hasDj);
  vers.classList.toggle("has-dj", !!t.hasDj);
  vers.querySelectorAll("button").forEach((b) => {
    const v = b.dataset.ver;
    if (v === "dj") b.hidden = !t.hasDj;
    b.disabled = v === "dj" ? !t.hasDj : v === "full" ? !t.hasFull : !(t.hasClip || t.streamUrl);
    b.setAttribute("aria-checked", String(v === S.ver));
  });
  const label = findLabel(t);
  $("findWrap").hidden = !label;
  if (label) $("findText").textContent = label;
  $("findProgress").hidden = !isMaking(t);
  if (isMaking(t)) {
    $("npMaking").replaceWith(Object.assign(makingLine(t, true), { id: "npMaking" }));
    $("findStep").textContent = stepText(t);
  }
  const djLabel = t.djLabel ? `DJ mix · ${t.djLabel}` : !t.label || /dj|layered/i.test(t.label) ? (t.label || "DJ mix") : `DJ mix · ${t.label}`;
  $("editLine").textContent = S.ver === "dj" ? djLabel : S.ver === "full" ? t.label || "Full song" : "Original TikTok sound";
  $("editLine").classList.toggle("is-clip", S.ver === "clip");
  const part = S.ver !== "clip" && t.clipOffset != null;
  $("toClip").hidden = !part;
  const [p0, p1] = partOf(t);
  $("toClip").setAttribute("aria-label", `Jump to the TikTok part, at ${fmt(p0)}`);
  const pct = (s) => (part && t.fullDuration ? `${Math.min(100, (s / t.fullDuration) * 100)}%` : "0%");
  $("seek").style.setProperty("--s0", pct(p0));
  $("seek").style.setProperty("--s1", pct(p1));

  const rep = S.settings.repeat === "one";
  $("repeat").setAttribute("aria-pressed", String(rep));
  $("repeatText").textContent = rep ? "Repeat this song" : "Play through";
  $("shuffle").setAttribute("aria-pressed", String(!!S.settings.shuffle));
  document.querySelector(".np-from").textContent = S.queue?.label ? `Playing from ${S.queue.label}` : "From your library";

  const speed = t.speed && Math.abs(t.speed - 1) >= 0.01
    ? `${t.speed.toFixed(2)}× (${Math.round(Math.abs(1 - t.speed) * 100)}% ${t.speed < 1 ? "slower" : "faster"})` : null;
  const semis = t.pitch && Math.abs(t.pitch - 1) >= 0.01 ? 12 * Math.log2(t.pitch) : null;
  const reverb = t.reverb > 0 ? (t.reverb < 0.25 ? "Light" : t.reverb < 0.45 ? "Medium" : "Heavy") : t.kind === "recreated" ? "None" : null;
  const lengths = [t.clipDuration && `Clip ${fmt(t.clipDuration)}`, t.hasFull && t.fullDuration && `Full ${fmt(t.fullDuration)}`].filter(Boolean).join(" · ");
  $("facts").replaceChildren(
    ...fact("Status", isSaving(t) ? stepText(t) : t.status === "failed" ? (t.want === "full" ? "Couldn't make the full song" : "Couldn't save the clip") : null),
    ...fact("Version", t.label),
    ...fact("Speed", speed),
    ...fact("Pitch", semis != null ? `${semis > 0 ? "+" : "−"}${Math.abs(semis).toFixed(1)} semitones` : null),
    ...fact("Reverb", reverb),
    ...fact("Clip starts at", t.clipOffset != null && t.hasFull ? fmt(partOf(t)[0]) : null),
    ...fact("Full song from", t.youtubeTitle ? `YouTube · ${t.youtubeTitle}` : null),
    ...fact("Length", lengths),
    ...fact("On this phone", bytesOf(t) ? mb(bytesOf(t)) : null),
    ...fact("Added", new Date(t.addedAt).toLocaleDateString(undefined, { day: "numeric", month: "short", year: "numeric" })));

  const note = t.status === "failed" ? t.error : t.fullCleared ? "The full song was removed to save space. Your PC can make it again." : t.note;
  $("linerNote").hidden = !note;
  $("linerNote").textContent = note || "";

  const acts = [];
  if (t.closest && !t.hasFull && !isMaking(t)) acts.push(h("button", { class: "btn ghost", type: "button", onclick: () => makeClosest(t) }, icon("note"), `Make the closest version (${(t.speed || 1).toFixed(2)}×)`));
  if (t.hasFull) acts.push(h("button", { class: "btn ghost", type: "button", onclick: () => searchAgain(t) }, icon("refresh"), "Wrong version? Search again"));
  if (t.appleMusicUrl) acts.push(h("a", { class: "btn ghost", href: t.appleMusicUrl, target: "_blank", rel: "noopener" }, icon("link"), "Open in Apple Music"));
  $("linerActions").replaceChildren(...acts);
}

let lastFocus;
// The cover grows out of the row you tapped into the big art (View Transitions where the browser has them).
const canMorph = () => typeof document.startViewTransition === "function" && motionOk();

function morph(update, from, toId) {
  if (from) from.style.viewTransitionName = "np-cover";
  const vt = document.startViewTransition(async () => {
    if (from) from.style.viewTransitionName = "";
    await update();
    const to = toId && $(toId);
    if (to) to.style.viewTransitionName = "np-cover";
  });
  vt.finished.finally(() => {
    document.querySelectorAll("[style*='view-transition-name']").forEach((el) => (el.style.viewTransitionName = ""));
  });
}

function openNowPlaying(from) {
  if (!current()) return;
  const np = $("np");
  if (!np.hidden) return;
  lastFocus = document.activeElement;
  const show = async () => {
    np.classList.remove("closing");
    np.hidden = false;
    np.querySelector(".np-scroll").scrollTop = 0;
    renderNowPlaying();
    $("npClose").focus({ preventScroll: true });
    await $("npArt").ready;
  };
  if (from && from.isConnected && canMorph()) return morph(show, from, "npArt");
  // slide up only on this path; the morph already animates, and replaying it there caused a second pull-up
  np.classList.add("entering");
  np.addEventListener("animationend", function done(e) {
    if (e.target !== np) return;
    np.classList.remove("entering");
    np.removeEventListener("animationend", done);
  });
  show();
}

function closeNowPlaying() {
  const np = $("np");
  if (np.hidden) return;
  const back = () => { np.hidden = true; np.classList.remove("closing"); lastFocus?.focus?.({ preventScroll: true }); };
  const row = document.querySelector(".track[aria-current] .art") || document.querySelector(".tile.current .art");
  const rowVisible = row && row.getBoundingClientRect().bottom > 0 && row.getBoundingClientRect().top < innerHeight;
  if (rowVisible && canMorph()) {
    $("npArt").style.viewTransitionName = "np-cover";
    morph(() => { $("npArt").style.viewTransitionName = ""; back(); row.style.viewTransitionName = "np-cover"; }, null, null);
    return;
  }
  np.classList.add("closing");
  setTimeout(back, 280);
}

// swipe down from the top of now playing to close it
(() => {
  const scroller = document.querySelector(".np-scroll");
  let y0 = null;
  scroller.addEventListener("touchstart", (e) => { y0 = scroller.scrollTop <= 0 ? e.touches[0].clientY : null; }, { passive: true });
  scroller.addEventListener("touchmove", (e) => {
    if (y0 == null) return;
    const dy = e.touches[0].clientY - y0;
    $("np").style.transform = dy > 0 ? `translateY(${dy * 0.6}px)` : "";
  }, { passive: true });
  scroller.addEventListener("touchend", (e) => {
    if (y0 == null) return;
    const dy = e.changedTouches[0].clientY - y0;
    $("np").style.transform = "";
    y0 = null;
    if (dy > 120) closeNowPlaying();
  });
})();

// ---------------------------------------------------------------- sheets

function openSheet(id) {
  lastFocus = document.activeElement;
  $(id).hidden = false;
}

function closeSheet(id) {
  $(id).hidden = true;
  lastFocus?.focus?.({ preventScroll: true });
}

function showActions(title, items) {
  $("actionsTitle").textContent = title;
  $("actionsList").replaceChildren(...items.map((it) =>
    h("button", { class: `action${it.danger ? " danger" : ""}`, type: "button", onclick: () => { closeSheet("actions"); it.run(); } },
      icon(it.icon), it.label)));
  openSheet("actions");
  $("actionsList").querySelector("button")?.focus({ preventScroll: true });
}

function trackMenu(t, entry) {
  const isCur = t.id === S.currentId;
  const items = [];
  items.push(isCur && !audio.paused
    ? { label: "Pause", icon: "pause", run: () => audio.pause() }
    : { label: "Play", icon: "play", run: () => (isCur && audio.src ? audio.play().catch(() => {}) : playTrack(t.id)) });
  if (t.hasFull && (t.hasClip || t.streamUrl)) {
    const other = isCur && S.ver !== "clip" ? "clip" : "full";
    items.push({ label: other === "full" ? "Play full song" : "Play TikTok clip", icon: "note",
      run: () => (isCur ? switchVersion(other) : (patch(t, { prefer: other }), playTrack(t.id, { ver: other }))) });
  }
  if (t.hasDj) {
    const targetVer = isCur && S.ver === "dj" ? "full" : "dj";
    items.push({ label: targetVer === "dj" ? "Play DJ mix" : "Play normal full song", icon: "shuffle",
      run: () => (isCur ? switchVersion(targetVer) : (patch(t, { prefer: targetVer }), playTrack(t.id, { ver: targetVer }))) });
  }
  items.push({ label: "About this version", icon: "more", run: () => (isCur ? openNowPlaying() : playTrack(t.id, { open: true, autoplay: false })) });
  if (findLabel(t)) items.push({ label: findLabel(t), icon: "search", run: () => findFull(t) });
  if (t.hasFull) items.push({ label: "Wrong version? Search again", icon: "refresh", run: () => searchAgain(t) });
  if (t.hasFull) items.push({ label: "Remove full song from phone", icon: "trash", run: () => removeFull(t) });
  items.push({ label: "Add to playlist", icon: "list", run: () => addToPlaylistMenu(t) });
  const pl = playlistOf();
  if (pl && entry && pl.ids.includes(entry)) items.push({ label: `Remove from ${pl.name}`, icon: "trash", run: () => togglePlaylist(pl, t, false, entryVer(entry), entry) });
  items.push({ label: t.hasFull ? "Replace full song with a file" : "Add full song from a file", icon: "note", run: () => pickFullFile(t) });
  items.push({ label: "Open on TikTok", icon: "link", run: () => window.open(t.tiktokUrl, "_blank", "noopener") });
  items.push({ label: "Delete from Musify", icon: "trash", danger: true, run: () => confirmDelete(t) });
  showActions(t.title, items);
}

/** A full song you made or got elsewhere (an audio file from the Files app) becomes this song's full version. */
function pickFullFile(t) {
  const input = Object.assign(document.createElement("input"), { type: "file", accept: "audio/*,.mp3,.m4a,.wav,.aac" });
  input.onchange = async () => {
    const file = input.files?.[0];
    if (!file) return;
    const probe = new Audio(URL.createObjectURL(file));
    const duration = await new Promise((r) => { probe.onloadedmetadata = () => r(probe.duration); probe.onerror = () => r(null); });
    URL.revokeObjectURL(probe.src);
    if (!duration) return toast("That file isn't audio this phone can play");
    if (t.id === S.currentId && S.ver !== "clip") await switchVersion("clip");
    dropUrl(t, "full");
    dropUrl(t, "dj");
    await DB.deleteBlob(`${t.id}:dj`);
    await DB.putBlob(`${t.id}:full`, file);
    await patch(t, { hasFull: true, fullBytes: file.size, hasDj: false, djBytes: 0, fullDuration: duration, fullCleared: false, kind: "own",
      label: "Your file", clipOffset: null, partStart: null, partEnd: null, youtubeId: null, youtubeTitle: null,
      closest: false, note: "", prefer: "full" });
    await enforceCap();
    toast(`Full song added to “${t.title}”`);
    renderAll();
  };
  input.click();
}

// ---------------------------------------------------------------- playlists

const savePlaylists = () => DB.setKV("playlists", S.playlists);

/** Ask for a playlist name in a small sheet at the top of the screen; resolves to the name or null. */
function askName(title, initial, action) {
  $("nameTitle").textContent = title;
  $("nameSave").textContent = action;
  $("nameInput").value = initial;
  openSheet("nameSheet");
  $("nameInput").focus(); // straight away, inside the tap, so iOS raises the keyboard
  $("nameInput").select(); // renaming: typing replaces the old name
  return new Promise((resolve) => {
    const done = (v) => {
      $("nameForm").onsubmit = $("nameSave").onclick = $("nameInput").onkeydown = $("nameCancel").onclick = $("nameSheet").onclick = null;
      closeSheet("nameSheet");
      resolve(v);
    };
    // handled directly (not left to form submission), which some embedded browsers block
    const submit = (e) => {
      e.preventDefault();
      const v = $("nameInput").value.trim();
      v ? done(v) : $("nameInput").focus();
    };
    $("nameForm").onsubmit = $("nameSave").onclick = submit;
    $("nameInput").onkeydown = (e) => { if (e.key === "Enter") submit(e); }; // braces: returning false would block typing
    $("nameCancel").onclick = () => done(null);
    $("nameSheet").onclick = (e) => { if (e.target.id === "nameSheet") done(null); };
  });
}

async function newPlaylist(withTrack, ver) {
  const name = await askName("New playlist", "", "Create");
  if (!name) return;
  const p = { id: crypto.randomUUID(), name, ids: withTrack ? [entryOf(withTrack, ver)] : [], createdAt: Date.now() };
  S.playlists.push(p);
  await savePlaylists();
  if (withTrack) {
    toast(`Added to ${name}`);
    renderLibrary();
  } else {
    openPlaylist(p.id);
    openPicker(p); // a new playlist starts by picking its songs
  }
}

// The entries a choice covers: a pinned version (a plain id counts as the full song), or with no version the song in any form.
const coveredBy = (t, ver) => (e) => (ver === "dj" ? e === `${t.id}#dj` : ver === "full" ? e === `${t.id}#full` || e === t.id : entryId(e) === t.id);
const inPlaylist = (p, t, ver) => p.ids.some(coveredBy(t, ver));

/** Songs with a DJ mix pick which version goes in: full song, DJ mix, or both. */
function addToPlaylistMenu(t) {
  const choose = (p) => showActions(`Which “${t.title}”${p ? ` for ${p.name}` : ""}?`, ["full", "dj"].map((ver) => ({
    label: ver === "dj" ? "DJ mix" : "Full song",
    icon: p && inPlaylist(p, t, ver) ? "check" : "plus",
    run: () => (p ? togglePlaylist(p, t, false, ver) : newPlaylist(t, ver)),
  })));
  showActions(`Add “${t.title}” to`, [
    ...S.playlists.map((p) => ({ label: p.name, icon: inPlaylist(p, t) ? "check" : "plus", run: () => (t.hasDj ? choose(p) : togglePlaylist(p, t)) })),
    { label: "New playlist", icon: "plus", run: () => (t.hasDj ? choose(null) : newPlaylist(t)) },
  ]);
}

/** Add or remove a song (or one pinned version of it). `entry` removes exactly that row. */
async function togglePlaylist(p, t, quiet = false, ver = null, entry = null) {
  const had = entry ? p.ids.includes(entry) : inPlaylist(p, t, ver);
  const drop = entry ? (e) => e === entry : coveredBy(t, ver);
  p.ids = had ? p.ids.filter((e) => !drop(e)) : [...p.ids, entryOf(t, ver)];
  await savePlaylists();
  if (!quiet) toast(had ? `Removed from ${p.name}` : `Added to ${p.name}`);
  renderLibrary();
}

function playlistMenu(p) {
  showActions(p.name, [
    { label: "Add or remove songs", icon: "list", run: () => openPicker(p) },
    { label: "Rename", icon: "edit", run: async () => {
      const name = await askName("Rename playlist", p.name, "Save");
      if (!name) return;
      if (S.queue?.label === p.name) { S.queue.label = name; DB.setKV("queue", S.queue); }
      p.name = name;
      await savePlaylists();
      renderAll();
    } },
    { label: "Delete playlist", icon: "trash", danger: true, run: () => showActions(`Delete “${p.name}”? The songs stay in your library.`, [
      { label: "Delete playlist", icon: "trash", danger: true, run: async () => {
        S.playlists = S.playlists.filter((x) => x !== p);
        await savePlaylists();
        S.openPl = null;
        renderLibrary();
        toast("Playlist deleted");
      } },
    ]) },
  ]);
}

let pickerFor = null;
function openPicker(p) {
  pickerFor = p;
  renderPicker();
  openSheet("picker");
}

function renderPicker() {
  const p = pickerFor;
  if (!p) return;
  $("pickerTitle").textContent = p.name;
  // a song with a DJ mix gets a row per version
  $("pickList").replaceChildren(...sorted().flatMap((t) => (t.hasDj ? ["full", "dj"] : [null]).map((ver) => {
    const on = inPlaylist(p, t, ver);
    return h("li", {}, h("button", { class: "pick", type: "button", role: "checkbox", "aria-checked": String(on),
      onclick: async () => { await togglePlaylist(p, t, true, ver); renderPicker(); } },
      artEl(t, "art-sm"),
      h("span", { class: "track-text" }, h("span", { class: "track-title" }, t.title),
        h("span", { class: "track-sub" }, [t.artist, ver === "dj" ? "DJ mix" : t.hasFull ? "Full song" : "Clip"].filter(Boolean).join(" · "))),
      h("span", { class: "check", "aria-hidden": "true" }, icon("check"))));
  })));
}

function confirmDelete(t) {
  showActions(`Delete “${t.title}”? This removes it from this phone and from your PC's list.`, [
    { label: "Delete song", icon: "trash", danger: true, run: () => deleteSong(t) },
  ]);
}

/** The same TikTok shared again (TikTok makes a new link each time): carry on with the song you already have. */
async function keepOriginal(dup, keep) {
  if (!keep.hasClip && dup.streamUrl) await patch(keep, { streamUrl: dup.streamUrl, streamExpires: dup.streamExpires });
  if (dup.id === S.currentId) await playTrack(keep.id, { ver: "clip", at: audio.currentTime, autoplay: !audio.paused });
  await deleteSong(dup, `“${keep.title}” was already in your library`);
}

async function deleteSong(t, message = "Deleted") {
  if (t.id === S.currentId) {
    audio.pause();
    audio.removeAttribute("src");
    S.currentId = null;
    DB.setKV("current", null);
    closeNowPlaying();
  }
  dropUrl(t, "clip"); dropUrl(t, "full"); dropUrl(t, "dj"); dropUrl(t, "cover");
  S.tracks = S.tracks.filter((x) => x !== t);
  await DB.deleteTrack(t.id);
  if (S.playlists.some((p) => inPlaylist(p, t))) {
    for (const p of S.playlists) p.ids = p.ids.filter((e) => entryId(e) !== t.id);
    await savePlaylists();
  }
  const pending = await DB.getKV("forget", []);
  await DB.setKV("forget", [...pending, t.id]);
  toast(message);
  renderAll();
  sync();
}

async function removeFull(t, quiet = false) {
  if (t.id === S.currentId && S.ver !== "clip") await switchVersion("clip");
  dropUrl(t, "full");
  dropUrl(t, "dj");
  await DB.deleteBlob(`${t.id}:full`);
  await DB.deleteBlob(`${t.id}:dj`);
  await patch(t, { hasFull: false, fullBytes: 0, hasDj: false, djBytes: 0, fullCleared: true });
  if (!quiet) toast("Full song removed. The clip stays.");
  renderAll();
}

/** Throw away a wrong full song and search from scratch (not a rebuild of the same source). */
async function searchAgain(t) {
  await removeFull(t, true);
  await patch(t, { fullCleared: false, youtubeId: null, youtubeTitle: null, note: "", closest: false });
  await findFull(t);
}

/** The search found the song but not an exact match: build the closest version anyway, because you asked. */
async function makeClosest(t) {
  await patch(t, { status: "waiting", want: "full", rebuild: true, step: 0, error: "" });
  toast(S.pc === "on" ? "Making the closest version…" : "Will start when your PC is on");
  renderAll();
  sync();
}

/** The only way a full song gets made: the user asked for it. */
async function findFull(t) {
  await patch(t, { status: "waiting", want: "full", rebuild: !!(t.fullCleared && t.youtubeId), step: 0, error: "" });
  toast(S.pc === "on" ? "Finding the full song…" : "Will start when your PC is on");
  renderAll();
  sync();
}

// ---------------------------------------------------------------- storage limit

async function enforceCap(capBytes = S.settings.capMB * 1e6) {
  let total = S.tracks.reduce((n, t) => n + bytesOf(t), 0);
  if (total <= capBytes) return 0;
  let freed = 0;
  const victims = S.tracks.filter((t) => t.hasFull && t.id !== S.currentId)
    .sort((a, b) => (a.lastPlayed || a.addedAt) - (b.lastPlayed || b.addedAt));
  for (const v of victims) {
    if (total <= capBytes) break;
    dropUrl(v, "full");
    dropUrl(v, "dj");
    await DB.deleteBlob(`${v.id}:full`);
    await DB.deleteBlob(`${v.id}:dj`);
    total -= (v.fullBytes || 0) + (v.djBytes || 0);
    freed += (v.fullBytes || 0) + (v.djBytes || 0);
    await patch(v, { hasFull: false, fullBytes: 0, hasDj: false, djBytes: 0, fullCleared: true });
  }
  return freed;
}

async function freeUp() {
  const twoWeeksAgo = Date.now() - 14 * 864e5;
  let freed = 0;
  for (const t of S.tracks.filter((x) => x.hasFull && x.id !== S.currentId && (x.lastPlayed || x.addedAt) < twoWeeksAgo)) {
    dropUrl(t, "full");
    dropUrl(t, "dj");
    await DB.deleteBlob(`${t.id}:full`);
    await DB.deleteBlob(`${t.id}:dj`);
    freed += (t.fullBytes || 0) + (t.djBytes || 0);
    await patch(t, { hasFull: false, fullBytes: 0, hasDj: false, djBytes: 0, fullCleared: true });
  }
  toast(freed ? `Freed ${mb(freed)}` : "Nothing to clear: every full song was played in the last 2 weeks");
  renderAll();
}

function renderStorage() {
  const full = S.tracks.reduce((n, t) => n + (t.fullBytes || 0) + (t.djBytes || 0), 0);
  const rest = S.tracks.reduce((n, t) => n + (t.clipBytes || 0) + (t.coverBytes || 0), 0);
  const cap = S.settings.capMB * 1e6;
  $("mFull").style.width = `${Math.min(100, (full / cap) * 100)}%`;
  $("mClip").style.width = `${Math.min(100, (rest / cap) * 100)}%`;
  const songs = S.tracks.filter((t) => t.hasFull).length;
  $("storageText").textContent = `${mb(full + rest)} of ${mb(cap)} used · ${songs} full song${songs === 1 ? "" : "s"}, ${S.tracks.length} clip${S.tracks.length === 1 ? "" : "s"}`;
  $("cap").value = String(S.settings.capMB);
  $("pcUrl").value = S.settings.helperUrl;
}

// ---------------------------------------------------------------- PC sync

let syncing = false;
let pollTimer;

function schedule() {
  clearTimeout(pollTimer);
  const busy = S.tracks.some((t) => ACTIVE.has(t.status));
  if (document.visibilityState === "visible") pollTimer = setTimeout(sync, busy && S.pc === "on" ? 3000 : 30000);
}

async function collect(base, t, job) {
  const meta = {};
  for (const k of ["title", "artist", "kind", "label", "speed", "pitch", "reverb", "clipOffset", "partStart", "partEnd", "clipDuration",
    "fullDuration", "appleMusicUrl", "youtubeId", "youtubeTitle", "creator", "closest"]) if (job[k] !== undefined && job[k] !== null && job[k] !== "") meta[k] = job[k];
  meta.note = job.note || "";
  meta.djLabel = job.djLabel || ""; // which remix the DJ mix is, or none
  await patch(t, { ...meta, status: "saving", step: 4 });
  renderAll();
  for (const kind of ["cover", "clip", "full", "dj"]) {
    if (!job.files?.[kind]) continue; // a newer clip from the PC replaces the old one
    const blob = await PC.file(base, t.id, kind);
    await DB.putBlob(`${t.id}:${kind}`, blob);
    dropUrl(t, kind);
    const changes = { [`has${kind[0].toUpperCase()}${kind.slice(1)}`]: true, [`${kind}Bytes`]: blob.size };
    if (kind === "cover") changes.aura = (await auraFromBlob(blob).catch(() => null)) || auraFromId(t.id);
    if (kind === "full") changes.fullCleared = false;
    await patch(t, changes);
  }
  if (job.files?.full && !job.files?.dj && t.hasDj) {
    dropUrl(t, "dj");
    await DB.deleteBlob(`${t.id}:dj`);
    await patch(t, { hasDj: false, djBytes: 0 });
    if (t.id === S.currentId && S.ver === "dj" && t.hasFull) await switchVersion("full");
  }
  // The Shortcut's link is the post's sound; the PC's clip is the video's own audio (every layer). Switch to it now, in place.
  if (job.files?.clip && t.id === S.currentId && S.ver === "clip") {
    const at = audio.currentTime, playing = !audio.paused;
    audio.src = await blobUrl(t, "clip");
    audio.addEventListener("loadedmetadata", () => jump(at), { once: true });
    if (playing) audio.play().catch(() => {});
  }
  await PC.freeFiles(base, t.id).catch(() => {});
  const askedForFull = t.want === "full";
  await patch(t, { status: "done", rebuild: false, want: null, streamUrl: t.hasClip ? null : t.streamUrl });
  if (t.id === S.currentId) {
    applyAura(t);
    if (ms) ms.metadata = new MediaMetadata({ title: t.title, artist: t.artist || "", album: t.label || "Musify", artwork: await artworkFor(t) });
  }
  await enforceCap();
  if (askedForFull) toast(t.hasFull ? `“${t.title}” full song is ready` : "No full song found. The clip stays.");
}

async function sync() {
  if (syncing) return;
  syncing = true;
  try {
    const base = S.settings.helperUrl;
    if (!base) { S.pc = "unset"; return; }
    S.pc = await PC.health(base).then(() => "on", () => "off");
    if (S.pc !== "on") return;

    for (const id of await DB.getKV("forget", [])) await PC.forget(base, id).catch(() => {});
    await DB.setKV("forget", []);

    for (const t of S.tracks.filter((x) => x.status === "waiting")) {
      await PC.submit(base, t.id, t.tiktokUrl, t.want !== "full" ? "clip" : t.rebuild ? "rebuild" : "full");
      await patch(t, { status: "queued", stepText: "Waiting for the PC" });
    }
    const { jobs } = await PC.jobs(base);
    const byId = new Map(jobs.map((j) => [j.id, j]));
    let twin;
    for (const t of [...S.tracks]) {
      const j = byId.get(t.id);
      if (!j) {
        if (t.status === "queued" || t.status === "working") await patch(t, { status: "waiting" }); // PC forgot it: send again
        continue;
      }
      if (j.status === "queued" || j.status === "working") {
        await patch(t, { status: j.status, step: j.step || 0, stepText: j.stepText, title: j.title || t.title, artist: j.artist || t.artist });
      } else if (j.status === "failed" && t.status !== "failed" && t.status !== "waiting") {
        await patch(t, { status: "failed", error: j.error });
      } else if (j.status === "done" && (twin = j.twins?.map((id) => S.tracks.find((x) => x.id === id)).find(Boolean))) {
        await keepOriginal(t, twin);
      } else if (j.status === "done" && j.files && Object.keys(j.files).length) {
        await collect(base, t, j);
      } else if (j.status === "done" && ACTIVE.has(t.status) && t.status !== "waiting") {
        await patch(t, { status: "done" }); // finished earlier and already saved
      }
    }
  } catch (e) {
    console.warn("sync:", e);
    if (e?.name === "QuotaExceededError") toast("This phone is out of space for Musify");
  } finally {
    syncing = false;
    renderAll();
    schedule();
  }
}

async function restoreFromPc() {
  const base = S.settings.helperUrl;
  if (!base) return toast("Add your PC's address first");
  try {
    const { jobs } = await PC.jobs(base);
    const have = new Set(S.tracks.map((t) => t.id));
    const missing = jobs.filter((j) => !have.has(j.id) && j.tiktokUrl);
    for (const j of missing) {
      // brings back the clip; full songs come back only when you tap "Get full song again"
      const t = { id: j.id, tiktokUrl: j.tiktokUrl, addedAt: (j.addedAt || Date.now() / 1000) * 1000, title: j.title || "TikTok sound",
        artist: j.artist || "", kind: j.kind, label: j.label, speed: j.speed, pitch: j.pitch, reverb: j.reverb,
        clipOffset: j.clipOffset, partStart: j.partStart, partEnd: j.partEnd, youtubeId: j.youtubeId, youtubeTitle: j.youtubeTitle,
        fullCleared: !!j.youtubeId, status: "waiting", want: "clip", step: 0 };
      S.tracks.push(t);
      await DB.putTrack(t);
    }
    toast(missing.length ? `Restoring ${missing.length} song${missing.length === 1 ? "" : "s"}` : "Everything on your PC's list is already here");
    renderAll();
    sync();
  } catch {
    toast("Couldn't reach your PC");
  }
}

// ---------------------------------------------------------------- arriving from the Shortcut

async function handleLink() {
  if (!location.hash) return;
  const p = new URLSearchParams(location.hash.slice(1));
  history.replaceState(null, "", location.pathname + location.search);
  const pc = p.get("pc") && PC.cleanAddress(p.get("pc"));
  if (pc) {
    S.settings.helperUrl = pc;
    await DB.setKV("settings", S.settings);
    toast("Your PC is paired");
  }
  const link = p.get("add") && tiktokUrl(p.get("add"));
  if (!link) return;
  const stream = p.get("a") && tiktokUrl(p.get("a"), true);
  let t = S.tracks.find((x) => x.tiktokUrl === link);
  if (t) {
    if (stream) await patch(t, { streamUrl: stream, streamExpires: Date.now() + 20 * 3600e3 });
  } else {
    t = {
      id: crypto.randomUUID(), tiktokUrl: link, addedAt: Date.now(), title: "New TikTok sound", artist: "",
      status: "waiting", want: "clip", step: 0, streamUrl: stream, streamExpires: Date.now() + 20 * 3600e3,
    };
    S.tracks.push(t);
    await DB.putTrack(t);
    navigator.storage?.persist?.();
    toast("Added to Musify");
  }
  setQueue(sorted(), VIEWS.all, t.id);
  await playTrack(t.id, { open: true });
}

// ---------------------------------------------------------------- wiring

function renderAll() {
  renderLibrary();
  renderPc();
  renderMini();
  renderPlayState();
  if (!$("np").hidden) renderNowPlaying();
  if (!$("settings").hidden) renderStorage();
}

function wire() {
  $("search").addEventListener("input", (e) => { S.query = e.target.value; renderLibrary(); });
  $("chips").addEventListener("click", (e) => {
    const c = e.target.closest(".chip");
    if (c) chooseView(c.dataset.filter);
  });
  $("tabbar").addEventListener("click", (e) => {
    const b = e.target.closest(".tab");
    if (b) goTab(b.dataset.tab);
  });
  $("plBack").addEventListener("click", () => { S.openPl = null; renderLibrary(); scrollTo(0, 0); });
  $("playAll").addEventListener("click", () => playView(false));
  $("shuffleAll").addEventListener("click", () => playView(true));
  $("plMore").addEventListener("click", () => playlistOf() && playlistMenu(playlistOf()));
  $("plAdd").addEventListener("click", () => playlistOf() && openPicker(playlistOf()));
  $("pickerDone").addEventListener("click", () => closeSheet("picker"));
  $("picker").addEventListener("click", (e) => e.target.id === "picker" && closeSheet("picker"));
  $("shuffle").addEventListener("click", toggleShuffle);
  $("pcPill").addEventListener("click", () => { renderStorage(); openSheet("settings"); });
  $("openSettings").addEventListener("click", () => { renderStorage(); openSheet("settings"); });
  $("closeSettings").addEventListener("click", () => closeSheet("settings"));
  $("settings").addEventListener("click", (e) => e.target.id === "settings" && closeSheet("settings"));
  $("actions").addEventListener("click", (e) => e.target.id === "actions" && closeSheet("actions"));
  $("actionsCancel").addEventListener("click", () => closeSheet("actions"));

  $("savePc").addEventListener("click", async () => {
    const addr = PC.cleanAddress($("pcUrl").value);
    if (!addr) { $("pcResult").textContent = "That doesn't look like an https:// address."; return; }
    S.settings.helperUrl = addr;
    await DB.setKV("settings", S.settings);
    $("pcResult").textContent = "Testing…";
    const ok = await PC.health(addr).then(() => true, () => false);
    $("pcResult").textContent = ok ? "Connected to your PC" : "Can't reach it. Is the PC on, and Tailscale on here?";
    sync();
  });
  $("cap").addEventListener("change", async (e) => {
    S.settings.capMB = +e.target.value;
    await DB.setKV("settings", S.settings);
    const freed = await enforceCap();
    if (freed) toast(`Freed ${mb(freed)} to fit the new limit`);
    renderAll();
  });
  $("freeUp").addEventListener("click", freeUp);
  $("restore").addEventListener("click", restoreFromPc);

  $("findFull").addEventListener("click", () => current() && findFull(current()));
  $("miniOpen").addEventListener("click", () => openNowPlaying($("miniArt")));
  $("sort").addEventListener("click", async () => {
    const keys = Object.keys(SORTS);
    S.settings.sort = keys[(keys.indexOf(S.settings.sort) + 1) % keys.length];
    await DB.setKV("settings", S.settings);
    renderLibrary();
  });
  const top = document.querySelector(".top");
  addEventListener("scroll", () => top.classList.toggle("scrolled", scrollY > 6), { passive: true });
  $("miniPlay").addEventListener("click", togglePlay);
  $("npClose").addEventListener("click", closeNowPlaying);
  $("npMore").addEventListener("click", () => current() && trackMenu(current()));
  $("play").addEventListener("click", togglePlay);
  $("back10").addEventListener("click", () => jump(audio.currentTime - 10));
  $("fwd10").addEventListener("click", () => jump(audio.currentTime + 10));
  $("prev").addEventListener("click", () => (audio.currentTime > 3 ? jump(0) : step(-1)));
  $("next").addEventListener("click", () => step(1));
  $("versions").addEventListener("click", (e) => { const b = e.target.closest("button"); if (b && !b.disabled) switchVersion(b.dataset.ver); });
  $("toClip").addEventListener("click", () => {
    const t = current();
    jump(t?.clipOffset != null ? partOf(t)[0] : audio.currentTime);
    if (audio.paused) audio.play().catch(() => {});
  });
  $("repeat").addEventListener("click", async () => {
    S.settings.repeat = S.settings.repeat === "one" ? "all" : "one";
    audio.loop = S.settings.repeat === "one";
    await DB.setKV("settings", S.settings);
    renderNowPlaying();
  });

  const seek = $("seek");
  seek.addEventListener("input", () => { $("scrub").classList.add("dragging"); syncPosition(); });
  seek.addEventListener("change", () => { $("scrub").classList.remove("dragging"); jump(+seek.value); });

  audio.addEventListener("timeupdate", syncPosition);
  audio.addEventListener("loadedmetadata", () => { positionTimer = 0; syncPosition(); }); // new song: give the lock-screen slider its length now
  audio.addEventListener("seeked", () => { positionTimer = 0; syncPosition(); });
  audio.addEventListener("play", renderPlayState);
  audio.addEventListener("pause", renderPlayState);
  audio.addEventListener("ended", () => S.settings.repeat === "all" && step(1));
  audio.addEventListener("error", () => {
    const t = current();
    if (t && !t.hasClip && t.streamUrl) toast("This clip's link expired. Turn your PC on to save it.");
  });

  document.addEventListener("keydown", (e) => {
    if (e.key !== "Escape") return;
    if (!$("nameSheet").hidden) $("nameCancel").click();
    else if (!$("actions").hidden) closeSheet("actions");
    else if (!$("picker").hidden) closeSheet("picker");
    else if (!$("settings").hidden) closeSheet("settings");
    else closeNowPlaying();
  });
  document.addEventListener("visibilitychange", () => document.visibilityState === "visible" && sync());
  window.addEventListener("hashchange", handleLink);

  if (ms) {
    // Track handlers give previous/next on the lock screen and Control Centre, and AirPods double-click (next)
    // and triple-click (previous); one click is play/pause. iOS shows track OR ±10 s buttons, not both, so the
    // seek ones are cleared. seekto keeps the lock-screen slider draggable.
    const handlers = {
      play: () => audio.play(),
      pause: () => audio.pause(),
      previoustrack: () => (audio.currentTime > 3 ? jump(0) : step(-1)), // like the in-app button: restart, then go back
      nexttrack: () => step(1),
      seekto: (e) => jump(e.seekTime),
      seekbackward: null,
      seekforward: null,
    };
    for (const [k, f] of Object.entries(handlers)) try { ms.setActionHandler(k, f); } catch {}
  }
}

async function start() {
  wire();
  S.settings = { ...DEFAULTS, ...(await DB.getKV("settings", {})) };
  S.tracks = await DB.allTracks();
  S.playlists = await DB.getKV("playlists", []);
  S.queue = await DB.getKV("queue", null);
  const last = await DB.getKV("current", null);
  if (last && S.tracks.some((t) => t.id === last)) {
    S.currentId = last;
    const t = current();
    S.ver = t.prefer === "dj" && t.hasDj ? "dj" : t.hasFull && t.prefer !== "clip" ? "full" : "clip";
    applyAura(t);
    const src = await sourceFor(t, S.ver);
    if (src) { audio.src = src.url; audio.loop = S.settings.repeat === "one"; }
  }
  renderAll();
  await handleLink();
  sync();
  if ("serviceWorker" in navigator) navigator.serviceWorker.register("sw.js").catch(() => {});
}

start();
