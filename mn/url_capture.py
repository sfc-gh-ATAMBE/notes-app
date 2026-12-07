"""Capture a recorded session from a web page, headless, into a new meeting.

Given a URL (plus optionally the session name to open, a passcode and a description), a headless
Chromium with a persistent profile opens the page, navigates to the session, finds its media and
saves the audio as the meeting's system track. The usual pipeline then transcribes and summarizes
it, and the meeting is marked unread.

Audio comes from the page's own media stream (HLS/MP4 download, ~real-time x50). If the page only
exposes a stream the downloader can't fetch, the video is played muted-to-the-world and its audio
is recorded in the page with MediaRecorder (takes as long as the video). Nothing plays through the
speakers and the microphone is never used.
"""
import base64
import json
import logging
import queue
import re
import subprocess
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import urlparse

from . import config, db, llm

log = logging.getLogger("mn")

PROFILE_DIR = config.DATA_DIR / "browser-profile"
ZOOM_PROFILE_DIR = config.DATA_DIR / "browser-profile-zoom"  # signed into Zoom via `mn zoom-login`
VIEWPORT = {"width": 1440, "height": 900}  # some players only render at desktop widths
MAX_STEPS = 8            # navigation actions before giving up
NO_MEDIA_TIMEOUT_S = 180
RECORD_GRACE_S = 600     # in-page recording cap: media duration + this
MEDIA_RX = re.compile(r"\.(m3u8|mp4|m4a|mp3|aac)(\?|$)", re.I)
IGNORE_MEDIA_RX = re.compile(r"/sounds?/|ping|notification|beep|chime", re.I)
PLAY_WORDS = r"watch recording|watch now|watch|play|replay|join session|view recording|view session|start"
COOKIE_WORDS = re.compile(r"^(reject all|accept all cookies|accept all|accept|got it|i agree|agree)$", re.I)
# Network failures worth retrying (DNS, offline, resets, timeouts) as opposed to page/content problems.
TRANSIENT_RX = re.compile(r"ERR_INTERNET_DISCONNECTED|ERR_NAME_NOT_RESOLVED|ERR_NETWORK_CHANGED|ERR_CONNECTION_|"
                          r"ERR_TIMED_OUT|ERR_ADDRESS_UNREACHABLE|nodename nor servname|Name or service not known|"
                          r"Temporary failure in name resolution|Connection reset|Connection refused|timed out|"
                          r"Network is unreachable|Input/output error", re.I)
RETRY_DELAYS = (30, 90)  # seconds before the 2nd and 3rd attempts


class CaptureError(RuntimeError):
    pass


# ------------------------------------------------------------------------------------- pure helpers
def site(host):
    """Registrable-ish domain: last two labels (events.snowflake.com -> snowflake.com)."""
    parts = (host or "").lower().split(".")
    return ".".join(parts[-2:]) if len(parts) >= 2 else host or ""


def allowed(href, sites):
    """Navigation may only follow links within the sites the page itself uses."""
    if not href or href.startswith(("#", "javascript:")):
        return True
    host = urlparse(href).hostname
    return host is None or site(host) in sites


def choose_media(urls):
    """Best downloadable media URL seen on the network: a master playlist, else any playlist, else a file."""
    urls = [u for u in dict.fromkeys(urls) if MEDIA_RX.search(u.split("#")[0]) and not IGNORE_MEDIA_RX.search(u)]
    playlists = [u for u in urls if ".m3u8" in u.split("?")[0]]
    if playlists:
        masters = [u for u in playlists if not re.search(r"rendition|chunklist|/\d+p?\.m3u8|index_\d", u)]
        return (masters or playlists)[0]
    return urls[0] if urls else None


def parse_action(text, n):
    """Parse the guided-navigation model reply: {"action": "click"|"done"|"fail", "index": int, "fill": str}."""
    m = re.search(r"\{.*\}", text or "", re.S)
    if not m:
        return None
    try:
        a = json.loads(m.group(0))
    except ValueError:
        return None
    if a.get("action") in ("done", "fail"):
        return a
    if a.get("action") in ("click", "fill") and isinstance(a.get("index"), int) and 0 <= a["index"] < n:
        return a
    return None


def redact(url):
    return re.sub(r"((?:token|signature|sig|policy|key-pair-id|auth)[^=&]*)=[^&]+", r"\1=<redacted>", url or "", flags=re.I)


