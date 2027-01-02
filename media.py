"""Фото й відео: завантаження, стиснення під ліміт Telegram, аркуш для перевірки ШІ.

Бот нічого не малює: фото лише перезберігається у JPEG, відео лише стискається.
"""
import io
import os
import re
import subprocess
import time
from pathlib import Path

import imageio_ffmpeg
import requests
from PIL import Image, ImageDraw, ImageOps

from sources import UA, get

FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()
MAX_VIDEO = 45 * 1024 * 1024      # Telegram приймає від ботів до 50 МБ
MAX_DOWNLOAD = 250 * 1024 * 1024
MAX_SECONDS = 300


def ffmpeg(*args, timeout=240):
    return subprocess.run([FFMPEG, "-hide_banner", "-nostdin", "-y", *map(str, args)],
                          capture_output=True, text=True, encoding="utf-8", errors="replace",
                          timeout=timeout)


def load_photo(url, path):
    img = Image.open(io.BytesIO(get(url, timeout=30).content))
    img = ImageOps.exif_transpose(img)
    if img.mode in ("RGBA", "LA", "P"):
        img = img.convert("RGBA")
        flat = Image.new("RGB", img.size, "white")
        flat.paste(img, mask=img.getchannel("A"))
        img = flat
    img = img.convert("RGB")
    if min(img.size) < 200 or max(img.size) < 400:
        raise ValueError("фото замале")
    if max(img.size) / min(img.size) > 4:
        raise ValueError("фото надто вузьке")
    img.thumbnail((2000, 2000))
    img.save(path, "JPEG", quality=92)
    return {"type": "photo", "path": path, "url": url}


def video_info(source):
    log = ffmpeg("-i", source, timeout=60).stderr
    dur = re.search(r"Duration: (\d+):(\d+):([\d.]+)", log)
    sizes = [(int(w), int(h)) for w, h in re.findall(r"Video: .*?, (\d{2,5})x(\d{2,5})", log)]
    if not dur or not sizes:
        raise ValueError("відео не читається")
    return {"seconds": int(dur[1]) * 3600 + int(dur[2]) * 60 + float(dur[3]), "sizes": sizes,
            "h264": "Video: h264" in log, "audio": "Audio:" in log}


def download(url, path):
    size, stop = 0, time.time() + 120
    with requests.get(url, headers=UA, timeout=30, stream=True) as r:
        r.raise_for_status()
        with open(path, "wb") as f:
            for chunk in r.iter_content(1 << 18):
                size += len(chunk)
                if size > MAX_DOWNLOAD or time.time() > stop:
                    raise ValueError("відео завелике")
                f.write(chunk)


def hls_streams(url):
    """Посилання на відео до 720p та на звук із майстер-плейлиста."""
    from urllib.parse import urljoin
    lines = get(url).text.splitlines()
    options = []
    for i, line in enumerate(lines):
        if line.startswith("#EXT-X-STREAM-INF"):
            h = re.search(r"RESOLUTION=\d+x(\d+)", line)
            if h and i + 1 < len(lines):
                options.append((int(h[1]), urljoin(url, lines[i + 1].strip())))
    if not options:
        return [url]
    small = [o for o in options if o[0] <= 720]
    video = max(small)[1] if small else min(options)[1]
    audio = re.search(r'#EXT-X-MEDIA:TYPE=AUDIO[^\n]*URI="([^"]+)"', "\n".join(lines))
    return [video] + ([urljoin(url, audio[1])] if audio else [])


def load_video(url, path):
    raw = path.with_suffix(".src.mp4")
    try:
        if ".m3u8" in url:
            inputs = [a for u in hls_streams(url) for a in ("-i", u)]
            p = ffmpeg("-t", MAX_SECONDS, *inputs, "-c", "copy", "-movflags", "+faststart", raw)
            if p.returncode:
                raise ValueError("трейлер не завантажився")
        else:
            download(url, raw)
        info = video_info(raw)
        if not 2 <= info["seconds"] <= MAX_SECONDS:
            raise ValueError("невідповідна тривалість")
        if info["h264"] and raw.stat().st_size <= MAX_VIDEO:
            p = ffmpeg("-i", raw, "-c", "copy", "-movflags", "+faststart", path)
        else:
            rate = min(3500, int(MAX_VIDEO * 8 / 1000 / info["seconds"] * 0.92) - 128)
            if rate < 250:
                raise ValueError("відео задовге для ліміту")
            p = ffmpeg("-i", raw, "-vf", "scale='min(1280,iw)':'min(1280,ih)':"
                       "force_original_aspect_ratio=decrease:force_divisible_by=2",
                       "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
                       "-b:v", f"{rate}k", "-maxrate", f"{rate}k", "-bufsize", f"{rate * 2}k",
                       "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", path)
        if p.returncode or path.stat().st_size > 49 * 1024 * 1024:
            raise ValueError("не вдалося стиснути відео")
    finally:
        raw.unlink(missing_ok=True)
    info = video_info(path)
    w, h = info["sizes"][0]
    return {"type": "video", "path": path, "url": url, "seconds": info["seconds"], "w": w, "h": h}


