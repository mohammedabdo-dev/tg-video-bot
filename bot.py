#!/usr/bin/env python3
"""Telegram video downloader bot.

Send it a TikTok / YouTube / Instagram / X link and it sends the video back.
Rules:
  * always the best quality the site offers, no re-encoding;
  * if the file fits Telegram's 50 MB bot upload cap -> send it as a video;
  * if it is bigger -> keep it on the bot host and send a direct download link
    (with size and resolution) that stays alive for a couple of hours.

Two run modes:
  * webhook (PORT set)   - needed on hosts that sleep without inbound traffic (Render, Koyeb)
  * long polling         - a normal always-on box (VPS, phone with Termux)
"""
import hashlib
import hmac
import json
import os
import queue
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

TOKEN = os.environ.get("BOT_TOKEN", "").strip()
ALLOWED = {c.strip() for c in os.environ.get("ALLOWED_CHAT_IDS", "").split(",") if c.strip()}
YTDLP = os.environ.get("YTDLP", shutil.which("yt-dlp") or "yt-dlp")
FFMPEG = os.environ.get("FFMPEG", shutil.which("ffmpeg") or "ffmpeg")
FFPROBE = os.environ.get("FFPROBE", shutil.which("ffprobe") or "ffprobe")
COOKIES = os.environ.get("COOKIES_FILE", "")
PORT = int(os.environ.get("PORT", "0") or 0)
WEBHOOK_SECRET = os.environ.get("WEBHOOK_SECRET", "hook")
BASE_URL = ""  # set in main()/run_webhook()

MAX_UPLOAD = 49 * 1024 * 1024          # Telegram bots can upload 50 MB
MAX_SOURCE = int(os.environ.get("MAX_SOURCE_MB", "500")) * 1024 * 1024
LINK_TTL = int(os.environ.get("LINK_TTL_MINUTES", "120")) * 60
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

MAX_UP_INPUT = int(os.environ.get("MAX_UP_MB", "20")) * 1024 * 1024   # Bot API getFile cap
MAX_UP_SECONDS = int(os.environ.get("MAX_UP_SECONDS", "40"))
UP_CRF = int(os.environ.get("UP_CRF", "18"))
CLEAN_BPP = float(os.environ.get("UP_CLEAN_BPP", "0.10"))
UP_PRESET = os.environ.get("UP_PRESET", "veryfast")
UP_DEADLINE = int(os.environ.get("UP_DEADLINE_SECONDS", "900"))

JOBS = queue.Queue(maxsize=20)
UPJOBS = queue.Queue(maxsize=3)
PENDING = {}
PENDING_LOCK = threading.Lock()
UPMODE = {}                 # chat_id -> expiry: he tapped "علي جودة فيديو"
UPPICK = {}                 # key -> (expiry, chat_id, user_id, media)
UPFILES = {}                # key -> {"path", "expires", "name", "caption"}
UPFILE_TTL = 6 * 3600
UPMODE_LOCK = threading.Lock()
INSPECTIONS = threading.BoundedSemaphore(3)
CHOICE_TTL = 15 * 60
UPDATES = ["message", "callback_query"]
SHARED = {}                 # token -> {"path","expires","size","label"}
SHARED_LOCK = threading.Lock()

MSG = {
    "start": ("ابعتلي لينك فيديو من يوتيوب، تيك توك، انستجرام أو فيسبوك، "
              "واختار الجودة قبل ما أنزّله.\n"
              "ولو عندك فيديو وعايز ترفع دقته: اضغط «علي جودة فيديو»."),
    "working": "بنزّل الفيديو بأعلى جودة... استنى شوية",
    "bad_link": "مفيش لينك في الرسالة. ابعت اللينك لوحده.",
    "denied": "البوت ده مش متاح لك.",
    "failed": "مقدرتش أنزّل الفيديو ده. جرب لينك تاني، أو تأكد إن الفيديو مش خاص.",
    "huge": "الفيديو أكبر من الحد اللى أقدر أنزّله (%d ميجا).",
    "no_link": "الحجم أكبر من سقف تليجرام (٥٠ ميجا) ومفيش رابط متاح على الاستضافة دي.",
    "busy": "فى فيديو تاني بيتحمّل، دورك جاي.",
    "up_ask": ("ابعت الفيديو نفسه (مش لينك) وأنا أرفع دقته لـ1080p أو 2K.\n"
               "الحد عندي: %d ميجا و%d ثانية — السيرفر المجانى بطيء."),
    "up_choice": "اختار الدقة اللي عايزها 👇",
    "up_working": "بشتغل على الفيديو… استنى شوية",
    "up_big": "الفيديو %s، وتليجرام مش بيسمحلي أنزّل أكتر من %d ميجا. ابعت نسخة أصغر أو قسّمه.",
    "up_long": "الفيديو %d ثانية وأنا أقدر أشتغل على %d ثانية بس. قصّره وابعته تاني.",
    "up_failed": "مقدرتش أحسّن الفيديو ده. جرّب ملف تاني أو أصغر.",
    "up_busy": "فيه فيديو بيتعمل دلوقتي. استنى يخلص وجرّب تاني.",
    "up_hint": "لو عايز أرفع جودة الفيديو ده: اضغط «علي جودة فيديو» الأول وبعدين ابعته.",
    "up_grew": "رفعت الدقة من %s لـ%s • الحجم: %s",
    "up_enh": "الفيديو كان %s بالفعل، فنقّيته وحسّنت الحدة واللون • الحجم: %s",
    "up_clean": "الفيديو ده نضيف أصلاً، مفيش حاجة أضيفها.",
    "up_file_btn": ("لو عايز الملف زي ما هو بالظبط: تليجرام بيعيد ضغط الفيديو اللي فوق، "
                    "والملف مش بيتضغط."),
    "up_file_sent": "اتبعت كملف ✅",
    "up_file_gone": "الملف ده انتهت صلاحيته. ابعت الفيديو تاني وأنا أعمله.",
    "up_honest": ("ده بيرفع الدقة والوضوح بس — مش بيرجع تفاصيل مش موجودة "
                  "في الفيديو الأصلي."),
}