def is_zoom(url):
    """Zoom cloud-recording links (rec/play or rec/share) on any zoom.us subdomain."""
    p = urlparse(url or "")
    host = (p.hostname or "").lower()
    return (host == "zoom.us" or host.endswith(".zoom.us")) and p.path.startswith("/rec/")


def transient(message):
    return bool(TRANSIENT_RX.search(message or ""))


# ------------------------------------------------------------------------------------- in-page scripts
# Find the target text in this frame, climb to its card, and mark that card's play-like control.
FIND_TARGET_JS = r"""([target, words]) => {
  const norm = s => (s || '').replace(/\s+/g, ' ').trim().toLowerCase();
  const want = norm(target), play = new RegExp('^(' + words + ')\\b', 'i');
  const isPlay = e => play.test(norm(e.innerText || e.getAttribute('aria-label') || e.title || ''));
  const walker = document.createTreeWalker(document.body || document, NodeFilter.SHOW_TEXT);
  let node, best = null;
  while ((node = walker.nextNode())) {
    const t = norm(node.textContent);
    if (t && (t === want || (want.length > 12 && t.includes(want)))) { best = node.parentElement; if (t === want) break; }
  }
  if (!best) return {found: false};
  document.querySelectorAll('[data-mn-target]').forEach(e => e.removeAttribute('data-mn-target'));
  for (let c = best; c && c !== document.body; c = c.parentElement) {
    const ctl = [...c.querySelectorAll('button, a, [role=button]')].find(isPlay);
    if (ctl) { ctl.setAttribute('data-mn-target', '1'); return {found: true, control: norm(ctl.innerText).slice(0, 60), heading: best.innerText.trim().slice(0, 200)}; }
  }
  return {found: true, control: null, heading: best.innerText.trim().slice(0, 200)};
}"""

# Mark the most prominent visible player surface in this frame (video, web-component player or player box).
FIND_PLAYER_JS = r"""() => {
  document.querySelectorAll('[data-mn-play]').forEach(e => e.removeAttribute('data-mn-play'));
  const vis = e => { const r = e.getBoundingClientRect(), s = getComputedStyle(e);
    return r.width >= 200 && r.height >= 110 && s.visibility !== 'hidden' && s.display !== 'none' ? r.width * r.height : 0; };
  const cands = [...document.querySelectorAll('video, mux-player, [class*=player i], [class*=video i], [aria-label*=play i]')];
  let best = null, area = 0;
  for (const e of cands) { const a = vis(e); if (a > area) { best = e; area = a; } }
  if (!best) return null;
  best.setAttribute('data-mn-play', '1');
  return {tag: best.tagName, area};
}"""

# Any media element already playing a real (non-blob) URL, and the longest duration seen.
MEDIA_STATE_JS = r"""() => {
  const out = [];
  const visit = root => root.querySelectorAll('*').forEach(e => {
    if (e.tagName === 'VIDEO' || e.tagName === 'AUDIO') out.push({src: e.currentSrc || e.src || '', dur: e.duration || 0, t: e.currentTime, ended: e.ended});
    if (e.shadowRoot) visit(e.shadowRoot);
  });
  visit(document);
  return out;
}"""

# Compact list of clickable things for guided navigation.
CLICKABLES_JS = r"""() => {
  const out = [];
  document.querySelectorAll('[data-mn-i]').forEach(e => e.removeAttribute('data-mn-i'));
  for (const e of document.querySelectorAll('a, button, [role=button], input, [onclick]')) {
    const r = e.getBoundingClientRect();
    if (r.width < 4 || r.height < 4) continue;
    const label = (e.innerText || e.value || e.getAttribute('aria-label') || e.placeholder || e.title || '').replace(/\s+/g, ' ').trim();
    if (!label && e.tagName !== 'INPUT') continue;
    e.setAttribute('data-mn-i', String(out.length));
    out.push({tag: e.tagName.toLowerCase(), type: e.type || '', label: label.slice(0, 90), href: e.href || ''});
    if (out.length >= 120) break;
  }
  return out;
}"""

