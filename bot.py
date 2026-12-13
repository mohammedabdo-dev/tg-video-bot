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

JOBS = queue.Queue(maxsize=20)
PENDING = {}
PENDING_LOCK = threading.Lock()
INSPECTIONS = threading.BoundedSemaphore(3)
CHOICE_TTL = 15 * 60
UPDATES = ["message", "callback_query"]
SHARED = {}                 # token -> {"path","expires","size","label"}
SHARED_LOCK = threading.Lock()

MSG = {
    "start": ("ابعتلي اسم فيلم أو مسلسل وأنا أقولك بيتفرج عليه فين في مصر، "
              "ولو فيه نسخة مفتوحة (مالك عام) أبعتهالك.\n\n"
              "أو ابعتلي لينك فيديو (تيك توك / يوتيوب / انستجرام / تويتر) "
              "واختار الجودة قبل ما أنزّله."),
    "working": "بنزّل الفيديو بأعلى جودة... استنى شوية",
    "bad_link": "ابعتلي اسم فيلم/مسلسل أو لينك فيديو.",
    "searching": "🔎 بدور على «%s»…",
    "search_offline": "مش قادر أوصل لبيانات المنصات دلوقتي. جرب تاني بعد شوية.",
    "search_none": "مفيش حاجة اسمها «%s» في المنصات الرسمية في مصر. اتأكد من الاسم أو جرب الاسم بالإنجليزي.",
    "denied": "البوت ده مش متاح لك.",
    "failed": "مقدرتش أنزّل الفيديو ده. جرب لينك تاني، أو تأكد إن الفيديو مش خاص.",
    "huge": "الفيديو أكبر من الحد اللى أقدر أنزّله (%d ميجا).",
    "no_link": "الحجم أكبر من سقف تليجرام (٥٠ ميجا) ومفيش رابط متاح على الاستضافة دي.",
    "busy": "فى فيديو تاني بيتحمّل، دورك جاي.",
}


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



# ------------------------------------------- where to watch / open copies ----

JW_URL = "https://apis.justwatch.com/graphql"
JW_QUERY = (
    "query S($f: TitleFilter!, $c: Country!, $l: Language!) {\n"
    "  popularTitles(country: $c, first: 5, filter: $f) {\n"
    "    edges { node {\n"
    "      __typename\n"
    "      content(country: $c, language: $l) { title originalReleaseYear fullPath }\n"
    "      en: content(country: $c, language: en) { title }\n"
    "      offers(country: $c, platform: WEB) {\n"
    "        monetizationType\n"
    "        package { clearName }\n"
    "        retailPrice(language: en)\n"
    "      }\n"
    "    } }\n"
    "  }\n"
    "}"
)
JW_TTL = 600
JW_CACHE = {}
JW_CACHE_LOCK = threading.Lock()
KIND_AR = {"FLATRATE": "اشتراك", "FREE": "مجاني", "ADS": "مجاني بإعلانات",
           "RENT": "إيجار", "BUY": "شراء"}
KIND_ORDER = {"FREE": 0, "ADS": 1, "FLATRATE": 2, "RENT": 3, "BUY": 4}
STOPWORDS = {"the", "a", "an", "of", "and", "in", "on", "at", "to", "for"}
IA_JUNK = ("trailer", "teaser", "review", "reaction", "analysis", "soundtrack",
           "commentary", "behind the scenes", "interview", "podcast", "clip")
# Only collections where the Internet Archive itself curates public-domain films.
# Anything else (a random upload with a CC tag) is not proof the film is free.
IA_COLLECTIONS = {"feature_films", "film_noir", "film_scifi", "film_comedies",
                  "film_drama", "classic_movies", "moviesandfilms",
                  "publicdomainmovies", "public_domain_movies"}
IA_EXTRA = {"movie", "film", "full", "hd", "hq", "remastered", "restored", "version",
            "dvd", "dvd5", "dvd9", "1080p", "720p", "480p", "360p", "colorized", "bw",
            "silent", "public", "domain", "vhs", "vhsrip", "sub", "subs", "english",
            "arabic", "eng", "ara", "dubbed", "theatrical", "cut", "uncut", "edition",
            "special", "complete", "volume", "vol", "part", "webrip", "xvid", "divx"}
IA_EPISODE = re.compile(r"\b\d{1,2}\s*x\s*\d{1,2}\b|\b[Ss]\d{1,2}[Ee]\d{1,2}\b|\bepisode\b", re.I)


def http_json(url, body=None, timeout=25):
    data = json.dumps(body).encode() if body is not None else None
    headers = {"User-Agent": UA, "Accept": "application/json"}
    if data:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def size_ar(size):
    if size >= 1024 * 1024 * 1024:
        return "%.1f جيجا" % (size / (1024.0 ** 3))
    return mb(size)