HOME_KB = {"keyboard": [[{"text": "تحميل فيديو"}], [{"text": "علي جودة فيديو"}]],
           "resize_keyboard": True, "is_persistent": True}
HOME_WORDS = {"ابدأ", "start", "/start", "ابدأ من الأول", "تحميل فيديو"}
UP_WORDS = {"علي جودة فيديو", "على جودة فيديو", "جودة فيديو"}

SEEN = set()
SEEN_ORDER = []
SEEN_LOCK = threading.Lock()


def fresh_update(update):
    """Telegram re-delivers an update when a reply is slow; drop the repeats."""
    uid = update.get("update_id")
    if uid is None:
        return True
    with SEEN_LOCK:
        if uid in SEEN:
            log("duplicate update", uid)
            return False
        SEEN.add(uid)
        SEEN_ORDER.append(uid)
        if len(SEEN_ORDER) > 512:
            SEEN.discard(SEEN_ORDER.pop(0))
    return True


def log(*a):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), *a, flush=True)


def mb(size):
    return "%.1f ميجا" % (size / (1024.0 * 1024.0))


# ---------------------------------------------------------------- Bot API ----

def api(method, data=None, files=None, timeout=120):
    """Call a Bot API method. files = {field: (filename, bytes, content_type)}"""
    url = "https://api.telegram.org/bot%s/%s" % (TOKEN, method)
    if not files:
        body = urllib.parse.urlencode(data or {}).encode()
        req = urllib.request.Request(
            url, data=body,
            headers={"Content-Type": "application/x-www-form-urlencoded"})
    else:
        boundary = "----tg%o" % int(time.time() * 1000000)
        chunks = []
        for k, v in (data or {}).items():
            chunks.append(("--%s\r\nContent-Disposition: form-data; name=\"%s\"\r\n\r\n%s\r\n"
                           % (boundary, k, v)).encode())
        for k, (fn, blob, ctype) in files.items():
            chunks.append(("--%s\r\nContent-Disposition: form-data; name=\"%s\"; filename=\"%s\"\r\n"
                           "Content-Type: %s\r\n\r\n" % (boundary, k, fn, ctype)).encode())
            chunks.append(blob)
            chunks.append(b"\r\n")
        chunks.append(("--%s--\r\n" % boundary).encode())
        req = urllib.request.Request(
            url, data=b"".join(chunks),
            headers={"Content-Type": "multipart/form-data; boundary=%s" % boundary})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        try:
            return json.loads(raw)
        except Exception:
            return {"ok": False, "description": raw[:300]}
    except Exception as e:
        return {"ok": False, "description": str(e)}


def reply(chat_id, text, keyboard=None):
    data = {"chat_id": chat_id, "text": text, "disable_web_page_preview": "true"}
    if keyboard is not None:
        data["reply_markup"] = json.dumps(keyboard, ensure_ascii=False)
    return api("sendMessage", data)


def quality_prompt(key, choices):
    buttons = [{"text": f"{res}p", "callback_data": f"r:{res}:{key}"} for res in choices]
    return "دي الدقات المتاحة. اختار الدقة اللي عايزها 👇", {
        "inline_keyboard": [buttons[i:i + 3] for i in range(0, len(buttons), 3)]}


def format_plan(info):
    def valid(f):
        return (not f.get("has_drm") and
                re.fullmatch(r"[A-Za-z0-9_.-]+", f.get("format_id") or "") is not None)

    def track(f, name):
        return f.get(name) not in (None, "none")

    formats = [f for f in reversed(info.get("formats") or []) if valid(f)]
    audio = next((f for f in formats if track(f, "acodec") and not track(f, "vcodec")), None)
    choices = {}
    for f in formats:
        if not track(f, "vcodec"):
            continue
        w, h = f.get("width") or 0, f.get("height") or 0
        res = min(w, h) if w and h else h
        if not isinstance(res, int) or not 1 <= res <= 99999 or res in choices:
            continue
        if track(f, "acodec"):
            choices[res] = f["format_id"]
        elif audio:
            choices[res] = f["format_id"] + "+" + audio["format_id"]
        elif not any(track(x, "acodec") for x in formats):
            choices[res] = f["format_id"]
    return dict(sorted(choices.items(), reverse=True))


def inspect_formats(url):
    cmd = [YTDLP, "--ignore-config", "--no-playlist", "--socket-timeout", "10", "--retries", "0",
           "--skip-download", "--dump-single-json", "-f", "bv+ba/b/bv", "--", url]
    if COOKIES and os.path.exists(COOKIES):
        cmd[1:1] = ["--cookies", COOKIES]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=22, check=True)
        return format_plan(json.loads(p.stdout))
    except (ValueError, OSError, subprocess.SubprocessError):
        return {}


def show_quality(chat_id, user_id, url, choices):
    if len(choices) < 2:
        res, selector = next(iter(choices.items()), (None, None))
        try:
            JOBS.put_nowait((chat_id, url, None, selector))
        except queue.Full:
            reply(chat_id, MSG["busy"])
        else:
            reply(chat_id, f"المتاح للتنزيل: {res}p بس. بنزّله دلوقتي." if res else
                  "مقدرتش أعرف الدقات من الموقع. هجرّب أنزّل النسخة المتاحة.")
        return
    key = secrets.token_urlsafe(12)
    now = time.monotonic()
    with PENDING_LOCK:
        for k in list(PENDING):
            if PENDING[k][0] <= now:
                PENDING.pop(k, None)
        if len(PENDING) >= 256:
            PENDING.pop(next(iter(PENDING)))
        PENDING[key] = (now + CHOICE_TTL, chat_id, user_id, url, choices)
    text, keyboard = quality_prompt(key, choices)
    log("quality prompt", url[:80], sorted(choices, reverse=True))
    if not reply(chat_id, text, keyboard).get("ok"):
        with PENDING_LOCK:
            PENDING.pop(key, None)