# In-page audio recorder (fallback when the stream can't be downloaded directly).
RECORD_JS = r"""async ({chunkMs}) => {
  const visit = (root, acc) => { root.querySelectorAll('*').forEach(e => { if (e.tagName === 'VIDEO' || e.tagName === 'AUDIO') acc.push(e); if (e.shadowRoot) visit(e.shadowRoot, acc); }); return acc; };
  const v = visit(document, []).sort((a, b) => (b.duration || 0) - (a.duration || 0))[0];
  if (!v) return {ok: false, why: 'no media element'};
  v.muted = false; v.volume = 1;
  try { v.currentTime = 0; } catch (e) {}
  await v.play().catch(() => {});
  const src = v.captureStream ? v.captureStream() : v.mozCaptureStream();
  const tracks = src.getAudioTracks();
  if (!tracks.length) return {ok: false, why: 'no audio track (protected media?)'};
  const rec = new MediaRecorder(new MediaStream(tracks), {mimeType: 'audio/webm;codecs=opus'});
  rec.ondataavailable = async ev => { if (!ev.data.size) return;
    const b = new Uint8Array(await ev.data.arrayBuffer()); let s = '';
    for (let i = 0; i < b.length; i += 0x8000) s += String.fromCharCode.apply(null, b.subarray(i, i + 0x8000));
    await window.__mnChunk(btoa(s)); };
  rec.start(chunkMs);
  window.__mnRec = {rec, v};
  v.addEventListener('ended', () => rec.state !== 'inactive' && rec.stop());
  return {ok: true, dur: v.duration || 0};
}"""