def jw_search(query):
    """Titles matching `query` and their legal offers in Egypt (JustWatch)."""
    key = query.strip().lower()
    now = time.time()
    with JW_CACHE_LOCK:
        hit = JW_CACHE.get(key)
        if hit and hit[0] > now:
            return hit[1]
    body = {"query": JW_QUERY,
            "variables": {"f": {"searchQuery": query}, "c": "EG", "l": "ar"}}
    d = http_json(JW_URL, body)
    if d.get("errors") and not d.get("data"):
        raise RuntimeError((d["errors"][0] or {}).get("message", "justwatch error"))
    out = []
    edges = (((d.get("data") or {}).get("popularTitles") or {}).get("edges")) or []
    for e in edges:
        n = e.get("node") or {}
        c = n.get("content") or {}
        if not c.get("title"):
            continue
        offers = {}
        for o in n.get("offers") or []:
            mt = o.get("monetizationType") or ""
            name = (o.get("package") or {}).get("clearName") or ""
            if not mt or not name:
                continue
            price = (o.get("retailPrice") or "").replace("EGP", "").strip()
            k = (mt, name)
            prev = offers.get(k)
            if prev is None:
                offers[k] = price
            elif price:
                try:
                    if not prev or float(price) < float(prev):
                        offers[k] = price
                except ValueError:
                    pass
        ordered = sorted(offers.items(), key=lambda kv: (KIND_ORDER.get(kv[0][0], 9), kv[0][1]))
        out.append({
            "type": n.get("__typename") or "Movie",
            "title": c.get("title"),
            "year": c.get("originalReleaseYear"),
            "path": c.get("fullPath") or "",
            "en_title": ((n.get("en") or {}).get("title")) or "",
            "offers": [(mt, name, price) for (mt, name), price in ordered],
        })
        if len(out) >= 4:
            break
    with JW_CACHE_LOCK:
        if len(JW_CACHE) > 200:
            JW_CACHE.clear()
        JW_CACHE[key] = (now + JW_TTL, out)
    return out


def format_watch(results):
    lines = []
    for r in results[:3]:
        head = ("📺 " if r["type"] == "Show" else "🎬 ") + str(r["title"])
        en = r["en_title"]
        if en and en.strip().lower() != str(r["title"]).strip().lower():
            head += " / " + en
        if r["year"]:
            head += " (%s)" % r["year"]
        lines.append(head)
        if r["offers"]:
            for mt, name, price in r["offers"]:
                label = KIND_AR.get(mt, mt)
                if price:
                    lines.append("• %s: %s — %s جنيه" % (label, name, price))
                else:
                    lines.append("• %s: %s" % (label, name))
        else:
            lines.append("• مش لاقي عرض رسمي في مصر دلوقتي.")
        if r["path"]:
            lines.append("🔗 https://www.justwatch.com%s" % r["path"])
        lines.append("")
    return "\n".join(lines).strip()


def _norm_words(s):
    s = (s or "").lower()
    s = re.sub(r"[\(\[\{][^\)\]\}]*[\)\]\}]", " ", s)
    s = re.sub(r"[^0-9a-z\u0600-\u06FF]+", " ", s)
    out = []
    for w in s.split():
        if w in STOPWORDS or re.fullmatch(r"(18|19|20)\d{2}", w):
            continue
        out.append(w)
    return out


def _title_matches(query, title):
    """The item title must BE the title we searched, not merely contain a word of it."""
    q = _norm_words(query)
    t = _norm_words(title)
    if not q or t[:len(q)] != q:
        return False
    return all(w in IA_EXTRA for w in t[len(q):])


def ia_search(query):
    """Internet Archive movie items whose title matches and carry an open licence."""
    words = re.sub(r"[^0-9A-Za-z\u0600-\u06FF ]+", " ", query or "").split()
    if not words:
        return []
    q = "title:(%s) AND mediatype:movies" % " ".join(words[:8])
    params = urllib.parse.urlencode({
        "q": q, "rows": 25, "page": 1, "output": "json",
        "fl[]": ["identifier", "title", "year", "licenseurl", "collection", "downloads"],
        "sort[]": ["downloads desc"]}, doseq=True)
    d = http_json("https://archive.org/advancedsearch.php?" + params)
    found = []
    for doc in ((d.get("response") or {}).get("docs")) or []:
        title = str(doc.get("title") or "")
        low = title.lower()
        if not _title_matches(query, title):
            continue
        if any(j in low for j in IA_JUNK):
            continue
        lic = str(doc.get("licenseurl") or "").lower()
        if "creativecommons.org" not in lic and "publicdomain" not in lic:
            continue
        coll = doc.get("collection") or []
        if isinstance(coll, str):
            coll = [coll]
        if not IA_COLLECTIONS.intersection({str(c).lower() for c in coll}):
            continue
        if IA_EPISODE.search(title):
            continue
        try:
            if int(doc.get("year") or 0) > 1980:
                continue
        except (TypeError, ValueError):
            pass
        found.append({"identifier": doc.get("identifier"), "title": title,
                      "year": doc.get("year")})
        if len(found) >= 3:
            break
    return found


