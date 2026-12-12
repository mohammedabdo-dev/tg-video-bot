#!/usr/bin/env python3
"""Multi-tool Telegram bot: video downloader + image / video / PDF / file tools.

Webhook mode (PORT set) for Render; long polling otherwise.
"""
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

import tools_impl as T

TOKEN = os.environ.get("BOT_TOKEN", "").strip()
ALLOWED = {c.strip() for c in os.environ.get("ALLOWED_CHAT_IDS", "").split(",") if c.strip()}
YTDLP = os.environ.get("YTDLP", shutil.which("yt-dlp") or "yt-dlp")
FFMPEG = os.environ.get("FFMPEG", shutil.which("ffmpeg") or "ffmpeg")
FFPROBE = os.environ.get("FFPROBE", shutil.which("ffprobe") or "ffprobe")
COOKIES = os.environ.get("COOKIES_FILE", "")
PORT = int(os.environ.get("PORT", "0") or 0)
WEBHOOK_SECRET = os.environ.get("WEBHOOK_SECRET", "hook")
BASE_URL = ""

MAX_UPLOAD = 49 * 1024 * 1024
MAX_SOURCE = int(os.environ.get("MAX_SOURCE_MB", "500")) * 1024 * 1024
LINK_TTL = int(os.environ.get("LINK_TTL_MINUTES", "120")) * 60
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

JOBS = queue.Queue()
STATES = {}
SHARED = {}
SHARED_LOCK = threading.Lock()

HOME = "🏠 القائمة"
DONE = "✅ تم"


def log(*a):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), *a, flush=True)


def mb(n):
    return "%.1f ميجا" % (n / (1024.0 * 1024.0))


# ----------------------------------------------------------------- bot api ---