# ------------------------------------------------------------------------------------- browser layer
class Browser:
    """Headless Chromium session that navigates to a page's media and saves its audio."""

    def __init__(self, progress):
        self.progress = progress
        self.media_urls = []
        self.media_headers = {}

    # -- lifecycle
    def __enter__(self):
        from playwright.sync_api import sync_playwright
        PROFILE_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._pw = sync_playwright().start()
        self.ctx = self._pw.chromium.launch_persistent_context(
            str(PROFILE_DIR), headless=True, viewport=VIEWPORT,
            args=["--autoplay-policy=no-user-gesture-required", "--mute-audio"])
        self.page = self.ctx.pages[0] if self.ctx.pages else self.ctx.new_page()
        self.ctx.on("request", self._on_request)
        return self

    def __exit__(self, *exc):
        try:
            self.ctx.close()
        finally:
            self._pw.stop()

    def _on_request(self, r):
        if (r.resource_type in ("media", "xhr", "fetch", "other") and MEDIA_RX.search(r.url.split("#")[0])
                and not IGNORE_MEDIA_RX.search(r.url)):
            self.media_urls.append(r.url)
            self.media_headers.setdefault(r.url, dict(r.headers))

    def frames(self):
        return [f for f in self.page.frames if not f.is_detached() and f.url.startswith("http")]

    def sites(self):
        return {site(urlparse(f.url).hostname) for f in self.frames()}

    def _each_frame(self, js, arg=None):
        for f in self.frames():
            try:
                yield f, (f.evaluate(js, arg) if arg is not None else f.evaluate(js))
            except Exception:
                continue

    # -- steps
    def open(self, url):
        self.progress("Opening page")
        self.page.goto(url, wait_until="domcontentloaded", timeout=90000)
        self.settle()

    def settle(self, ms=4000):
        try:
            self.page.wait_for_load_state("networkidle", timeout=15000)
        except Exception:
            pass
        self.page.wait_for_timeout(ms)

    def dismiss_cookies(self):
        hit = False
        for f in self.frames():
            try:
                btn = f.get_by_role("button", name=COOKIE_WORDS).first
                if btn.count() and btn.is_visible():
                    btn.click(timeout=3000)
                    hit = True
            except Exception:
                continue
        return hit

    def enter_passcode(self, passcode):
        sel = ('input[type=password], input[name*=pass i], input[id*=pass i], input[placeholder*=pass i], '
               'input[name*=code i], input[placeholder*=code i]')
        for f in self.frames():
            box = f.locator(sel).first
            try:
                if box.count() and box.is_visible():
                    self.progress("Entering passcode")
                    box.fill(passcode)
                    box.press("Enter")
                    self.settle()
                    return True
            except Exception:
                continue
        return False

    def click(self, locator):
        """Click robustly: late cookie banners or overlays often cover the control."""
        try:
            locator.click(timeout=5000)
            return
        except Exception:
            self.dismiss_cookies()
        try:
            locator.click(timeout=5000)
        except Exception:
            locator.evaluate("e => { e.scrollIntoView({block: 'center'}); e.click(); }")

    def click_target(self, target):
        """Click the play/watch control on the card whose text matches target."""
        for f, r in self._each_frame(FIND_TARGET_JS, [target, PLAY_WORDS]):
            if r and r.get("found"):
                self.progress(f"Opening \u201c{target[:60]}\u201d")
                if r.get("control"):
                    self.click(f.locator("[data-mn-target]").first)
                else:
                    self.click(f.get_by_text(target, exact=False).first)
                self.settle()
                return r.get("heading") or target
        return None

    def press_play(self):
        """Click the largest visible player surface (and call play() on media elements)."""
        best = None
        for f, r in self._each_frame(FIND_PLAYER_JS):
            if r and (not best or r["area"] > best[1]["area"]):
                best = (f, r)
        if not best:
            return False
        box = best[0].locator("[data-mn-play]").first.bounding_box()
        if box:
            self.page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
        for f in self.frames():
            try:
                f.evaluate("() => document.querySelectorAll('video,audio').forEach(v => v.play && v.play().catch(()=>{}))")
            except Exception:
                pass
        self.page.wait_for_timeout(6000)
        return True

    def media_elements(self):
        out = []
        for _, r in self._each_frame(MEDIA_STATE_JS):
            out += r or []
        return out

    def guided_step(self, goal, history):
        """Ask Cortex for the next click when the obvious steps didn't reach a player."""
        from . import snow
        items = []  # (frame, frame-local data-mn-i, item)
        sites = self.sites()
        for f, r in self._each_frame(CLICKABLES_JS):
            for i, it in enumerate(r or []):
                if allowed(it["href"], sites):
                    items.append((f, i, it))
        if not items:
            return None
        listing = "\n".join(f'{n}. <{it["tag"]}{" " + it["type"] if it["type"] else ""}> {it["label"]}'
                            f'{"  -> " + it["href"][:100] if it["href"] else ""}' for n, (_, _, it) in enumerate(items))
        prompt = (
            "You are navigating a web page headlessly to reach and start playing a recorded session video.\n"
            f"Goal: {goal}\nPage title: {self.page.title()[:120]}\nActions so far: {history or 'none'}\n"
            f"Clickable elements:\n{listing}\n\n"
            'Reply with ONLY JSON: {"action":"click","index":N} to click an element, '
            '{"action":"fill","index":N,"fill":"text"} to type into a search box, '
            '{"action":"done"} if a player for the goal is already open, or {"action":"fail","why":"..."}. '
            "Never pick sign-out, register, purchase, share or social links.")
        a = parse_action(llm.feature("capture").complete(prompt, max_tokens=200), len(items))
        if not a or a["action"] in ("done", "fail"):
            return a
        f, i, it = items[a["index"]]
        loc = f.locator(f'[data-mn-i="{i}"]').first
        if a["action"] == "fill":
            loc.fill(str(a.get("fill", ""))[:200]); loc.press("Enter")
        else:
            self.click(loc)
        self.settle()
        a["label"] = it["label"]
        return a

    def title(self):
        try:
            return self.page.title()
        except Exception:
            return ""

    def cookie_header(self, url):
        cookies = self.ctx.cookies([url])
        return "; ".join(f"{c['name']}={c['value']}" for c in cookies)

    # -- capture
    def navigate(self, url, target=None, passcode=None):
        """Drive the page until a media stream is visible. Returns (media_url or None, heading)."""
        self.open(url)
        self.dismiss_cookies()
        if passcode:
            self.enter_passcode(passcode)
        heading, history, targeted = None, [], False
        deadline = time.time() + NO_MEDIA_TIMEOUT_S + MAX_STEPS * 20
        for step in range(MAX_STEPS + 2):
            media = choose_media(self.media_urls)
            if media:
                return media, heading
            if any(m["src"] and not m["src"].startswith("blob:") and m["dur"] for m in self.media_elements()):
                return choose_media(self.media_urls) or None, heading
            if time.time() > deadline:
                break
            if target and not targeted:
                targeted = True
                heading = self.click_target(target) or heading
                if heading:
                    history.append(f"opened card {heading[:60]!r}")
                    continue
            if self.press_play():
                history.append("pressed play")
                if choose_media(self.media_urls):
                    continue
                if any(m["dur"] for m in self.media_elements()):
                    return None, heading  # playing via blob/MSE: record in page
            self.progress(f"Looking for the session (step {step + 1})")
            try:
                a = self.guided_step(target or "the session recording on this page", "; ".join(history[-6:]))
            except Exception as e:
                log.warning("guided navigation unavailable: %s", e)
                a = None
            if not a:
                continue
            if a["action"] == "fail":
                raise CaptureError(f"Couldn't find the session on the page: {a.get('why', 'no route found')}")
            if a["action"] != "done":
                history.append(f"{a['action']} {a.get('label', '')[:40]!r}")
        if any(m["dur"] for m in self.media_elements()):
            return None, heading
        raise CaptureError("No playable recording appeared on the page "
                           "(not posted yet, sign-in needed, or protected media).")

    def download(self, media_url, out_path):
        self.progress("Downloading audio")
        h = self.media_headers.get(media_url, {})
        hdr = {"User-Agent": h.get("user-agent") or self.page.evaluate("navigator.userAgent"),
               "Referer": h.get("referer") or self.page.url}
        if h.get("origin"):
            hdr["Origin"] = h["origin"]
        cookie = self.cookie_header(media_url)
        if cookie:
            hdr["Cookie"] = cookie
        ffmpeg_download(media_url, out_path, hdr)

    def record_in_page(self, out_path):
        from imageio_ffmpeg import get_ffmpeg_exe
        webm = out_path.with_suffix(".webm")
        fh = open(webm, "wb")
        self.ctx.expose_binding("__mnChunk", lambda src, b64: fh.write(base64.b64decode(b64)))
        started = None
        try:
            for f in self.frames():
                try:
                    r = f.evaluate(RECORD_JS, {"chunkMs": 10000})
                except Exception:
                    continue
                if r and r.get("ok"):
                    started = (f, r.get("dur") or 0)
                    break
            if not started:
                raise CaptureError("The player didn't expose audio that can be recorded (protected media?).")
            f, dur = started
            cap = (dur or 4 * 3600) + RECORD_GRACE_S
            t0 = time.time()
            while time.time() - t0 < cap:
                st = f.evaluate("() => { const r = window.__mnRec; return r ? {t: r.v.currentTime, d: r.v.duration, ended: r.v.ended, state: r.rec.state} : null }")
                if not st or st["state"] == "inactive" or st["ended"]:
                    break
                self.progress(f"Recording {_mmss(st['t'])} / {_mmss(st['d'] or 0)}")
                self.page.wait_for_timeout(5000)
            f.evaluate("() => { const r = window.__mnRec; if (r && r.rec.state !== 'inactive') r.rec.stop(); }")
            self.page.wait_for_timeout(3000)
        finally:
            fh.close()
        self.progress("Converting audio")
        r = subprocess.run([get_ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-nostdin", "-i", str(webm),
                            "-vn", "-ac", "1", "-c:a", "aac", "-b:a", "64k", "-y", str(out_path)],
                           capture_output=True, text=True)
        if r.returncode or not out_path.exists():
            raise CaptureError(f"Converting the recorded audio failed: {r.stderr.strip()[-300:]}")
        webm.unlink(missing_ok=True)