def choose_quality(callback):
    msg = callback.get("message") or {}
    chat_id = (msg.get("chat") or {}).get("id")
    user_id = (callback.get("from") or {}).get("id")
    cb_id = callback.get("id")
    m = re.fullmatch(r"r:([1-9][0-9]{0,4}):([A-Za-z0-9_-]{16})", callback.get("data") or "")
    if not (m and cb_id and chat_id is not None and user_id is not None):
        return
    if ALLOWED and str(chat_id) not in ALLOWED:
        return
    resolution, key = int(m[1]), m[2]
    answer = {"callback_query_id": cb_id}
    with PENDING_LOCK:
        item = PENDING.get(key)
        valid = item and item[0] > time.monotonic() and item[1:3] == (chat_id, user_id) and resolution in item[4]
        if valid:
            try:
                JOBS.put_nowait((chat_id, item[3], None, item[4][resolution]))
            except queue.Full:
                answer["text"] = "فيه تنزيلات كتير دلوقتي. جرّب الزر تاني بعد شوية."
                valid = False
            else:
                PENDING.pop(key, None)
        elif not answer.get("text"):
            answer["text"] = "الاختيار مش متاح. ابعت اللينك تاني عشان تختار."
    if valid:
        answer["text"] = f"بنزّل الفيديو بدقة {resolution}p."
    api("answerCallbackQuery", answer)
    if valid and msg.get("message_id") is not None:
        api("editMessageText", {"chat_id": chat_id, "message_id": msg["message_id"],
                                "text": answer["text"], "reply_markup": '{"inline_keyboard":[]}'})



# --------------------------------------------------------------- download ----

def download_best(url, workdir, selector=None):
    """Best video + best audio, merged without re-encoding. Returns path or None."""
    out = os.path.join(workdir, "%(extractor)s-%(id)s.%(ext)s")
    cmd = [YTDLP, "--ignore-config", "--fixup", "never",
           "-f", selector or "bv*+ba/b",
           "--merge-output-format", "mp4/mkv",
           "--no-playlist", "--no-warnings", "--quiet",
           "--socket-timeout", "25", "--retries", "3",
           "--max-filesize", str(MAX_SOURCE),
           "--restrict-filenames", "-o", out,
           "--print", "after_move:filepath", "--", url]
    if COOKIES and os.path.exists(COOKIES):
        cmd[1:1] = ["--cookies", COOKIES]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
    except subprocess.TimeoutExpired:
        log("download timeout", url)
        return None, "failed"
    for line in (p.stdout or "").splitlines()[::-1]:
        line = line.strip()
        if line and os.path.exists(line):
            return line, None
    err = " ".join((p.stderr or "").strip().splitlines()[-2:])
    log("yt-dlp failed", url, err[:300])
    if "max-filesize" in err.lower() or "larger than max" in err.lower():
        return None, "huge"
    return None, "failed"


def download_direct(src, out, referer="https://www.tiktok.com/"):
    """Plain HTTP download with browser-ish headers (TikTok's CDN 403s bare requests)."""
    req = urllib.request.Request(src, headers={"User-Agent": UA, "Referer": referer,
                                              "Accept": "*/*"})
    with urllib.request.urlopen(req, timeout=180) as r, open(out, "wb") as f:
        shutil.copyfileobj(r, f)


BROWSER_HEADERS = {
    "User-Agent": UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}


def resolve_url(url):
    """Follow vt./vm. short links to the canonical video URL."""
    try:
        req = urllib.request.Request(url, headers=BROWSER_HEADERS)
        with urllib.request.urlopen(req, timeout=25) as r:
            return r.geturl() or url
    except Exception as e:
        log("resolve failed", e)
        return url


def _get_bytes(url, headers=None, timeout=45):
    req = urllib.request.Request(url, headers=headers or BROWSER_HEADERS)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def tiktok_page(url, workdir):
    """Read the public TikTok page and pull the direct play address out of it."""
    try:
        html = _get_bytes(url).decode("utf-8", "replace")
        m = re.search(r'playAddr":"([^"]+)"', html)
        if not m:
            log("page scrape: no playAddr")
            return None
        src = m.group(1).replace("\\u002F", "/").replace("\\/", "/")
        out = os.path.join(workdir, "tt_page.mp4")
        download_direct(src, out)
        if os.path.getsize(out) > 1024:
            log("page scrape ok", os.path.getsize(out))
            return out
    except Exception as e:
        log("page scrape failed", e)
    return None


def tiktok_tikwm(url, workdir, host="https://www.tikwm.com"):
    try:
        api = host + "/api/?url=" + urllib.parse.quote(url, safe="")
        headers = dict(BROWSER_HEADERS)
        headers["Accept"] = "application/json, text/plain, */*"
        headers["Referer"] = host + "/"
        d = json.loads(_get_bytes(api, headers).decode("utf-8", "replace"))
        if d.get("code") != 0:
            log("tikwm", host, "code", d.get("code"), d.get("msg"))
            return None
        data = d.get("data") or {}
        src = data.get("hdplay") or data.get("play")
        if not src:
            return None
        out = os.path.join(workdir, "tiktok.mp4")
        download_direct(src, out)
        if os.path.getsize(out) > 1024:
            log("tikwm ok", host, os.path.getsize(out))
            return out
    except Exception as e:
        log("tikwm failed", host, e)
    return None


def tiktok_cobalt(url, workdir):
    for api in ("https://cobalt-api.kwiatekmiki.com", "https://cobalt-backend.canine.tools"):
        try:
            body = json.dumps({"url": url}).encode()
            headers = {"Accept": "application/json", "Content-Type": "application/json",
                       "User-Agent": UA}
            d = json.loads(_get_bytes(api + "/", headers).decode("utf-8", "replace"))
            src = d.get("url") or (d.get("data") or {}).get("url")
            if not src:
                log("cobalt no url", api, str(d)[:120])
                continue
            out = os.path.join(workdir, "tt_cobalt.mp4")
            download_direct(src, out)
            if os.path.getsize(out) > 1024:
                log("cobalt ok", api, os.path.getsize(out))
                return out
        except Exception as e:
            log("cobalt failed", api, e)
    return None