def api(method, data=None, files=None, timeout=180):
    url = "https://api.telegram.org/bot%s/%s" % (TOKEN, method)
    if not files:
        body = urllib.parse.urlencode(data or {}).encode()
        req = urllib.request.Request(url, data=body,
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
        req = urllib.request.Request(url, data=b"".join(chunks),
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


def send(chat_id, text, kb=None):
    data = {"chat_id": chat_id, "text": text, "disable_web_page_preview": "true"}
    if kb:
        data["reply_markup"] = json.dumps(kb, ensure_ascii=False)
    return api("sendMessage", data)


def btn(text, data):
    return {"text": text, "callback_data": data}


def grid(rows):
    return {"inline_keyboard": rows}


MENU = grid([
    [btn("🎬 فيديو", "cat:video"), btn("🖼 صور", "cat:img")],
    [btn("📄 ملفات و PDF", "cat:files"), btn("🧰 أدوات", "cat:tools")],
])

CATS = {
    "video": ("🎬 أدوات الفيديو", [
        [btn("⬇️ تحميل من لينك", "m:download"), btn("🎵 صوت من لينك", "m:download_audio")],
        [btn("🟣 ستيكر متحرك", "m:vsticker"), btn("✂️ قص", "m:vtrim")],
        [btn("🗜 ضغط", "m:vcompress"), btn("📱 ٩:١٦", "m:v916")],
        [btn("🎞 GIF", "m:vgif"), btn("🔊 سحب الصوت", "m:vaudio")],
        [btn(HOME, "m:home")],
    ]),
    "img": ("🖼 أدوات الصور", [
        [btn("🟨 ستيكر", "m:isticker"), btn("🗜 ضغط", "m:icompress")],
        [btn("📐 تغيير المقاس", "m:iresize"), btn("📸 HEIC → JPG", "m:heic")],
        [btn("💧 علامة مائية", "m:watermark"), btn("✂️ شيل الخلفية", "m:bgremove")],
        [btn("🔤 صورة → نص (OCR)", "m:ocr")],
        [btn(HOME, "m:home")],
    ]),
    "files": ("📄 ملفات و PDF", [
        [btn("🖼 صور → PDF", "m:img2pdf"), btn("📄 PDF → صور", "m:pdf2img")],
        [btn("🔗 دمج PDF", "m:pdfmerge"), btn("✂️ تقسيم PDF", "m:pdfsplit")],
        [btn("🔤 نص من PDF", "m:pdftext"), btn("📝 Word/Excel → PDF", "m:office")],
        [btn("🗜 ضغط ZIP", "m:zip"), btn("📦 فك ZIP", "m:unzip")],
        [btn(HOME, "m:home")],
    ]),
    "tools": ("🧰 أدوات", [
        [btn("🗣 نص → صوت", "m:tts"), btn("🔳 QR", "m:qr")],
        [btn("📶 QR واي فاي", "m:wifi"), btn("🔍 قراءة QR", "m:qrread")],
        [btn("🔑 باسورد", "m:pass"), btn("📏 محول وحدات", "m:units")],
        [btn("🧹 تنضيف نص عربي", "m:clean"), btn("🔗 استخراج لينكات", "m:links")],
        [btn("⏰ تذكير", "m:remind"), btn("🎬 تحميل من لينك", "m:download")],
        [btn(HOME, "m:home")],
    ]),
}

PROMPTS = {
    "download": "ابعت اللينك وأنا أرجّعلك الفيديو بأعلى جودة.",
    "download_audio": "ابعت اللينك وأنا أرجّعلك الصوت mp3.",
    "vsticker": "ابعت الفيديو (أول ٣ ثواني هيتحولوا ستيكر متحرك).",
    "vtrim": "ابعت الفيديو، وبعدها اكتب البداية والمدة بالثواني (مثال: 5 20).",
    "vcompress": "ابعت الفيديو وأنا أضغطه.",
    "v916": "ابعت الفيديو وأنا أحوّله ٩:١٦.",
    "vgif": "ابعت الفيديو (أول ٨ ثواني هيتحولوا GIF).",
    "vaudio": "ابعت الفيديو وأنا أسحب منه الصوت mp3.",
    "isticker": "ابعت الصورة وأنا أرجّعها ستيكر.",
    "icompress": "ابعت الصورة وأنا أضغطها.",
    "iresize": "ابعت الصورة وأنا أصغّرها لأقصى ١٠٨٠ بكسل.",
    "heic": "ابعت صورة HEIC (ابعتھا كـ«ملف» لو تليجرام حوّلها) وأنا أحوّلها JPG.",
    "watermark": "ابعت الصورة، وبعدها اكتب النص اللى عايزه علامة مائية.",
    "bgremove": "ابعت الصورة (خلفية بيضا/فاتحة) وأنا أشيلها.",
    "ocr": "ابعت الصورة وأنا أستخرج النص منها (عربي + إنجليزي).",
    "img2pdf": "ابعت الصور واحدة ورا التانية، ولما تخلص اضغط «✅ تم».",
    "pdf2img": "ابعت ملف PDF وأنا أحوّل أول ٢٠ صفحة صور.",
    "pdfmerge": "ابعت ملفات PDF واحدة ورا التانية، ولما تخلص اضغط «✅ تم».",
    "pdfsplit": "ابعت ملف PDF وأنا أقسّمه صفحات (ZIP).",
    "pdftext": "ابعت ملف PDF وأنا أستخرج النص.",
    "office": "ابعت ملف Word (.docx) أو Excel (.xlsx) وأنا أحوّله PDF.",
    "zip": "ابعت الملفات، ولما تخلص اضغط «✅ تم».",
    "unzip": "ابعت ملف ZIP وأنا أفكّه.",
    "tts": "اكتب النص العربي وأنا أرجّعلك صوت.",
    "qr": "اكتب النص أو اللينك وأنا أعملك QR.",
    "wifi": "اكتب اسم الشبكة والباسورد في سطر واحد (مثال: MyWifi 12345678).",
    "qrread": "ابعت صورة فيها QR وأنا أقراها.",
    "pass": "اكتب طول الباسورد (مثال: 16) أو اكتب «أرقام» لباسورد أرقام بس.",
    "units": "اكتب التحويل (مثال: 10 km to mi أو 100 c to f).",
    "clean": "ابعت النص العربي وأنا أنضفه وأعدّ كلماته.",
    "links": "ابعت نص (أو صورة) وأنا أستخرج اللينكات.",
    "remind": "اكتب المدة والنص (مثال: 10m اشرب ميه) — m دقايق، h ساعات.",
}

COLLECT = {"img2pdf", "pdfmerge", "zip"}


def prompt_for(mode, chat_id):
    text = PROMPTS.get(mode, "ابعت المطلوب.")
    st = STATES.setdefault(chat_id, {})
    kb = None
    if mode in COLLECT:
        st["files"] = []
        kb = grid([[btn(DONE, "m:done")], [btn(HOME, "m:home")]])
    return text, kb


# ------------------------------------------------------------------ download --

def download_best(url, workdir, audio_only=False):
    out = os.path.join(workdir, "%(extractor)s-%(id)s.%(ext)s")
    cmd = [YTDLP, "-o", out, "--no-playlist", "--no-warnings", "--quiet",
           "--socket-timeout", "25", "--retries", "3", "--restrict-filenames"]
    if audio_only:
        cmd += ["-x", "--audio-format", "mp3", "--audio-quality", "0", "-f", "ba/b"]
    else:
        cmd += ["-f", "bv*+ba/b", "--merge-output-format", "mp4",
                "--max-filesize", str(MAX_SOURCE)]
    cmd += ["--print", "after_move:filepath", url]
    if COOKIES and os.path.exists(COOKIES):
        cmd[1:1] = ["--cookies", COOKIES]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
    except subprocess.TimeoutExpired:
        return None
    for line in (p.stdout or "").splitlines()[::-1]:
        line = line.strip()
        if line and os.path.exists(line):
            return line
    log("yt-dlp failed", (p.stderr or "").strip().splitlines()[-1:])
    return None


def download_direct(src, out, referer="https://www.tiktok.com/"):
    req = urllib.request.Request(src, headers={"User-Agent": UA, "Referer": referer, "Accept": "*/*"})
    with urllib.request.urlopen(req, timeout=180) as r, open(out, "wb") as f:
        shutil.copyfileobj(r, f)


def tiktok_fallback(url, workdir):
    if "tiktok" not in url:
        return None
    try:
        req = urllib.request.Request("https://tikwm.com/api/?url=" + urllib.parse.quote(url, safe=""),
                                     headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=45) as r:
            d = json.loads(r.read().decode("utf-8", "replace"))
        data = d.get("data") or {}
        src = data.get("hdplay") or data.get("play")
        if d.get("code") != 0 or not src:
            return None
        out = os.path.join(workdir, "tiktok.mp4")
        download_direct(src, out)
        return out if os.path.getsize(out) > 1024 else None
    except Exception as e:
        log("tikwm failed", e)
        return None


def serve_link(path, label):
    if not BASE_URL:
        return None
    token = secrets.token_urlsafe(12)
    share = os.path.join(tempfile.gettempdir(), "tgshare")
    os.makedirs(share, exist_ok=True)
    dest = os.path.join(share, token + os.path.splitext(path)[1])
    shutil.move(path, dest)
    with SHARED_LOCK:
        SHARED[token] = {"path": dest, "expires": time.time() + LINK_TTL, "size": os.path.getsize(dest)}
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


# ------------------------------------------------------------------ sending --

def get_file(file_id):
    r = api("getFile", {"file_id": file_id})
    if not r.get("ok"):
        raise T.ToolError("مقدرتش أجيب الملف من تليجرام")
    path = r["result"]["file_path"]
    url = "https://api.telegram.org/file/bot%s/%s" % (TOKEN, path)
    tmp = tempfile.mkdtemp(prefix="tgin-")
    dest = os.path.join(tmp, os.path.basename(path) or "file")
    urllib.request.urlretrieve(url, dest)
    return dest


def push_file(chat_id, path, caption="", kind="document"):
    size = os.path.getsize(path)
    if size > MAX_UPLOAD:
        link = serve_link(path, caption)
        if link:
            send(chat_id, "%s\n\nالحجم: %s (أكبر من سقف تليجرام)\nلينك تحميل مباشر:\n%s"
                 % (caption, mb(size), link))
        else:
            send(chat_id, "%s\n\nالحجم %s أكبر من سقف تليجرام." % (caption, mb(size)))
        return
    blob = open(path, "rb").read()
    name = os.path.basename(path)
    ext = os.path.splitext(name)[1].lower()
    with open(path, "rb") as f:
        data = {"chat_id": chat_id, "caption": caption[:1000]}
        if kind == "photo" and ext in (".jpg", ".jpeg", ".png"):
            r = api("sendPhoto", data, files={"photo": (name, blob, "image/jpeg")})
        elif kind == "video" and ext == ".mp4":
            data["supports_streaming"] = "true"
            r = api("sendVideo", data, files={"video": (name, blob, "video/mp4")})
        elif kind == "sticker":
            if ext == ".webm":
                r = api("sendSticker", data, files={"sticker": (name, blob, "video/webm")})
            else:
                r = api("sendSticker", data, files={"sticker": (name, blob, "image/png")})
        elif kind == "audio":
            r = api("sendAudio", data, files={"audio": (name, blob, "audio/mpeg")})
        elif kind == "voice":
            r = api("sendVoice", data, files={"voice": (name, blob, "audio/ogg")})
        elif kind == "animation" and ext == ".gif":
            r = api("sendAnimation", data, files={"animation": (name, blob, "image/gif")})
        else:
            r = api("sendDocument", data, files={"document": (name, blob, "application/octet-stream")})
    if not r.get("ok"):
        log("send failed", r.get("description"))
        send(chat_id, "مقدرتش أبعته: %s" % (r.get("description") or "")[:120])


# ------------------------------------------------------------------ workers --

def job_download(chat_id, url, audio_only=False):
    work = tempfile.mkdtemp(prefix="tgdl-")
    try:
        path = download_best(url, work, audio_only=audio_only)
        if not path and not audio_only:
            path = tiktok_fallback(url, work)
        if not path:
            send(chat_id, "مقدرتش أنزّل اللينك ده. جرب لينك تاني أو تأكد إن الفيديو مش خاص.")
            return
        if audio_only:
            push_file(chat_id, path, "الصوت جاهز", "audio")
            return
        w, h, dur = T._probe(path)
        cap = "الجودة: %s • الحجم: %s" % ("%dp" % min(w, h) if h else "؟", mb(os.path.getsize(path)))
        push_file(chat_id, path, cap, "video")
    except Exception as e:
        log("download error", e)
        send(chat_id, "حصلت مشكلة فى التحميل.")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def job_media(chat_id, mode, path, extra=None):
    work = tempfile.mkdtemp(prefix="tgjob-")
    try:
        out = os.path.join(work, "out")
        if mode == "isticker":
            push_file(chat_id, T.photo_to_sticker(path, out + ".png"), "", "sticker")
        elif mode == "vsticker":
            push_file(chat_id, T.video_to_sticker(path, out + ".webm"), "", "sticker")
        elif mode == "icompress":
            p = T.image_compress(path, out + ".jpg")
            send(chat_id, "الحجم: %s ← %s" % (mb(os.path.getsize(path)), mb(os.path.getsize(p))))
            push_file(chat_id, p, "", "photo")
        elif mode == "iresize":
            push_file(chat_id, T.image_resize(path, out + ".jpg"), "", "photo")
        elif mode == "heic":
            push_file(chat_id, T.heic_to_jpg(path, out + ".jpg"), "", "photo")
        elif mode == "watermark":
            push_file(chat_id, T.image_watermark(path, out + ".jpg", extra or "watermark"), "", "photo")
        elif mode == "bgremove":
            push_file(chat_id, T.remove_light_bg(path, out + ".png"), "", "document")
        elif mode == "ocr":
            txt = T.ocr(path)
            send(chat_id, ("النص المستخرج:\n\n" + txt)[:3800] if txt else "مفيش نص واضح فى الصورة.")
        elif mode == "qrread":
            send(chat_id, "المحتوى:\n" + T.qr_read(path)[:3500])
        elif mode == "vcompress":
            push_file(chat_id, T.video_compress(path, out + ".mp4"), "الفيديو بعد الضغط", "video")
        elif mode == "v916":
            push_file(chat_id, T.video_to_9x16(path, out + ".mp4"), "٩:١٦", "video")
        elif mode == "vgif":
            push_file(chat_id, T.video_to_gif(path, out + ".gif"), "", "animation")
        elif mode == "vaudio":
            push_file(chat_id, T.extract_audio(path, out + ".mp3"), "", "audio")
        elif mode == "vtrim":
            start, dur = extra
            push_file(chat_id, T.video_trim(path, out + ".mp4", start, dur), "المقطع", "video")
        elif mode == "pdf2img":
            imgs = T.pdf_to_images(path, work)
            send(chat_id, "عدد الصفحات: %d" % len(imgs))
            for p in imgs[:10]:
                push_file(chat_id, p, "", "photo")
            if len(imgs) > 10:
                push_file(chat_id, T.zip_files(imgs, os.path.join(work, "pages.zip")), "باقي الصفحات", "document")
        elif mode == "pdfsplit":
            parts = T.pdf_split(path, work)
            push_file(chat_id, T.zip_files(parts, os.path.join(work, "pages.zip")), "الصفحات", "document")
        elif mode == "pdftext":
            txt = T.pdf_text(path)
            send(chat_id, ("النص:\n\n" + txt)[:3800] if txt else "مفيش نص (يمكن الملف صور ممسوحة).")
        elif mode == "office":
            push_file(chat_id, T.office_to_pdf(path, out + ".pdf"), "", "document")
        elif mode == "unzip":
            files = T.unzip(path, work)
            send(chat_id, "عدد الملفات: %d" % len(files))
            for p in files[:10]:
                push_file(chat_id, p, "", "document")
    except T.ToolError as e:
        send(chat_id, "مشكلة: %s" % str(e)[:200])
    except Exception as e:
        log("job error", mode, e)
        send(chat_id, "حصل خطأ فى الأداة دي.")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def job_collect(chat_id, mode, files):
    work = tempfile.mkdtemp(prefix="tgcol-")
    try:
        if mode == "img2pdf":
            out = T.images_to_pdf(files, os.path.join(work, "images.pdf"))
        elif mode == "pdfmerge":
            out = T.pdf_merge(files, os.path.join(work, "merged.pdf"))
        elif mode == "zip":
            out = T.zip_files(files, os.path.join(work, "files.zip"))
        else:
            return
        push_file(chat_id, out, "", "document")
    except T.ToolError as e:
        send(chat_id, "مشكلة: %s" % str(e)[:200])
    except Exception as e:
        log("collect error", e)
        send(chat_id, "حصل خطأ.")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def worker():
    while True:
        fn, args = JOBS.get()
        try:
            fn(*args)
        except Exception as e:
            log("worker error", e)
        finally:
            JOBS.task_done()


# ------------------------------------------------------------------ routing ---

def do_reminder(chat_id, text):
    m = re.match(r"^\s*(\d+)\s*([smh])\s+(.+)$", text)
    if not m:
        send(chat_id, "الصيغة: 10m اشرب ميه (m دقايق، h ساعات، s ثواني)")
        return
    n, unit, msg = int(m.group(1)), m.group(2), m.group(3)
    secs = n * {"s": 1, "m": 60, "h": 3600}[unit]

    def fire():
        time.sleep(secs)
        send(chat_id, "⏰ تذكير: " + msg)

    threading.Thread(target=fire, daemon=True).start()
    send(chat_id, "تمام، هفكّرك بعد %d %s." % (n, {"s": "ثانية", "m": "دقيقة", "h": "ساعة"}[unit]))


def handle_text(chat_id, text):
    st = STATES.get(chat_id, {})
    mode = st.get("mode")
    if text in ("/start", "/help", "القائمة"):
        st["mode"] = None
        STATES[chat_id] = st
        send(chat_id, "أهلاً 👋\nاختار القسم:", MENU)
        return
    if not mode:
        url = re.search(r"https?://\S+", text)
        if url:
            send(chat_id, "بنزّل الفيديو...")
            JOBS.put((job_download, (chat_id, url.group(0), False)))
        else:
            send(chat_id, "اختار أداة من القائمة الأول:", MENU)
        return

    pending = st.get("pending")
    try:
        if mode in ("download", "download_audio"):
            url = re.search(r"https?://\S+", text)
            if not url:
                send(chat_id, "ابعت لينك صحيح.")
                return
            send(chat_id, "بجهّز الملف...")
            JOBS.put((job_download, (chat_id, url.group(0), mode == "download_audio")))
        elif mode == "tts":
            send(chat_id, "بسجّل الصوت...")
            out = os.path.join(tempfile.mkdtemp(), "tts.mp3")
            voice = "ar-EG-ShakirNeural" if "راجل" in text or "male" in text.lower() else "ar-EG-SalmaNeural"
            push_file(chat_id, T.text_to_speech(text[:1200], out, voice), "", "audio")
        elif mode == "qr":
            out = os.path.join(tempfile.mkdtemp(), "qr.png")
            push_file(chat_id, T.qr_make(text, out), "", "photo")
        elif mode == "wifi":
            parts = text.split()
            if len(parts) < 2:
                send(chat_id, "اكتب: اسم الشبكة الباسورد")
                return
            out = os.path.join(tempfile.mkdtemp(), "wifi.png")
            push_file(chat_id, T.wifi_qr(parts[0], parts[1], out), "امسح الكود للاتصال", "photo")
        elif mode == "pass":
            digits = "ارقام" in text or "أرقام" in text
            n = re.search(r"\d+", text)
            pw = T.password_gen(int(n.group(0)) if n else 16, digits)
            send(chat_id, "الباسورد:\n`%s`" % pw)
        elif mode == "units":
            send(chat_id, T.convert_unit(text))
        elif mode == "clean":
            send(chat_id, T.clean_arabic(text))
        elif mode == "links":
            links = T.extract_links(text)
            send(chat_id, ("اللينكات:\n" + "\n".join(links[:30])) if links else "مفيش لينكات.")
        elif mode == "remind":
            do_reminder(chat_id, text)
        elif mode in ("watermark", "vtrim") and pending:
            if mode == "watermark":
                JOBS.put((job_media, (chat_id, "watermark", pending, text)))
            else:
                nums = re.findall(r"\d+(?:\.\d+)?", text)
                if len(nums) < 2:
                    send(chat_id, "اكتب: البداية المدة (مثال: 5 20)")
                    return
                JOBS.put((job_media, (chat_id, "vtrim", pending, (float(nums[0]), float(nums[1])))))
            st.pop("pending", None)
            st["mode"] = None
        else:
            send(chat_id, PROMPTS.get(mode, "ابعت الملف المطلوب."))
    except T.ToolError as e:
        send(chat_id, "مشكلة: %s" % str(e)[:200])
    except Exception as e:
        log("text handler error", mode, e)
        send(chat_id, "حصل خطأ.")


def handle_media(chat_id, kind, file_id, fname=""):
    st = STATES.get(chat_id, {})
    mode = st.get("mode")
    if not mode:
        send(chat_id, "اختار أداة الأول:", MENU)
        return
    try:
        path = get_file(file_id)
    except T.ToolError as e:
        send(chat_id, str(e))
        return
    if fname:
        ext = os.path.splitext(fname)[1]
        if ext and not path.endswith(ext):
            new = path + ext
            os.replace(path, new)
            path = new

    if mode in COLLECT:
        st.setdefault("files", []).append(path)
        send(chat_id, "تم (%d). ابعت كمان أو اضغط «✅ تم»." % len(st["files"]),
             grid([[btn(DONE, "m:done")], [btn(HOME, "m:home")]]))
        return
    if mode in ("watermark", "vtrim"):
        st["pending"] = path
        send(chat_id, "ابعت النص بتاع العلامة المائية." if mode == "watermark"
             else "اكتب: البداية المدة (مثال: 5 20)")
        return
    if mode == "links":
        txt = T.ocr(path)
        links = T.extract_links(txt)
        send(chat_id, ("اللينكات:\n" + "\n".join(links[:30])) if links else "مفيش لينكات فى الصورة.")
        return
    if mode == "img2pdf" and kind != "photo":
        pass
    send(chat_id, "بشتغل على الملف...")
    JOBS.put((job_media, (chat_id, mode, path)))


def on_callback(chat_id, data, cb_id):
    api("answerCallbackQuery", {"callback_query_id": cb_id})
    st = STATES.setdefault(chat_id, {})
    if data.startswith("cat:"):
        key = data.split(":", 1)[1]
        title, rows = CATS[key]
        st["mode"] = None
        send(chat_id, title, grid(rows))
        return
    if data == "m:home":
        st["mode"] = None
        send(chat_id, "اختار القسم:", MENU)
        return
    if data == "m:done":
        files = st.get("files") or []
        mode = st.get("mode")
        if not files:
            send(chat_id, "مفيش ملفات.")
            return
        send(chat_id, "بجهّز الملف...")
        JOBS.put((job_collect, (chat_id, mode, list(files))))
        st["files"] = []
        st["mode"] = None
        return
    mode = data.split(":", 1)[1]
    st["mode"] = mode
    text, kb = prompt_for(mode, chat_id)
    send(chat_id, text, kb or grid([[btn(HOME, "m:home")]]))


def on_update(update):
    if "callback_query" in update:
        cq = update["callback_query"]
        chat_id = ((cq.get("message") or {}).get("chat") or {}).get("id")
        if chat_id is None:
            return
        if ALLOWED and str(chat_id) not in ALLOWED:
            send(chat_id, "البوت ده مش متاح لك.")
            return
        on_callback(chat_id, cq.get("data") or "", cq.get("id"))
        return
    msg = update.get("message") or update.get("edited_message") or {}
    if not msg:
        return
    chat_id = (msg.get("chat") or {}).get("id")
    if chat_id is None:
        return
    if ALLOWED and str(chat_id) not in ALLOWED:
        send(chat_id, "البوت ده مش متاح لك.")
        return
    text = msg.get("text") or msg.get("caption") or ""
    if text.startswith("/start") or text.startswith("/help"):
        handle_text(chat_id, "/start")
        return
    if msg.get("photo"):
        handle_media(chat_id, "photo", msg["photo"][-1]["file_id"])
        return
    doc = msg.get("document")
    if doc:
        handle_media(chat_id, "document", doc["file_id"], doc.get("file_name") or "")
        return
    if msg.get("video"):
        handle_media(chat_id, "video", msg["video"]["file_id"])
        return
    if msg.get("audio"):
        handle_media(chat_id, "audio", msg["audio"]["file_id"])
        return
    if msg.get("voice"):
        handle_media(chat_id, "voice", msg["voice"]["file_id"])
        return
    if text:
        handle_text(chat_id, text)


# --------------------------------------------------------------- transports ---

def run_polling():
    log("long polling started")
    offset = None
    while True:
        data = {"timeout": 50, "allowed_updates": json.dumps(["message", "callback_query"])}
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

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _plain(self, code, body=b"ok"):
            self.send_response(code)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            if not self.path.startswith("/" + WEBHOOK_SECRET):
                return self._plain(404, b"no")
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n)
            self._plain(200)
            try:
                on_update(json.loads(raw.decode()))
            except Exception as e:
                log("webhook error", e)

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
            start, end, partial = 0, size - 1, False
            rng = self.headers.get("Range")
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
            self.send_header("Content-Disposition", 'attachment; filename="file"')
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

        def log_message(self, *a):
            pass

    if BASE_URL:
        hook = "%s/%s" % (BASE_URL, WEBHOOK_SECRET)
        res = api("setWebhook", {"url": hook,
                                 "allowed_updates": json.dumps(["message", "callback_query"])})
        log("setWebhook", hook, res.get("ok"), res.get("description", ""))
    log("webhook server on port", PORT)
    ThreadingHTTPServer(("0.0.0.0", PORT), H).serve_forever()


def main():
    global BASE_URL
    if len(sys.argv) > 2 and sys.argv[1] == "--selftest":
        work = tempfile.mkdtemp(prefix="tgdl-")
        path = download_best(sys.argv[2], work) or tiktok_fallback(sys.argv[2], work)
        print("OK" if path else "FAILED", path or "")
        shutil.rmtree(work, ignore_errors=True)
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