def _mmss(s):
    s = int(s or 0)
    return f"{s // 60}:{s % 60:02d}"


def ffmpeg_download(media_url, out_path, headers):
    """Fetch a media URL (HLS playlist or file) straight to mono AAC; no playback involved."""
    from imageio_ffmpeg import get_ffmpeg_exe
    cmd = [get_ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-nostdin",
           "-headers", "".join(f"{k}: {v}\r\n" for k, v in headers.items()),
           "-i", media_url, "-vn", "-ac", "1", "-c:a", "aac", "-b:a", "64k", "-y", str(out_path)]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=3 * 3600)
    if r.returncode or not out_path.exists() or out_path.stat().st_size < 10000:
        out_path.unlink(missing_ok=True)
        raise CaptureError(f"Downloading the stream failed: {redact(r.stderr.strip()[-300:])}")


# ------------------------------------------------------------------------------------- Zoom recordings
# Zoom cloud recordings shared inside the company require a signed-in Zoom session (the passcode
# alone redirects to sign-in). A separate profile holds that session; Chrome is used because the
# SSO sign-in runs in it and its cookies are only readable by Chrome. Zoom's own transcript is not
# served through share links, so the audio is downloaded and transcribed locally.
def _zoom_context(pw, headless=True):
    ZOOM_PROFILE_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    opts = dict(headless=headless, viewport={"width": 1280, "height": 860})
    try:
        return pw.chromium.launch_persistent_context(str(ZOOM_PROFILE_DIR), channel="chrome", **opts)
    except Exception as e:
        raise CaptureError(f"Zoom capture needs Google Chrome installed: {e}") from e