def fingerprint(path):
    """Відбиток відео: по одному числу на кожну секунду. Не залежить від адреси файлу, стиснення й розміру."""
    raw = subprocess.run([FFMPEG, "-hide_banner", "-nostdin", "-i", str(path), "-vf",
                          "fps=1,scale=9:8:flags=area,format=gray", "-frames:v", "60", "-f", "rawvideo", "-"],
                         capture_output=True, timeout=120).stdout
    out = []
    for i in range(0, len(raw) - 71, 72):
        f = raw[i:i + 72]
        if max(f) - min(f) < 24:  # чорний чи однотонний кадр є в будь-якому відео
            continue
        bits = 0
        for y in range(8):
            for x in range(8):
                bits = bits << 1 | (f[y * 9 + x] > f[y * 9 + x + 1])
        out.append(f"{bits:016x}")
    return out


def same_video(a, b):
    """Те саме відео, навіть якщо його обрізали або на ньому інший логотип."""
    if not a or not b:
        return False
    a, b = sorted(([int(x, 16) for x in v] for v in (a, b)), key=len)
    return sum(any((x ^ y).bit_count() <= 9 for y in b) for x in a) / len(a) >= 0.5


def drop_repeats(files, prints):
    """Прибирає відео, які вже були в каналі або повторюються серед знайдених."""
    out, seen = [], list(prints)
    for f in files:
        if f["type"] == "video":
            f["print"] = fingerprint(f["path"])
            if any(same_video(f["print"], p) for p in seen):
                print("  відео вже було, не беру")
                continue
            seen.append(f["print"])
        out.append(f)
    return out


def gather(candidates, folder, used, limit=8, max_videos=4):
    """Завантажує те, що вийде, із запасом: частину відкине перевірка. Відео йдуть першими."""
    folder.mkdir(parents=True, exist_ok=True)
    out, videos = [], 0
    ordered = sorted(candidates, key=lambda m: m["type"] != "video")
    for n, m in enumerate(ordered):
        if len(out) >= limit or m["url"].split("?")[0] in used:
            continue
        if m["type"] == "video" and videos >= max_videos:
            continue
        try:
            if m["type"] == "video":
                got = load_video(m["url"], folder / f"{n}.mp4")
            else:
                got = load_photo(m["url"], folder / f"{n}.jpg")
        except Exception as e:  # поганий файл пропускаємо, пост вийде з іншими
            print(f"  ! {m['type']}: {type(e).__name__}: {str(e)[:80]}")
            continue
        videos += m["type"] == "video"
        out.append(got)
    return out


def fit(files, limit=5, max_videos=2):
    """Що з перевіреного піде в пост: спершу відео, загальний обсяг до 48 МБ."""
    out, total = [], 0
    for f in sorted(files, key=lambda f: f["type"] != "video"):
        size = os.path.getsize(f["path"])
        if len(out) >= limit or total + size > 48 * 1024 * 1024 \
                or f["type"] == "video" and sum(o["type"] == "video" for o in out) >= max_videos:
            continue
        total += size
        out.append(f)
    return out


