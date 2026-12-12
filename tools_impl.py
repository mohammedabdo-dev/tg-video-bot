"""Media / document helpers for the Telegram bot. Every function takes local file paths."""
import asyncio
import io
import os
import re
import subprocess
import zipfile

import pillow_heif
import pypdf
import qrcode
import zxingcpp
from PIL import Image, ImageDraw, ImageFont

pillow_heif.register_heif_opener()

FFMPEG = os.environ.get("FFMPEG", "ffmpeg")
FFPROBE = os.environ.get("FFPROBE", "ffprobe")
TESSERACT = os.environ.get("TESSERACT", "tesseract")
PDFTOPPM = os.environ.get("PDFTOPPM", "pdftoppm")
FONT = os.environ.get("FONT_PATH", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf")


class ToolError(Exception):
    pass


def _run(cmd, timeout=600):
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if p.returncode != 0:
        raise ToolError((p.stderr or p.stdout or "command failed")[-300:])
    return p


def _font(size):
    try:
        return ImageFont.truetype(FONT, size)
    except Exception:
        return ImageFont.load_default()


def _probe(path):
    p = subprocess.run([FFPROBE, "-v", "error", "-select_streams", "v:0",
                        "-show_entries", "stream=width,height:format=duration",
                        "-of", "json", path], capture_output=True, text=True, timeout=60)
    import json as _json
    d = _json.loads(p.stdout or "{}")
    st = (d.get("streams") or [{}])[0]
    return int(st.get("width") or 0), int(st.get("height") or 0), float((d.get("format") or {}).get("duration") or 0)


# ------------------------------------------------------------------ images ---

def photo_to_sticker(src, out):
    im = Image.open(src).convert("RGBA")
    side = 512
    im.thumbnail((side, side), Image.LANCZOS)
    canvas = Image.new("RGBA", (side, side), (0, 0, 0, 0))
    canvas.paste(im, ((side - im.width) // 2, (side - im.height) // 2), im)
    canvas.save(out, "PNG")
    return out


def image_compress(src, out, quality=70, max_side=1600):
    im = Image.open(src).convert("RGB")
    im.thumbnail((max_side, max_side), Image.LANCZOS)
    im.save(out, "JPEG", quality=quality, optimize=True)
    return out


def image_resize(src, out, max_side=1080):
    im = Image.open(src).convert("RGB")
    im.thumbnail((max_side, max_side), Image.LANCZOS)
    im.save(out, "JPEG", quality=90)
    return out


def heic_to_jpg(src, out):
    im = Image.open(src).convert("RGB")
    im.save(out, "JPEG", quality=92)
    return out


def image_watermark(src, out, text):
    im = Image.open(src).convert("RGB")
    draw = ImageDraw.Draw(im, "RGBA")
    size = max(18, im.width // 22)
    font = _font(size)
    bbox = draw.textbbox((0, 0), text, font=font)
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    pad = size // 2
    x, y = im.width - tw - pad, im.height - th - pad
    draw.rectangle([x - pad, y - pad, x + tw + pad, y + th + pad], fill=(0, 0, 0, 90))
    draw.text((x, y), text, font=font, fill=(255, 255, 255, 230))
    im.save(out, "JPEG", quality=92)
    return out


def remove_light_bg(src, out, tol=32):
    """Make a near-white background transparent (works on product shots / logos)."""
    im = Image.open(src).convert("RGBA")
    px = im.load()
    w, h = im.size
    for y in range(h):
        for x in range(w):
            r, g, b, a = px[x, y]
            if r >= 255 - tol and g >= 255 - tol and b >= 255 - tol:
                px[x, y] = (r, g, b, 0)
    im.save(out, "PNG")
    return out


def ocr(src, langs="ara+eng"):
    out = src + ".ocr"
    try:
        _run([TESSERACT, src, out, "-l", langs, "--psm", "3"])
    except ToolError:
        _run([TESSERACT, src, out, "-l", "eng", "--psm", "3"])
    with open(out + ".txt", encoding="utf-8", errors="replace") as f:
        return f.read().strip()


# ------------------------------------------------------------------- video ---

def video_to_sticker(src, out, seconds=3):
    _run([FFMPEG, "-y", "-t", str(seconds), "-i", src,
          "-vf", "scale=512:512:force_original_aspect_ratio=decrease,"
                 "pad=512:512:(ow-iw)/2:(oh-ih)/2:color=black@0,fps=30",
          "-c:v", "libvpx-vp9", "-b:v", "600k", "-an", out], timeout=900)
    return out


def video_trim(src, out, start=0, duration=30):
    _run([FFMPEG, "-y", "-ss", str(start), "-t", str(duration), "-i", src,
          "-c", "copy", "-movflags", "+faststart", out])
    return out


def video_compress(src, out, crf=30, height=720):
    _run([FFMPEG, "-y", "-i", src,
          "-vf", "scale='min(%d,ih)':-2" % height,
          "-c:v", "libx264", "-preset", "veryfast", "-crf", str(crf),
          "-c:a", "aac", "-b:a", "96k", "-movflags", "+faststart", out], timeout=1800)
    return out


def video_to_9x16(src, out):
    w, h, _ = _probe(src)
    if not w or not h:
        raise ToolError("مقدرتش أقرأ أبعاد الفيديو")
    tw = int(h * 9 / 16) if h * 9 / 16 <= w else w
    th = int(tw * 16 / 9)
    vf = "crop=%d:%d:(iw-%d)/2:(ih-%d)/2,scale=720:1280" % (tw, th, tw, th)
    _run([FFMPEG, "-y", "-i", src, "-vf", vf,
          "-c:v", "libx264", "-preset", "veryfast", "-crf", "26",
          "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", out], timeout=1800)
    return out


def video_to_gif(src, out, seconds=8, width=480, fps=12):
    _run([FFMPEG, "-y", "-t", str(seconds), "-i", src,
          "-vf", "fps=%d,scale=%d:-1:flags=lanczos,split[a][b];[a]palettegen[p];[b][p]paletteuse" % (fps, width),
          "-loop", "0", out], timeout=1200)
    return out


def extract_audio(src, out):
    _run([FFMPEG, "-y", "-i", src, "-vn", "-c:a", "libmp3lame", "-b:a", "192k", out], timeout=1200)
    return out


# --------------------------------------------------------------------- pdf ---

def images_to_pdf(paths, out):
    imgs = []
    for p in paths:
        im = Image.open(p).convert("RGB")
        imgs.append(im)
    if not imgs:
        raise ToolError("مفيش صور")
    imgs[0].save(out, "PDF", save_all=True, append_images=imgs[1:], resolution=150)
    return out


def pdf_to_images(src, outdir, max_pages=20):
    base = os.path.join(outdir, "page")
    _run([PDFTOPPM, "-r", "120", "-png", "-l", str(max_pages), src, base])
    return sorted(os.path.join(outdir, f) for f in os.listdir(outdir) if f.startswith("page") and f.endswith(".png"))


def pdf_merge(paths, out):
    w = pypdf.PdfWriter()
    for p in paths:
        w.append(p)
    with open(out, "wb") as f:
        w.write(f)
    return out


def pdf_split(src, outdir, max_parts=20):
    r = pypdf.PdfReader(src)
    outs = []
    for i, page in enumerate(r.pages[:max_parts]):
        w = pypdf.PdfWriter()
        w.add_page(page)
        p = os.path.join(outdir, "part-%02d.pdf" % (i + 1))
        with open(p, "wb") as f:
            w.write(f)
        outs.append(p)
    return outs


def pdf_text(src, max_pages=15):
    r = pypdf.PdfReader(src)
    parts = []
    for page in r.pages[:max_pages]:
        parts.append(page.extract_text() or "")
    return "\n".join(parts).strip()


def office_to_pdf(src, out):
    """docx/xlsx -> PDF with reportlab (text and tables only, no original styling)."""
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    styles = getSampleStyleSheet()
    story = []
    ext = os.path.splitext(src)[1].lower()
    if ext == ".docx":
        import docx
        d = docx.Document(src)
        for para in d.paragraphs:
            if para.text.strip():
                story.append(Paragraph(para.text.replace("&", "&amp;"), styles["BodyText"]))
                story.append(Spacer(1, 6))
        for t in d.tables:
            rows = [[c.text for c in row.cells] for row in t.rows]
            if rows:
                story.append(Table(rows))
                story.append(Spacer(1, 8))
    elif ext in (".xlsx", ".xlsm"):
        import openpyxl
        wb = openpyxl.load_workbook(src, data_only=True)
        for ws in wb.worksheets[:5]:
            story.append(Paragraph(ws.title, styles["Heading2"]))
            rows = []
            for row in ws.iter_rows(values_only=True, max_row=200):
                rows.append(["" if v is None else str(v) for v in row])
            if rows:
                story.append(Table(rows))
            story.append(Spacer(1, 10))
    else:
        raise ToolError("الصيغة دي مش مدعومة (Word أو Excel بس)")
    SimpleDocTemplate(out, pagesize=A4).build(story)
    return out


# ------------------------------------------------------------------- audio ---

def text_to_speech(text, out, voice="ar-EG-SalmaNeural"):
    import edge_tts

    async def go():
        await edge_tts.Communicate(text, voice).save(out)

    asyncio.run(go())
    if not os.path.exists(out) or os.path.getsize(out) < 1000:
        raise ToolError("الصوت مطلعش")
    return out


# --------------------------------------------------------------------- qr ----

def qr_make(text, out):
    qr = qrcode.QRCode(box_size=10, border=2)
    qr.add_data(text)
    qr.make(fit=True)
    qr.make_image(fill_color="black", back_color="white").convert("RGB").save(out, "PNG")
    return out


def wifi_qr(ssid, password, out, enc="WPA"):
    return qr_make("WIFI:T:%s;S:%s;P:%s;;" % (enc, ssid, password), out)


def qr_read(src):
    im = Image.open(src).convert("RGB")
    res = zxingcpp.read_barcodes(im)
    if not res:
        raise ToolError("مفيش QR فى الصورة")
    return "\n".join(r.text for r in res)


# ------------------------------------------------------------------ files ----

def zip_files(paths, out):
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for p in paths:
            z.write(p, os.path.basename(p))
    return out


def unzip(src, outdir, max_files=30, max_size=200 * 1024 * 1024):
    outs = []
    with zipfile.ZipFile(src) as z:
        total = 0
        for info in z.infolist()[:max_files]:
            if info.is_dir():
                continue
            total += info.file_size
            if total > max_size:
                raise ToolError("الملف المضغوط كبير أوى")
            name = os.path.basename(info.filename) or "file"
            target = os.path.join(outdir, name)
            with z.open(info) as fsrc, open(target, "wb") as fdst:
                fdst.write(fsrc.read())
            outs.append(target)
    return outs


# ------------------------------------------------------------------- utils ---

_UNITS = {
    "length": {"mm": 0.001, "cm": 0.01, "m": 1.0, "km": 1000.0, "in": 0.0254, "ft": 0.3048, "yd": 0.9144, "mi": 1609.344},
    "mass": {"mg": 0.001, "g": 1.0, "kg": 1000.0, "ton": 1000000.0, "lb": 453.59237, "oz": 28.349523},
    "data": {"kb": 1024.0, "mb": 1024.0 ** 2, "gb": 1024.0 ** 3, "tb": 1024.0 ** 4},
}
_AR_UNITS = {"كم": "km", "كيلومتر": "km", "متر": "m", "سم": "cm", "سنتيمتر": "cm", "مم": "mm",
             "ميل": "mi", "بوصة": "in", "قدم": "ft", "يارد": "yd",
             "كجم": "kg", "كيلو": "kg", "كيلوجرام": "kg", "جرام": "g", "جم": "g", "طن": "ton",
             "رطل": "lb", "أونصة": "oz", "اونصة": "oz",
             "ميجا": "mb", "جيجا": "gb", "جيجابايت": "gb", "ميجابايت": "mb", "كيلوبايت": "kb", "تيرا": "tb"}


def convert_unit(text):
    t = text.strip().lower()
    for ar, en in _AR_UNITS.items():
        t = t.replace(ar, " " + en + " ")
    m = re.match(r"^\s*(-?[\d.]+)\s*([a-z]+)\s*(?:to|في|الى|إلى|->|>)\s*([a-z]+)\s*$", t)
    if not m:
        raise ToolError("الصيغة: 10 km to mi (أو ١٠ كم الى ميل)")
    val, a, b = float(m.group(1)), m.group(2), m.group(3)
    if {a, b} <= {"c", "f", "k"} and a != b:
        c = val if a == "c" else (val - 32) * 5 / 9 if a == "f" else val - 273.15
        out = c if b == "c" else c * 9 / 5 + 32 if b == "f" else c + 273.15
        return "%.2f %s = %.2f %s" % (val, a.upper(), out, b.upper())
    for kind, table in _UNITS.items():
        if a in table and b in table:
            return "%.4g %s = %.4g %s" % (val, a, val * table[a] / table[b], b)
    raise ToolError("مش عارف أحوّل من %s لـ %s" % (a, b))


_DIACRITICS = re.compile("[\u0610-\u061a\u064b-\u065f\u0670\u06d6-\u06ed\u0640]")


def clean_arabic(text):
    t = _DIACRITICS.sub("", text)
    t = re.sub("[إأآ]", "ا", t).replace("ى", "ي").replace("ؤ", "و").replace("ئ", "ي").replace("ة", "ه")
    t = re.sub(r"\s+", " ", t).strip()
    words = [w for w in t.split() if w]
    return ("النص النظيف:\n%s\n\nعدد الكلمات: %d\nعدد الحروف: %d" % (t, len(words), len(t)))


def extract_links(text):
    urls = re.findall(r"(?:https?://|www\.)[^\s<>\"']+", text or "")
    return urls


def password_gen(length=16, digits_only=False):
    import secrets
    import string
    if digits_only:
        return "".join(secrets.choice(string.digits) for _ in range(max(4, min(64, length))))
    length = max(8, min(64, length))
    alphabet = string.ascii_letters + string.digits + "!@#$%^&*-_=+?"
    while True:
        pw = "".join(secrets.choice(alphabet) for _ in range(length))
        if (any(c.islower() for c in pw) and any(c.isupper() for c in pw)
                and any(c.isdigit() for c in pw) and any(not c.isalnum() for c in pw)):
            return pw