def zoom_login(url=None, timeout_s=600):
    """Open a visible Chrome window so the user can sign into Zoom once (SSO). Returns True when signed in."""
    from playwright.sync_api import sync_playwright
    start = url or "https://zoom.us/signin"
    with sync_playwright() as pw:
        ctx = _zoom_context(pw, headless=False)
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto(start, wait_until="domcontentloaded", timeout=90000)
            deadline = time.time() + timeout_s
            while time.time() < deadline:
                page.wait_for_timeout(2000)
                if _zoom_signed_in(ctx):
                    return True
            return False
        finally:
            ctx.close()


def _zoom_signed_in(ctx):
    # Zoom sets a session cookie for signed-in web users on zoom.us.
    return any(c["name"] in ("_zm_ssid", "zm_aid", "_zm_page_auth") and c["value"]
               for c in ctx.cookies(["https://zoom.us"]))


def fetch_zoom(url, out_path, *, passcode=None, progress=lambda s: None):
    """Download a Zoom cloud recording's audio. Returns {"heading": topic, "start": epoch seconds}."""
    from playwright.sync_api import sync_playwright
    info = {}
    with sync_playwright() as pw:
        ctx = _zoom_context(pw)
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()

            def on_response(r):
                if "/nws/recording/1.0/play/info" in r.url:
                    try:
                        info.update((r.json() or {}).get("result") or {})
                    except Exception:
                        pass
            page.on("response", on_response)
            progress("Opening Zoom recording")
            page.goto(url, wait_until="domcontentloaded", timeout=90000)
            entered = False
            for _ in range(45):
                page.wait_for_timeout(2000)
                if "/signin" in page.url or "/saml/" in page.url:
                    raise CaptureError("Zoom sign-in needed: run `mn zoom-login` once, then retry this capture.")
                box = page.locator("input[type=password]:visible").first
                if not entered and box.count():
                    if not passcode:
                        raise CaptureError("This Zoom recording needs a passcode; pass it with --passcode.")
                    progress("Entering passcode")
                    box.fill(passcode)
                    box.press("Enter")
                    entered = True
                    continue
                if entered and box.count() and page.get_by_text(re.compile("(wrong|incorrect|invalid) passcode", re.I)).count():
                    raise CaptureError("Zoom rejected the passcode.")
                if info.get("mp4Url") or info.get("viewMp4Url"):
                    break
            media = info.get("mp4Url") or info.get("viewMp4Url")
            if not media:
                raise CaptureError("Zoom didn't provide the recording (it may be expired, deleted, or not shared with you).")
            headers = {"User-Agent": page.evaluate("navigator.userAgent"), "Referer": "https://zoom.us/",
                       "Cookie": "; ".join(f"{c['name']}={c['value']}" for c in ctx.cookies([media, page.url]))}
        finally:
            ctx.close()
    progress("Downloading audio")
    log.info("capture: downloading Zoom recording %s", redact(media)[:120])
    ffmpeg_download(media, out_path, headers)
    meet = info.get("meet") if isinstance(info.get("meet"), dict) else {}
    start = info.get("fileStartTime")
    return {"heading": (meet.get("topic") or info.get("topic") or "").strip(),
            "start": start / 1000 if isinstance(start, (int, float)) and start > 0 else None}


def audio_duration(path):
    from imageio_ffmpeg import get_ffmpeg_exe
    r = subprocess.run([get_ffmpeg_exe(), "-hide_banner", "-i", str(path)], capture_output=True, text=True)
    m = re.search(r"Duration: (\d+):(\d+):([\d.]+)", r.stderr)
    return int(m[1]) * 3600 + int(m[2]) * 60 + float(m[3]) if m else 0.0