def ia_files(identifier):
    """Playable mp4 files of an item that look like a full film, not a clip."""
    d = http_json("https://archive.org/metadata/" + urllib.parse.quote(identifier), timeout=30)
    out = []
    for f in d.get("files") or []:
        name = f.get("name") or ""
        if not re.search(r"\.(mp4|m4v)$", name, re.I):
            continue
        try:
            size = int(f.get("size") or 0)
        except (TypeError, ValueError):
            size = 0
        if size <= 0:
            continue
        length = None
        raw = f.get("length")
        if raw:
            try:
                length = float(str(raw).split(":")[0]) if ":" not in str(raw) else \
                    sum(x * m for x, m in zip([float(p) for p in str(raw).split(":")[::-1]], [1, 60, 3600]))
            except (TypeError, ValueError):
                length = None
        if length is not None:
            if length < 1200:      # under 20 minutes: not a feature
                continue
        elif size < 80 * 1024 * 1024:
            continue
        out.append({"file": name, "size": size, "length": length,
                    "url": "https://archive.org/download/%s/%s" % (
                        urllib.parse.quote(identifier), urllib.parse.quote(name))})
    return out


def open_copy(query, en_title=""):
    """Open-licensed (public domain / CC) copy of a title on archive.org."""
    for cand in [t for t in (en_title, query) if t]:
        try:
            hits = ia_search(cand)
        except Exception as e:
            log("archive search error", e)
            return None
        for hit in hits:
            try:
                files = ia_files(hit["identifier"])
            except Exception as e:
                log("archive metadata error", e)
                continue
            if not files:
                continue
            small = [f for f in files if f["size"] <= MAX_UPLOAD]
            big = [f for f in files if f["size"] <= 2 * 1024 ** 3] or files
            hit["big"] = max(big, key=lambda f: f["size"])
            hit["small"] = max(small, key=lambda f: f["size"]) if small else None
            hit["page"] = "https://archive.org/details/%s" % hit["identifier"]
            return hit
    return None


def send_open_copy(chat_id, item):
    """Send the open-licensed file itself when a copy fits Telegram's 50 MB cap."""
    small = item.get("small")
    if not small:
        return False
    workdir = tempfile.mkdtemp(prefix="tgopen-")
    try:
        path = os.path.join(workdir, "open.mp4")
        download_direct(small["url"], path, referer="https://archive.org/")
        size = os.path.getsize(path)
        if size > MAX_UPLOAD:
            return False
        with open(path, "rb") as f:
            blob = f.read()
        caption = ("نسخة مفتوحة (مالك عام): %s\nالجودة: %s • الحجم: %s\n"
                   "النسخة الكاملة: %s" % (item["title"], small["file"], size_ar(size),
                                            item["big"]["url"]))
        res = api("sendVideo", {"chat_id": chat_id, "caption": caption[:1000],
                                "supports_streaming": "true"},
                  files={"video": ("open.mp4", blob, "video/mp4")}, timeout=900)
        if res.get("ok"):
            return True
        log("sendVideo failed", res.get("description"))
        return False
    except Exception as e:
        log("open copy send error", e)
        return False
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def handle_title(chat_id, text):
    query = " ".join((text or "").split())[:120]
    if len(query) < 2:
        reply(chat_id, MSG["bad_link"])
        return
    status = reply(chat_id, MSG["searching"] % query)
    status_id = (status.get("result") or {}).get("message_id") if status.get("ok") else None
    parts = []
    results = None
    try:
        results = jw_search(query)
    except Exception as e:
        log("justwatch error", e)
    if results is None:
        parts.append(MSG["search_offline"])
    elif not results:
        parts.append(MSG["search_none"] % query)
    else:
        parts.append(format_watch(results))

    item = None
    if results:
        item = open_copy(query, results[0].get("en_title") or "")
    if item:
        parts.append("⬇️ نسخة مفتوحة (مالك عام) على أرشيف الإنترنت:\n%s — %s\n%s\n%s" % (
            item["title"], size_ar(item["big"]["size"]), item["big"]["url"], item["page"]))

    out = "\n\n".join(parts)[:4000]
    if status_id:
        res = api("editMessageText", {"chat_id": chat_id, "message_id": status_id,
                                      "text": out, "disable_web_page_preview": "true"})
        if not res.get("ok"):
            reply(chat_id, out)
    else:
        reply(chat_id, out)

    if item:
        send_open_copy(chat_id, item)


def worker():
    while True:
        chat_id, url, status_id, selector = JOBS.get()
        try:
            handle_url(chat_id, url, status_id, selector)
        except Exception as e:
            log("worker error", e)
        finally:
            JOBS.task_done()


def on_update(update):
    if "callback_query" in update:
        choose_quality(update["callback_query"])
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
    if text.startswith("/start") or text.startswith("/help"):
        reply(chat_id, MSG["start"])
        return
    url = extract_url(text)
    if not url:
        threading.Thread(target=handle_title, args=(chat_id, text), daemon=True).start()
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
    threading.Thread(target=sweep_shared, daemon=True).start()
    if PORT:
        run_webhook()
    else:
        run_polling()


if __name__ == "__main__":
    main()