def tiktok_fallback(url, workdir):
    """TikTok blocks datacenter IPs on its own API, so try several public routes."""
    if "tiktok" not in url:
        return None
    target = resolve_url(url)
    log("tiktok target", target[:90])
    for fn in (tiktok_page, tiktok_tikwm, tiktok_cobalt):
        path = fn(target, workdir)
        if path:
            return path
    return tiktok_tikwm(target, workdir, "https://tikwm.com")


def probe(path):
    """(width, height, duration_seconds) via ffprobe; zeros when unknown."""
    try:
        p = subprocess.run([FFPROBE, "-v", "error", "-select_streams", "v:0",
                            "-show_entries", "stream=width,height:format=duration",
                            "-of", "json", path],
                           capture_output=True, text=True, timeout=60)
        d = json.loads(p.stdout or "{}")
        st = (d.get("streams") or [{}])[0]
        dur = float((d.get("format") or {}).get("duration") or 0)
        return int(st.get("width") or 0), int(st.get("height") or 0), int(dur)
    except Exception:
        return 0, 0, 0


def quality_label(width, height):
    if not height:
        return ""
    if width and height:
        short = min(width, height)
        return "%dp" % short
    return "%dp" % height


# -------------------------------------------------------------- upscaling ----
# He sends a video, the bot raises its resolution (1080p or 2K) with lanczos +
# a light unsharp pass and sends the file back as a document so Telegram does
# not recompress it. It improves clarity, it cannot invent missing detail.

def probe_info(path):
    """Width, height, duration, fps, bitrate and audio facts via ffprobe."""
    out = {"width": 0, "height": 0, "duration": 0.0, "has_audio": False,
           "acodec": "", "fps": 0.0, "bitrate": 0, "bpp": 0.0}
    try:
        p = subprocess.run([FFPROBE, "-v", "error", "-show_entries",
                            "stream=codec_type,codec_name,width,height,avg_frame_rate"
                            ":format=duration,bit_rate",
                            "-of", "json", path],
                           capture_output=True, text=True, timeout=60)
        d = json.loads(p.stdout or "{}")
    except Exception:
        return out
    for st in d.get("streams") or []:
        kind = st.get("codec_type")
        if kind == "video" and not out["width"]:
            out["width"] = int(st.get("width") or 0)
            out["height"] = int(st.get("height") or 0)
            rate = st.get("avg_frame_rate") or ""
            try:
                num, _, den = rate.partition("/")
                out["fps"] = float(num) / float(den or 1) if float(den or 1) else 0.0
            except (TypeError, ValueError):
                out["fps"] = 0.0
        elif kind == "audio":
            out["has_audio"] = True
            out["acodec"] = (st.get("codec_name") or "").lower()
    fmt = d.get("format") or {}
    try:
        out["duration"] = float(fmt.get("duration") or 0)
    except (TypeError, ValueError):
        pass
    try:
        out["bitrate"] = int(fmt.get("bit_rate") or 0)
    except (TypeError, ValueError):
        out["bitrate"] = 0
    if not out["bitrate"]:
        try:
            size = os.path.getsize(path)
            if out["duration"]:
                out["bitrate"] = int(size * 8 / out["duration"])
        except OSError:
            pass
    if out["width"] and out["height"] and out["bitrate"]:
        out["bpp"] = out["bitrate"] / (out["width"] * out["height"] * (out["fps"] or 30.0))
    return out


def upscale_plan(info, target):
    """Filter chain for a target short side, and whether it really upscales."""
    w, h = info["width"], info["height"]
    short = min(w, h) if w and h else 0
    filters = []
    grew = False
    if short and target and short < target:
        factor = target / float(short)
        nw = max(2, int(round(w * factor / 2.0)) * 2)
        nh = max(2, int(round(h * factor / 2.0)) * 2)
        filters.append("scale=%d:%d:flags=lanczos" % (nw, nh))
        grew = True
    filters.append("unsharp=5:5:0.7:5:5:0.0")
    filters.append("format=yuv420p")
    return ",".join(filters), grew


def enhance_chain(info):
    """Clean-up chain for a source that is already at or above the target."""
    parts = ["hqdn3d=1.5:1.5:6:6"]
    if info.get("bpp") and info["bpp"] < 0.06:
        parts.append("deblock=filter=weak:block=8")
    parts.append("unsharp=5:5:0.8:5:5:0.0")
    parts.append("eq=contrast=1.04:saturation=1.06:brightness=0.01")
    parts.append("format=yuv420p")
    return ",".join(parts)


def upscale_file(src, dst, target, duration, progress=None):
    """Re-encode src at the target short side. Returns (ok, reason)."""
    info = probe_info(src)
    if not info["width"] or not info["height"]:
        return False, "no video stream"
    chain, _grew = upscale_plan(info, target)
    return encode_with_chain(src, dst, chain, info, duration, progress)


def enhance_file(src, dst, duration, progress=None):
    """Re-encode src with the clean-up chain, same size. Returns (ok, reason)."""
    info = probe_info(src)
    if not info["width"] or not info["height"]:
        return False, "no video stream"
    return encode_with_chain(src, dst, enhance_chain(info), info, duration, progress)