def fetch_audio(url, out_path, *, target=None, passcode=None, progress=lambda s: None):
    """Open url headlessly, reach the session, and write its audio to out_path.

    Returns the page heading, or {"heading", "start"} when the source knows the recording time."""
    if is_zoom(url):
        return fetch_zoom(url, out_path, passcode=passcode, progress=progress)
    with Browser(progress) as b:
        media, heading = b.navigate(url, target, passcode)
        if media:
            log.info("capture: downloading %s", redact(media)[:160])
            b.download(media, out_path)
        else:
            b.record_in_page(out_path)
        return heading or b.title()


# ------------------------------------------------------------------------------------- jobs
_jobs = {}
_queue: "queue.Queue[str]" = queue.Queue()
_lock = threading.Lock()
_worker = None


def submit(url, *, target=None, passcode=None, description=None, title=None, force=False):
    """Queue a capture; returns the job status. Captures run one at a time.

    The same URL + target is never captured twice by accident: an in-flight or finished capture is
    returned as-is (unless force), and a failed one is retried in place instead of making a new meeting."""
    url = (url or "").strip()
    if urlparse(url).scheme not in ("http", "https"):
        raise ValueError("URL must start with http:// or https://")
    target = (target or "").strip() or None
    prior = _existing(url[:2000], target)
    if prior and prior["status"] == "error":
        return retry(prior["id"], passcode=passcode, title=title)
    if prior and (prior["status"] in ("capturing", "processing") or not force):
        return dict(status(prior["id"]) or {}, existing=True)
    name = (title or target or "").strip()
    mid = db.create_meeting(name or None, time.time(), location=url[:2000])
    db.update_meeting(mid, status="capturing", progress="Queued", captured=1, capture_target=target)
    if description and description.strip():
        from . import meeting_document
        meeting_document.add(mid, "Context: " + description.strip()[:5000], 0.0)
    return _enqueue(mid, url, target, passcode, title)


def _existing(location, target):
    with db.connect() as c:
        r = c.execute("select id, status from meetings where captured=1 and status != 'deleted' and location=? "
                      "and coalesce(capture_target, '') = ? order by created_at desc limit 1",
                      (location, target or "")).fetchone()
    return dict(r) if r else None


def retry(mid, *, passcode=None, title=None):
    """Re-run a failed capture in the same meeting. If its audio was already captured, only reprocess."""
    m = db.get_meeting(mid)
    if not m or not m.get("captured") or m["status"] == "deleted":
        raise LookupError("No captured meeting with that id")
    if m["status"] in ("capturing", "processing"):
        return dict(status(mid) or {}, existing=True)
    if m["status"] != "error":
        raise ValueError(f"Capture is {m['status']}, not failed; nothing to retry")
    audio = config.meeting_dir(mid) / "rec_0" / "system_000.m4a"
    if (config.meeting_dir(mid) / "rec_0" / "chunks.jsonl").exists() and audio.exists() and audio.stat().st_size > 10000:
        db.update_meeting(mid, status="processing", progress="Queued", error=None)
        from . import pipeline
        pipeline.jobs.put(("process", mid))
        return {"job": None, "meeting_id": mid, "state": "captured", "progress": "Reprocessing captured audio",
                "error": None, "title": m["title"], "meeting_status": "processing", "existing": True}
    db.update_meeting(mid, status="capturing", progress="Queued", error=None)
    return _enqueue(mid, m["location"], m.get("capture_target"), passcode, title)


def _enqueue(mid, url, target, passcode, title):
    job = uuid.uuid4().hex[:12]
    with _lock:
        _jobs[job] = {"job": job, "meeting_id": mid, "url": redact(url), "target": target, "state": "queued",
                      "progress": "Queued", "error": None, "_url": url, "_passcode": passcode, "_title": title,
                      "created_at": time.time()}
    _queue.put(job)
    _ensure_worker()
    return public(job)


def public(job):
    with _lock:
        j = _jobs.get(job)
        if not j:
            return None
        out = {k: v for k, v in j.items() if not k.startswith("_")}
    m = db.get_meeting(out["meeting_id"]) or {}
    out.update(meeting_status=m.get("status"), meeting_progress=m.get("progress"), title=m.get("title"),
               meeting_error=m.get("error"))
    if out["state"] == "captured" and m.get("status") in ("done", "error"):
        out["state"] = "done" if m["status"] == "done" else "error"
        out["error"] = out["error"] or m.get("error")
    return out