def contact_sheet(files, path):
    """Аркуш мініатюр із номерами. Його бачить лише ШІ під час перевірки, у канал він не йде."""
    cell, rows, photos = 420, [], []      # рядок: [(номер або None, кадр), ...]
    for n, f in enumerate(files):
        if f["type"] == "photo":
            photos.append((n, Image.open(f["path"])))
            continue
        frames = []
        for part in (0.15, 0.5, 0.85):
            shot = Path(f["path"]).with_suffix(f".{int(part * 100)}.jpg")
            ffmpeg("-ss", f["seconds"] * part, "-i", f["path"], "-frames:v", 1, shot)
            if shot.exists():
                frames.append(Image.open(shot).convert("RGB"))
                shot.unlink()
        if frames:
            rows.append([(n if i == 0 else None, im) for i, im in enumerate(frames)])
    rows += [photos[i:i + 3] for i in range(0, len(photos), 3)]
    # рядок заввишки з найвищий кадр: менший аркуш ШІ бачить чіткіше, а з ним і водяні знаки
    rows = [[(n, ImageOps.contain(im, (cell - 8, cell - 8))) for n, im in row] for row in rows]
    heights = [max(im.height for _, im in row) + 8 for row in rows]
    sheet = Image.new("RGB", (cell * 3, sum(heights)), "gray")
    draw, y = ImageDraw.Draw(sheet), 0
    for row, height in zip(rows, heights):
        for x, (n, im) in enumerate(row):
            sheet.paste(im, (x * cell + 4, y + 4))
            if n is not None:
                draw.rectangle((x * cell, y, x * cell + 54, y + 44), fill="red")
                draw.text((x * cell + 14, y + 4), str(n), fill="white", font_size=32)
        y += height
    sheet.save(path, "JPEG", quality=90)


def closeup(video, path):
    """Шість великих кадрів одного відео: на них ШІ бачить субтитри й підписи, непомітні на спільному аркуші."""
    frames = []
    for n in range(6):
        shot = Path(path).with_suffix(f".{n}.jpg")
        ffmpeg("-ss", video["seconds"] * (n + 0.5) / 6, "-i", video["path"], "-frames:v", 1, shot)
        if shot.exists():
            with Image.open(shot) as im:
                frames.append(im.convert("RGB"))
            shot.unlink()
    if not frames:
        raise ValueError("з відео не вийшло взяти кадри")
    wide = frames[0].width > frames[0].height
    cols, cell = (2, 780) if wide else (3, 520)
    frames = [ImageOps.contain(im, (cell - 8, cell - 8 if wide else 760)) for im in frames]
    height = max(im.height for im in frames) + 8
    sheet = Image.new("RGB", (cell * cols, height * -(-len(frames) // cols)), "gray")
    for i, im in enumerate(frames):
        sheet.paste(im, (i % cols * cell + 4, i // cols * height + 4))
    sheet.save(path, "JPEG", quality=90)


# ---------- запасні фото, коли в новині їх немає ----------

def search_commons(query):
    r = get("https://commons.wikimedia.org/w/api.php", params={
        "action": "query", "format": "json", "generator": "search",
        "gsrsearch": f"filetype:bitmap {query}", "gsrnamespace": 6, "gsrlimit": 10,
        "prop": "imageinfo", "iiprop": "url|size|mime", "iiurlwidth": 1280})
    pages = r.json().get("query", {}).get("pages", {}).values()
    out = []
    for p in sorted(pages, key=lambda x: x.get("index", 0)):
        info = (p.get("imageinfo") or [{}])[0]
        if info.get("mime") == "image/jpeg" and info.get("width", 0) >= 1000 \
                and 1.1 <= info["width"] / info["height"] <= 2.2:
            out.append({"type": "photo", "url": info.get("thumburl") or info["url"]})
    return out[:3]


def search_pexels(query):
    key = os.environ.get("PEXELS_API_KEY")
    if not key:
        return []
    r = requests.get("https://api.pexels.com/v1/search", headers={"Authorization": key}, timeout=20,
                     params={"query": query, "orientation": "landscape", "per_page": 3})
    r.raise_for_status()
    return [{"type": "photo", "url": p["src"]["large2x"]} for p in r.json()["photos"]]


def stock(query, exact=False):
    """exact: потрібна саме ця річ (зброя, техніка), тому лише Вікісховище і без випадкових збігів."""
    if exact:
        words = query.split()
        for n in range(len(words), 0, -1):  # «GBU-43 MOAB bomb» не знайде нічого, «GBU-43 MOAB» знайде
            found = search_commons(" ".join(words[:n]))
            if found:
                return found
        return []
    for search in (search_commons, search_pexels):
        try:
            found = search(query)
            if found:
                return found
        except Exception as e:
            print(f"  ! {search.__name__}: {type(e).__name__}")
    return []