def encode_with_chain(src, dst, chain, info, duration, progress=None):
    """Run ffmpeg with a given filter chain. Returns (ok, reason)."""
    if info["has_audio"]:
        audio = (["-c:a", "copy"] if info["acodec"] in ("aac", "mp3")
                 else ["-c:a", "aac", "-b:a", "192k"])
    else:
        audio = ["-an"]
    cmd = [FFMPEG, "-hide_banner", "-nostdin", "-y", "-i", src,
           "-vf", chain,
           "-c:v", "libx264", "-preset", UP_PRESET, "-crf", str(UP_CRF),
           "-profile:v", "high", "-pix_fmt", "yuv420p", "-threads", "2",
           ] + audio + ["-movflags", "+faststart", "-max_muxing_queue_size", "1024",
                        "-progress", "pipe:1", "-nostats", dst]
    errlog = dst + ".log"
    started = time.time()
    with open(errlog, "w") as errf:
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=errf, text=True)
        try:
            for line in p.stdout:
                line = line.strip()
                if line.startswith("out_time_us=") or line.startswith("out_time_ms="):
                    try:
                        us = int(line.split("=", 1)[1])
                    except ValueError:
                        continue
                    if duration and progress:
                        progress(max(0, min(99, int(us / (duration * 1000000.0) * 100))))
                elif line == "progress=end" and progress:
                    progress(100)
                if time.time() - started > UP_DEADLINE:
                    p.kill()
                    return False, "timeout"
            rc = p.wait(timeout=60)
        except Exception as e:
            try:
                p.kill()
            except Exception:
                pass
            log("ffmpeg error", e)
            return False, str(e)
    if rc != 0:
        try:
            with open(errlog) as f:
                tail = f.read()[-400:]
        except OSError:
            tail = ""
        log("upscale failed rc=%s" % rc, " ".join(tail.split())[:400])
        return False, "ffmpeg rc %s" % rc
    if not os.path.exists(dst) or os.path.getsize(dst) < 1024:
        return False, "empty output"
    return True, None


def tg_download(file_id, dest, max_bytes=None):
    """Pull a Telegram file down (bots may download up to 20 MB). (ok, reason)."""
    cap = max_bytes or MAX_UP_INPUT
    res = api("getFile", {"file_id": file_id})
    path = (res.get("result") or {}).get("file_path") if res.get("ok") else None
    if not path:
        log("getFile failed", res.get("description"))
        return False, "getFile"
    url = "https://api.telegram.org/file/bot%s/%s" % (TOKEN, path)
    total = 0
    try:
        with urllib.request.urlopen(url, timeout=180) as r, open(dest, "wb") as f:
            while True:
                chunk = r.read(262144)
                if not chunk:
                    break
                total += len(chunk)
                if total > cap:
                    return False, "big"
                f.write(chunk)
    except Exception as e:
        log("file download failed", e)
        return False, "network"
    return (True, None) if total > 1024 else (False, "empty")


def ask_upscale(chat_id, user_id, media):
    key = secrets.token_urlsafe(12)
    now = time.monotonic()
    with UPMODE_LOCK:
        for k in list(UPPICK):
            if UPPICK[k][0] <= now:
                UPPICK.pop(k, None)
        if len(UPPICK) >= 128:
            UPPICK.pop(next(iter(UPPICK)))
        UPPICK[key] = (now + CHOICE_TTL, chat_id, user_id, media)
    text = MSG["up_choice"]
    dur = int(media.get("duration") or 0)
    if dur:
        text += "\nالفيديو %d ثانية." % dur
    keyboard = {"inline_keyboard": [[
        {"text": "1080p", "callback_data": "u:1080:" + key},
        {"text": "2K", "callback_data": "u:1440:" + key}]]}
    if not reply(chat_id, text, keyboard).get("ok"):
        with UPMODE_LOCK:
            UPPICK.pop(key, None)