def status(key):
    """Job status by job id or meeting id."""
    with _lock:
        hit = key if key in _jobs else next((k for k, j in reversed(_jobs.items()) if j["meeting_id"] == key), None)
    if hit:
        return public(hit)
    m = db.get_meeting(key)
    if m and m.get("captured"):
        return {"job": None, "meeting_id": key, "state": m["status"], "progress": m.get("progress"),
                "error": m.get("error"), "title": m["title"], "meeting_status": m["status"]}
    return None


def list_jobs():
    with _lock:
        keys = list(_jobs)
    return [public(k) for k in keys]


def _ensure_worker():
    global _worker
    with _lock:
        if _worker and _worker.is_alive():
            return
        _worker = threading.Thread(target=_run_forever, daemon=True, name="url-capture")
        _worker.start()


def _run_forever():
    while True:
        job = _queue.get()
        try:
            run(job)
        except Exception:
            log.exception("capture job %s crashed", job)


def _set(job, **kw):
    with _lock:
        _jobs[job].update(kw)


def run(job, fetch=fetch_audio, sleep=time.sleep):
    with _lock:
        j = dict(_jobs[job])
    mid = j["meeting_id"]

    def progress(s):
        _set(job, progress=s)
        db.update_meeting(mid, progress=s)

    _set(job, state="capturing")
    d = config.meeting_dir(mid)
    sdir = d / "rec_0"
    sdir.mkdir(parents=True, exist_ok=True, mode=0o700)
    out = sdir / "system_000.m4a"
    attempts = len(RETRY_DELAYS) + 1
    try:
        for attempt in range(1, attempts + 1):
            out.unlink(missing_ok=True)  # never keep a partial file from an earlier attempt
            try:
                got = fetch(j["_url"], out, target=j["target"], passcode=j["_passcode"], progress=progress)
                break
            except Exception as e:
                if attempt == attempts or not transient(str(e)):
                    raise
                delay = RETRY_DELAYS[attempt - 1]
                log.warning("capture %s: network problem (%s); retrying in %ss", mid, str(e)[:200], delay)
                progress(f"Network problem; retrying ({attempt + 1}/{attempts})")
                sleep(delay)
    except Exception as e:
        msg = str(e) if isinstance(e, CaptureError) else f"Capture failed: {e}"
        log.warning("capture %s failed: %s", mid, msg)
        _set(job, state="error", error=msg[:500], progress=None, _passcode=None)
        db.update_meeting(mid, status="error", progress=None, error=msg[:2000])
        return False
    finally:
        _set(job, _passcode=None)  # never kept after the attempt
    meta = got if isinstance(got, dict) else {"heading": got}
    heading = meta.get("heading")
    started = meta.get("start") or time.time()
    dur = audio_duration(out)
    (sdir / "session.json").write_text(json.dumps({"start_epoch": started}))
    (sdir / "chunks.jsonl").write_text(json.dumps({"track": "system", "file": out.name, "start": 0.0}) + "\n")
    fields = dict(status="processing", progress="Queued", rec_started_at=started, rec_stopped_at=started + dur,
                  end_ts=started + dur, error=None)
    if meta.get("start"):
        fields["start_ts"] = started  # the recording's real time, not when it was fetched
    m = db.get_meeting(mid)
    if m["title_is_placeholder"] and heading and not j["_title"] and not j["target"]:
        fields.update(title=heading.strip().splitlines()[0][:200], title_is_placeholder=0)
    db.update_meeting(mid, **fields)
    _set(job, state="captured", progress="Transcribing", audio_seconds=round(dur))
    from . import pipeline
    pipeline.jobs.put(("process", mid))
    log.info("captured %s (%.0fs audio) for %s", redact(j["_url"])[:120], dur, mid)
    return True


def recover():
    """Captures can't resume after a restart: surface them as errors instead of hanging."""
    for m in db.list_meetings(1000):
        if m["status"] == "capturing":
            db.update_meeting(m["id"], status="error", progress=None,
                              error="Capture was interrupted when the app restarted; run it again.")