def handle_video(chat_id, user_id, media):
    """A video arrived: offer the upscale when he asked for it."""
    with UPMODE_LOCK:
        expiry = UPMODE.pop(chat_id, 0)
    if not (expiry and expiry > time.monotonic() and user_id is not None):
        reply(chat_id, MSG["up_hint"], HOME_KB)
        return
    size = int(media.get("file_size") or 0)
    if size > MAX_UP_INPUT:
        with UPMODE_LOCK:
            UPMODE[chat_id] = time.monotonic() + CHOICE_TTL
        reply(chat_id, MSG["up_big"] % (mb(size), MAX_UP_INPUT // (1024 * 1024)))
        return
    if UPJOBS.full():
        reply(chat_id, MSG["up_busy"])
        return
    dur = int(media.get("duration") or 0)
    if dur > MAX_UP_SECONDS:
        with UPMODE_LOCK:
            UPMODE[chat_id] = time.monotonic() + CHOICE_TTL
        reply(chat_id, MSG["up_long"] % (dur, MAX_UP_SECONDS))
        return
    ask_upscale(chat_id, user_id, media)


def choose_upscale(callback):
    msg = callback.get("message") or {}
    chat_id = (msg.get("chat") or {}).get("id")
    user_id = (callback.get("from") or {}).get("id")
    cb_id = callback.get("id")
    m = re.fullmatch(r"u:([0-9]{3,4}):([A-Za-z0-9_-]{16})", callback.get("data") or "")
    if not (m and cb_id and chat_id is not None and user_id is not None):
        return
    if ALLOWED and str(chat_id) not in ALLOWED:
        return
    target, key = int(m[1]), m[2]
    answer = {"callback_query_id": cb_id}
    media = None
    with UPMODE_LOCK:
        item = UPPICK.get(key)
        if item and item[0] > time.monotonic() and item[1:3] == (chat_id, user_id):
            UPPICK.pop(key, None)
            media = item[3]
    if media is None:
        answer["text"] = "الاختيار مش متاح. ابعت الفيديو تاني."
        api("answerCallbackQuery", answer)
        return
    try:
        UPJOBS.put_nowait((chat_id, media, target, msg.get("message_id")))
    except queue.Full:
        answer["text"] = MSG["up_busy"]
        api("answerCallbackQuery", answer)
        return
    answer["text"] = "ماشي، %dp." % target
    api("answerCallbackQuery", answer)
    if msg.get("message_id") is not None:
        api("editMessageText", {"chat_id": chat_id, "message_id": msg["message_id"],
                                "text": MSG["up_working"],
                                "reply_markup": '{"inline_keyboard":[]}'})


def _drop_upfile(key):
    info = UPFILES.pop(key, None)
    if info:
        try:
            os.remove(info["path"])
        except OSError:
            pass


def keep_for_file(chat_id, path, name, caption):
    """Park the finished file and offer it as a document with one button."""
    key = secrets.token_urlsafe(12)
    store = os.path.join(tempfile.gettempdir(), "tgupstore")
    os.makedirs(store, exist_ok=True)
    ext = os.path.splitext(name)[1] or ".mp4"
    dest = os.path.join(store, key + ext)
    try:
        shutil.move(path, dest)
    except OSError:
        shutil.copy(path, dest)
    now = time.time()
    with UPMODE_LOCK:
        for k in [k for k, v in UPFILES.items() if v["expires"] <= now]:
            _drop_upfile(k)
        if len(UPFILES) >= 64:
            _drop_upfile(next(iter(UPFILES)))
        UPFILES[key] = {"path": dest, "expires": now + UPFILE_TTL,
                        "name": name, "caption": caption}
    keyboard = {"inline_keyboard": [[{"text": "ابعته كملف", "callback_data": "f:" + key}]]}
    reply(chat_id, MSG["up_file_btn"], keyboard)


def send_as_file(callback):
    msg = callback.get("message") or {}
    chat_id = (msg.get("chat") or {}).get("id")
    cb_id = callback.get("id")
    m = re.fullmatch(r"f:([A-Za-z0-9_-]{16})", callback.get("data") or "")
    if not (m and cb_id and chat_id is not None):
        return
    if ALLOWED and str(chat_id) not in ALLOWED:
        return
    key = m[1]
    answer = {"callback_query_id": cb_id}
    with UPMODE_LOCK:
        item = UPFILES.get(key)
        if item and item["expires"] <= time.time():
            _drop_upfile(key)
            item = None
        item = dict(item) if item else None
    if not item or not os.path.exists(item["path"]):
        answer["text"] = MSG["up_file_gone"]
        api("answerCallbackQuery", answer)
        return
    answer["text"] = "ببعته كملف…"
    api("answerCallbackQuery", answer)
    try:
        with open(item["path"], "rb") as f:
            blob = f.read()
        res = api("sendDocument", {"chat_id": chat_id, "caption": item["caption"]},
                  files={"document": (item["name"], blob, "video/mp4")}, timeout=900)
        if not res.get("ok"):
            log("sendDocument failed", res.get("description"))
            reply(chat_id, MSG["up_failed"])
            return
        log("sent as file", chat_id, item["name"], mb(len(blob)))
    except Exception as e:
        log("send_as_file error", e)
        reply(chat_id, MSG["up_failed"])
        return
    if msg.get("message_id") is not None:
        api("editMessageText", {"chat_id": chat_id, "message_id": msg["message_id"],
                                "text": MSG["up_file_sent"],
                                "reply_markup": '{"inline_keyboard":[]}'})


def handle_upscale(chat_id, media, target, status_id=None):
    workdir = tempfile.mkdtemp(prefix="tgup-")
    status = status_id

    def set_status(text):
        nonlocal status
        if status:
            if api("editMessageText", {"chat_id": chat_id, "message_id": status,
                                       "text": text}).get("ok"):
                return
        status = (reply(chat_id, text).get("result") or {}).get("message_id")

    try:
        set_status(MSG["up_working"])
        src = os.path.join(workdir, "in.mp4")
        ok, why = tg_download(media["file_id"], src)
        if not ok:
            if why == "big":
                reply(chat_id, MSG["up_big"] % (mb(int(media.get("file_size") or MAX_UP_INPUT)),
                                                 MAX_UP_INPUT // (1024 * 1024)))
            else:
                reply(chat_id, MSG["up_failed"])
            return
        info = probe_info(src)
        dur = int(info["duration"] or media.get("duration") or 0)
        cap = MAX_UP_SECONDS if target <= 1080 else max(10, MAX_UP_SECONDS // 2)
        if dur > cap:
            reply(chat_id, MSG["up_long"] % (dur, cap))
            return
        short = min(info["width"], info["height"]) if info["width"] and info["height"] else 0
        before = quality_label(info["width"], info["height"]) or "؟"
        if target > short:
            mode = "upscale"
        elif info["bpp"] and info["bpp"] >= CLEAN_BPP:
            log("already clean", chat_id, before, "bpp=%.3f" % info["bpp"])
            reply(chat_id, MSG["up_clean"])
            return
        else:
            mode = "enhance"
        dst = os.path.join(workdir, "out.mp4")
        last = [0.0]

        def on_progress(pct):
            now = time.time()
            if pct >= 100 or now - last[0] >= 12:
                last[0] = now
                set_status("بشتغل على الفيديو… %d%%" % pct)

        if mode == "upscale":
            ok, why = upscale_file(src, dst, target, dur, on_progress)
        else:
            ok, why = enhance_file(src, dst, dur, on_progress)
        if not ok:
            log("upscale gave up", chat_id, mode, why)
            reply(chat_id, MSG["up_failed"])
            return
        out_size = os.path.getsize(dst)
        w2, h2, _d = probe(dst)
        after = quality_label(w2, h2) or "%dp" % target
        if mode == "upscale":
            lines = [MSG["up_grew"] % (before, after, mb(out_size)), MSG["up_honest"]]
        else:
            lines = [MSG["up_enh"] % (before, mb(out_size))]
        caption = "\n".join(lines)
        if out_size <= MAX_UPLOAD:
            with open(dst, "rb") as f:
                blob = f.read()
            name = "video-%s.mp4" % after
            res = api("sendVideo", {"chat_id": chat_id, "caption": caption,
                                    "width": str(w2 or 0), "height": str(h2 or 0),
                                    "duration": str(int(_d or dur or 0)),
                                    "supports_streaming": "true"},
                      files={"video": (name, blob, "video/mp4")},
                      timeout=900)
            if res.get("ok"):
                log("upscaled", chat_id, before, "->", after, mb(out_size))
                keep_for_file(chat_id, dst, name, caption)
            else:
                log("sendVideo failed", res.get("description"))
                res = api("sendDocument", {"chat_id": chat_id, "caption": caption},
                          files={"document": (name, blob, "video/mp4")},
                          timeout=900)
                if res.get("ok"):
                    log("upscaled as document", chat_id, before, "->", after, mb(out_size))
                else:
                    log("sendDocument failed", res.get("description"))
                    reply(chat_id, MSG["up_failed"])
        else:
            link = serve_link(dst, "%s %s" % (after, mb(out_size)))
            if link:
                reply(chat_id, "%s\n\nلينك تحميل مباشر:\n%s\n\nاللينك شغال %d دقيقة."
                      % (caption, link, LINK_TTL // 60))
            else:
                reply(chat_id, "%s\n%s" % (caption, MSG["no_link"]))
    except Exception as e:
        log("handle_upscale error", e)
        reply(chat_id, MSG["up_failed"])
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
        if status:
            api("deleteMessage", {"chat_id": chat_id, "message_id": status})


# ------------------------------------------------------------ link serving ---

def serve_link(path, label):
    """Publish a file at /f/<token> on this host and return the URL (or None)."""
    if not BASE_URL:
        return None
    token = secrets.token_urlsafe(12)
    share_dir = os.path.join(tempfile.gettempdir(), "tgshare")
    os.makedirs(share_dir, exist_ok=True)
    dest = os.path.join(share_dir, token + os.path.splitext(path)[1])
    shutil.move(path, dest)
    with SHARED_LOCK:
        SHARED[token] = {"path": dest, "expires": time.time() + LINK_TTL,
                         "size": os.path.getsize(dest), "label": label}
    return "%s/f/%s" % (BASE_URL, token)


def sweep_shared():
    while True:
        time.sleep(120)
        now = time.time()
        with SHARED_LOCK:
            for tok in [t for t, v in SHARED.items() if v["expires"] < now]:
                info = SHARED.pop(tok, None)
                if info:
                    try:
                        os.remove(info["path"])
                    except OSError:
                        pass
                    log("link expired", tok)
        with UPMODE_LOCK:
            for k in [k for k, v in UPFILES.items() if v["expires"] < now]:
                _drop_upfile(k)
                log("stored file expired", k)


# ----------------------------------------------------------------- handler ---

def handle_url(chat_id, url, status_id=None, selector=None):
    workdir = tempfile.mkdtemp(prefix="tgdl-")
    try:
        path, err = download_best(url, workdir, selector)
        if not path and not selector:
            path = tiktok_fallback(url, workdir)
        if not path:
            reply(chat_id, MSG["huge"] % (MAX_SOURCE // (1024 * 1024))
                  if err == "huge" else MSG["failed"])
            return None

        size = os.path.getsize(path)
        width, height, dur = probe(path)
        q = quality_label(width, height)
        facts = "الجودة: %s • الحجم: %s" % (q or "؟", mb(size))

        if size <= MAX_UPLOAD:
            with open(path, "rb") as f:
                blob = f.read()
            ext = os.path.splitext(path)[1].lower()
            if ext == ".mp4":
                res = api("sendVideo", {"chat_id": chat_id, "caption": facts},
                          files={"video": ("video.mp4", blob, "video/mp4")}, timeout=900)
            else:
                res = api("sendDocument", {"chat_id": chat_id, "caption": facts},
                          files={"document": ("video" + ext, blob, "application/octet-stream")}, timeout=900)
            if res.get("ok"):
                log("sent", url[:80], q, mb(size))
                return (res.get("result") or {}).get("message_id")
            log("sendVideo failed", res.get("description"))
            reply(chat_id, MSG["failed"])
            return None

        # Too big for the Bot API: keep it here and hand over a direct link.
        link = serve_link(path, "%s %s" % (q, mb(size)))
        if not link:
            reply(chat_id, "%s\n%s" % (facts, MSG["no_link"]))
            return None
        minutes = LINK_TTL // 60
        reply(chat_id, "%s (أكبر من سقف تليجرام ٥٠ ميجا)\n\n"
                       "لينك تحميل مباشر:\n%s\n\n"
                       "اللينك شغال %d دقيقة." % (facts, link, minutes))
        return None
    except Exception as e:
        log("handle_url error", e)
        reply(chat_id, MSG["failed"])
        return None
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
        if status_id:
            api("deleteMessage", {"chat_id": chat_id, "message_id": status_id})


def extract_url(text):
    for tok in (text or "").split():
        if tok.startswith(("http://", "https://", "www.")):
            return tok if tok.startswith("http") else "https://" + tok
    return None


def worker():
    while True:
        chat_id, url, status_id, selector = JOBS.get()
        try:
            handle_url(chat_id, url, status_id, selector)
        except Exception as e:
            log("worker error", e)
        finally:
            JOBS.task_done()


def up_worker():
    while True:
        chat_id, media, target, status_id = UPJOBS.get()
        try:
            handle_upscale(chat_id, media, target, status_id)
        except Exception as e:
            log("up_worker error", e)
        finally:
            UPJOBS.task_done()


def on_update(update):
    if not fresh_update(update):
        return
    if "callback_query" in update:
        cb = update["callback_query"]
        if (cb.get("data") or "").startswith("u:"):
            choose_upscale(cb)
        elif (cb.get("data") or "").startswith("f:"):
            send_as_file(cb)
        else:
            choose_quality(cb)
        return
    msg = update.get("message") or update.get("edited_message") or {}
    if not msg:
        return
    chat_id = (msg.get("chat") or {}).get("id")
    text = msg.get("text") or msg.get("caption") or ""
    if chat_id is None:
        return
    if ALLOWED and str(chat_id) not in ALLOWED:
        reply(chat_id, MSG["denied"])
        return
    if text.strip().lower() in UP_WORDS:
        with UPMODE_LOCK:
            UPMODE[chat_id] = time.monotonic() + CHOICE_TTL
        reply(chat_id, MSG["up_ask"] % (MAX_UP_INPUT // (1024 * 1024), MAX_UP_SECONDS), HOME_KB)
        return
    if (text.startswith("/start") or text.startswith("/help")
            or text.strip().lower() in HOME_WORDS):
        reply(chat_id, MSG["start"], HOME_KB)
        return
    media = msg.get("video") or None
    if media is None:
        doc = msg.get("document") or {}
        if (doc.get("mime_type") or "").startswith("video/"):
            media = doc
    if media:
        handle_video(chat_id, (msg.get("from") or {}).get("id"), media)
        return
    url = extract_url(text)
    if not url:
        reply(chat_id, MSG["bad_link"])
        return
    if (msg.get("from") or {}).get("id") is not None:
        if not INSPECTIONS.acquire(blocking=False):
            reply(chat_id, MSG["busy"])
            return
        try:
            show_quality(chat_id, msg["from"]["id"], url, inspect_formats(url))
        finally:
            INSPECTIONS.release()


# ------------------------------------------------------------- transports ----

def run_polling():
    log("long polling started")
    offset = None
    while True:
        data = {"timeout": 50, "allowed_updates": json.dumps(UPDATES)}
        if offset:
            data["offset"] = offset
        res = api("getUpdates", data, timeout=70)
        if not res.get("ok"):
            log("getUpdates error", res.get("description"))
            time.sleep(5)
            continue
        for upd in res.get("result", []):
            offset = upd["update_id"] + 1
            threading.Thread(target=on_update, args=(upd,), daemon=True).start()


def run_webhook():
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    webhook_auth = hmac.new(TOKEN.encode(), b"telegram-webhook-auth-v1", hashlib.sha256).hexdigest()

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _plain(self, code, body=b"ok"):
            self.send_response(code)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            supplied = self.headers.get("X-Telegram-Bot-Api-Secret-Token", "").encode()
            if self.path != "/" + WEBHOOK_SECRET or not hmac.compare_digest(supplied, webhook_auth.encode()):
                self.close_connection = True
                return self._plain(404, b"no")
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                n = 0
            if not 0 < n <= 131072:
                self.close_connection = True
                return self._plain(400, b"bad request")
            raw = self.rfile.read(n)
            self._plain(200)
            try:
                on_update(json.loads(raw.decode()))
            except Exception as e:
                log("webhook parse error", e)

        def do_GET(self):
            if self.path.startswith("/f/"):
                return self._send_file(self.path[3:].split("?")[0])
            return self._plain(200, b"bot is alive")

        def _send_file(self, token):
            with SHARED_LOCK:
                info = SHARED.get(token)
            if not info or info["expires"] < time.time() or not os.path.exists(info["path"]):
                return self._plain(404, b"expired")
            size = info["size"]
            start, end = 0, size - 1
            rng = self.headers.get("Range")
            partial = False
            if rng:
                m = re.match(r"bytes=(\d*)-(\d*)", rng)
                if m:
                    if m.group(1):
                        start = int(m.group(1))
                    if m.group(2):
                        end = int(m.group(2))
                    partial = True
            end = min(end, size - 1)
            length = max(0, end - start + 1)
            self.send_response(206 if partial else 200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(length))
            self.send_header("Accept-Ranges", "bytes")
            if partial:
                self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
            self.send_header("Content-Disposition",
                             f'attachment; filename="video{os.path.splitext(info["path"])[1]}"' )
            self.end_headers()
            try:
                with open(info["path"], "rb") as f:
                    f.seek(start)
                    left = length
                    while left > 0:
                        chunk = f.read(min(262144, left))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        left -= len(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass
            log("served link", token, "%d bytes" % length)

        def log_message(self, *a):
            pass

    if BASE_URL:
        hook = "%s/%s" % (BASE_URL, WEBHOOK_SECRET)
        res = api("setWebhook", {"url": hook, "allowed_updates": json.dumps(UPDATES),
                                 "secret_token": webhook_auth})
        log("setWebhook", hook, res.get("ok"), res.get("description", ""))
    log("webhook server on port", PORT)
    ThreadingHTTPServer(("0.0.0.0", PORT), H).serve_forever()


def main():
    global PORT, BASE_URL
    if len(sys.argv) > 3 and sys.argv[1] == "--upscale-test":
        src, dst = sys.argv[2], sys.argv[3]
        target = int(sys.argv[4]) if len(sys.argv) > 4 else 1080
        info = probe_info(src)
        started = time.time()
        ok, why = upscale_file(src, dst, target, info["duration"],
                              lambda p: print("progress", p, flush=True))
        took = time.time() - started
        if ok:
            w, h, d = probe(dst)
            print("OK", dst, os.path.getsize(dst), "bytes", quality_label(w, h),
                  "%ds" % d, "in %.1fs" % took)
        else:
            print("FAILED", why)
        return
    if len(sys.argv) > 2 and sys.argv[1] == "--selftest":
        workdir = tempfile.mkdtemp(prefix="tgdl-")
        path, _err = download_best(sys.argv[2], workdir)
        path = path or tiktok_fallback(sys.argv[2], workdir)
        if path:
            w, h, d = probe(path)
            print("OK", path, os.path.getsize(path), "bytes", quality_label(w, h), "%ds" % d)
        else:
            print("FAILED to download", sys.argv[2])
        shutil.rmtree(workdir, ignore_errors=True)
        return
    if not TOKEN:
        sys.exit("BOT_TOKEN is not set")
    BASE_URL = (os.environ.get("PUBLIC_URL") or os.environ.get("RENDER_EXTERNAL_URL") or "").rstrip("/")
    threading.Thread(target=worker, daemon=True).start()
    threading.Thread(target=up_worker, daemon=True).start()
    threading.Thread(target=sweep_shared, daemon=True).start()
    if PORT:
        run_webhook()
    else:
        run_polling()


if __name__ == "__main__":
    main()
