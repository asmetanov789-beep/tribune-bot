"""Джерела: RSS, публічні Telegram-канали (t.me/s/...), Steam, навчальні матеріали."""
import html
import json
import math
import random
import re
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from urllib.parse import urljoin

import feedparser
import requests
import trafilatura
from bs4 import BeautifulSoup

UA = {"User-Agent": "Mozilla/5.0 (compatible; ChannelNewsBot/3.0)"}
STEAM = "https://store.steampowered.com"


def get(url, timeout=20, **kw):
    r = requests.get(url, headers=UA, timeout=timeout, **kw)
    r.raise_for_status()
    return r


def plain(text):
    text = re.sub(r"<br\s*/?>|</p>|</li>", "\n", text or "", flags=re.I)
    return html.unescape(re.sub(r"<[^>]+>", " ", text)).replace("\xa0", " ").strip()


# ---------- RSS ----------

def fetch_rss(src):
    items = []
    for e in feedparser.parse(get(src["rss"]).content).entries:
        stamp = e.get("published_parsed") or e.get("updated_parsed")
        if not stamp or not e.get("link") or not e.get("title"):
            continue
        if src.get("match", "") not in e.link:
            continue
        raw = " ".join([e.get("summary", "")] + [c.get("value", "") for c in e.get("content", [])])
        media = []
        for m in e.get("media_content", []) + e.get("enclosures", []) + e.get("media_thumbnail", []):
            url, kind = m.get("url") or m.get("href"), f"{m.get('type', '')} {m.get('medium', '')}"
            if url and url.startswith("http"):
                video = "video" in kind or url.split("?")[0].endswith(".mp4")
                media.append({"type": "video" if video else "photo", "url": url})
        inline = re.search(r'<img[^>]+src="(https?://[^"]+)"', raw)
        if inline and not media:
            media.append({"type": "photo", "url": html.unescape(inline.group(1))})
        items.append({
            "title": plain(e.title), "link": e.link, "text": plain(raw)[:9000],
            "date": datetime(*stamp[:6], tzinfo=timezone.utc), "media": media,
            "source": src["name"], "trust": src.get("trust", "media"), "kind": "rss",
        })
    return items


# ---------- Telegram ----------

def tg_messages(src):
    """Останні пости каналу. Одна сторінка це до 20 постів, pages: 2 читає вдвічі глибше."""
    found, before = [], ""
    for _ in range(src.get("pages", 1)):
        r = get(f"https://t.me/s/{src['tg']}{before}", allow_redirects=False)
        page = BeautifulSoup(r.content, "lxml").select(".tgme_widget_message[data-post]")
        if not page:
            break
        found = page + found
        before = f"?before={page[0]['data-post'].rsplit('/', 1)[1]}"
    return found


def fetch_tg(src):
    items = []
    for msg in tg_messages(src):
        body = msg.select_one(".tgme_widget_message_text:not(.js-message_reply_text)")
        stamp = msg.select_one("a.tgme_widget_message_date time[datetime]")
        if not body or not stamp:
            continue
        for br in body.find_all("br"):
            br.replace_with("\n")
        text = re.sub(r"[ \t]+", " ", body.get_text()).strip()
        # короткі й відфільтровані пости каналів тривог лишаємо лише як довідку, чи триває загроза
        minor = len(text) < 40 or bool(src.get("skip") and re.search(src["skip"], text, re.I))
        if minor and not src.get("alert"):
            continue
        media = []
        for v in msg.select("video[src]"):
            media.append({"type": "video", "url": v["src"]})
        for p in msg.select(".tgme_widget_message_photo_wrap"):
            m = re.search(r"url\('([^']+)'\)", p.get("style", ""))
            if m:
                media.append({"type": "photo", "url": m.group(1)})
        media = list({m["url"].split("?")[0]: m for m in media}.values())  # сторінка повторює файли
        first = text.split("\n")[0]
        items.append({
            "title": (first if len(first) > 40 else text.replace("\n", " "))[:220],
            "link": f"https://t.me/{msg['data-post']}", "text": text[:6000],
            "date": datetime.fromisoformat(stamp["datetime"]).astimezone(timezone.utc),
            "media": media, "source": src["name"], "trust": src.get("trust", "media"), "kind": "tg",
            "alert": src.get("alert", False), "minor": minor, "scene": src.get("scene", False),
        })
    return items


# ---------- Steam ----------

def fetch_steam_deals(src):
    data = get(f"{STEAM}/api/featuredcategories?cc=ua&l=ukrainian").json()
    items = []
    for g in data.get("specials", {}).get("items", []):
        if g.get("discount_percent", 0) < src.get("min_discount", 50) or g.get("currency") != "UAH":
            continue
        items.append({
            "title": f"Знижка {g['discount_percent']}% у Steam: {g['name']} за {g['final_price'] // 100} грн",
            "link": f"steam-deal:{g['id']}:{g.get('discount_expiration', 0)}", "text": "",
            "date": datetime.now(timezone.utc), "media": [], "appid": g["id"],
            "until": g.get("discount_expiration"),
            "source": "Steam", "trust": "official", "kind": "deal",
        })
    return items


def steam_app(appid):
    data = get(f"{STEAM}/api/appdetails?appids={appid}&cc=ua&l=ukrainian").json()[str(appid)]
    return data["data"] if data.get("success") else None


def steam_find(name):
    """Знаходить гру в Steam за назвою. Повертає None, якщо впевненого збігу немає."""
    r = get(f"{STEAM}/api/storesearch/", params={"term": name, "cc": "ua", "l": "english"}).json()
    def norm(s):
        return re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()
    best = max(r.get("items", []), default=None,
               key=lambda i: SequenceMatcher(None, norm(name), norm(i["name"])).ratio())
    if best and SequenceMatcher(None, norm(name), norm(best["name"])).ratio() >= 0.85:
        return best["id"]
    return None


def steam_adult(app):
    # 3 = лише для дорослих, 4 = часта оголеність: для них беремо тільки обкладинку
    return bool({3, 4} & set(app.get("content_descriptors", {}).get("ids", [])))


def steam_text(app):
    price = app.get("price_overview")
    if app.get("is_free"):
        cost = "безкоштовно"
    elif price:
        cost = f"{price['final'] // 100} грн"
        if price["discount_percent"]:
            cost += f" (знижка {price['discount_percent']}%, звичайна ціна {price['initial'] // 100} грн)"
    else:
        cost = "ціна не вказана"
    langs = plain(app.get("supported_languages", ""))
    return (f"Назва: {app['name']}\nЦіна: {cost}\n"
            f"Жанри: {', '.join(g['description'] for g in app.get('genres', []))}\n"
            f"Дата виходу: {app.get('release_date', {}).get('date', '')}\n"
            f"Українська мова: {'є' if re.search('україн|ukrain', langs, re.I) else 'немає'}\n"
            f"Опис: {plain(app.get('short_description', ''))}")


def steam_media(app, trailer=True):
    adult = steam_adult(app)
    media = []
    if trailer and not adult:
        for m in app.get("movies", [])[:1]:
            if m.get("hls_h264"):
                media.append({"type": "video", "url": m["hls_h264"]})
    shots = [] if adult else [s["path_full"] for s in app.get("screenshots", [])[:3]]
    return media + [{"type": "photo", "url": u} for u in shots or [app.get("header_image")] if u]


def steam_genre(tag, skip, want=14):
    """Популярні ігри жанру з високими оцінками гравців."""
    page = get(f"{STEAM}/search/results/", params={
        "query": "", "start": 0, "count": 100, "tags": tag, "category1": 998,
        "filter": "topsellers", "infinite": 1, "cc": "ua", "l": "english"}).json()
    good = []
    for row in BeautifulSoup(page["results_html"], "lxml").select("a[data-ds-appid]"):
        tip = row.select_one(".search_review_summary")
        m = re.search(r"(\d+)% of the ([\d,]+)", tip.get("data-tooltip-html", "") if tip else "")
        appid = row["data-ds-appid"].split(",")[0]
        if m and int(m[1]) >= 85 and int(m[2].replace(",", "")) >= 1000 and appid not in skip:
            good.append((appid, int(m[1])))
    random.shuffle(good)
    apps = []
    for appid, score in good[:want]:
        try:
            app = steam_app(appid)
        except (requests.RequestException, KeyError, TypeError, ValueError):
            continue
        if app and app.get("type") == "game":
            app["review_score"] = score
            apps.append(app)
    return apps


# ---------- навчальні матеріали ----------

def lesson_links(base):
    if "sitemap" in base:
        return [u for u in re.findall(r"<loc>(.*?)</loc>", get(base["sitemap"]).text)
                if base["match"] in u]
    first = get(base["page"]).text
    last = max([1] + [int(n) for n in re.findall(r"/page/(\d+)", first)])
    pages = [first] + [get(f"{base['page']}/page/{n}").text for n in range(2, min(last, 8) + 1)]
    return sorted({u for p in pages for u in re.findall(re.escape(base["match"]) + r"[\w-]+", p)})


def find_lesson(base, used):
    links = [u for u in lesson_links(base) if u not in used]
    random.shuffle(links)
    for link in links[:12]:
        item = {"title": "", "link": link, "text": "", "media": [], "source": base["name"],
                "trust": "official", "kind": "lesson", "date": datetime.now(timezone.utc)}
        open_article(item)
        if len(item["text"]) >= 1500:
            return item
    return None


# ---------- стаття повністю ----------

def open_article(item):
    """Дочитує статтю: повний текст, головне фото, відеофайли, трейлер YouTube."""
    if item["kind"] in ("tg", "deal") or item.get("opened"):
        return
    item["opened"] = True
    try:
        r = get(item["link"])
    except requests.RequestException as e:
        print(f"  ! стаття не відкрилась ({type(e).__name__}), беру опис з RSS")
        return
    text = trafilatura.extract(r.content) or ""
    if len(text) > len(item["text"]):
        item["text"] = text[:9000]
    meta = trafilatura.extract_metadata(r.content)
    if meta and not item["title"]:
        item["title"] = meta.title or ""
    page = r.text.replace("\\/", "/")
    videos = re.findall(r'https?://[^"\'\s<>\\]+?\.mp4(?:\?[^"\'\s<>\\]*)?', page)
    found = [{"type": "video", "url": html.unescape(u)} for u in dict.fromkeys(videos)][:1]
    if meta and meta.image:
        found.append({"type": "photo", "url": urljoin(r.url, meta.image)})
    known = {m["url"] for m in found}
    item["media"] = found + [m for m in item["media"] if m["url"] not in known
                             and not (m["type"] == "photo" and meta and meta.image)]
    yt = re.search(r"youtube(?:-nocookie)?\.com/embed/([\w-]{11})", page)
    if yt:
        item["youtube"] = f"https://youtu.be/{yt.group(1)}"


# ---------- усе разом ----------

def src_key(src):
    return json.dumps(src, sort_keys=True, ensure_ascii=False)


def fetch(src):
    if "rss" in src:
        return fetch_rss(src)
    if "tg" in src:
        return fetch_tg(src)
    return fetch_steam_deals(src)


def collect_all(channels):
    """Кожне джерело читається один раз, навіть якщо потрібне кільком каналам."""
    unique = {src_key(s): s for ch in channels for s in ch["sources"]}

    def safe(src):
        try:
            return fetch(src), None
        except Exception as e:  # одне зламане джерело не зупиняє бота
            return [], f"{type(e).__name__}: {str(e)[:120]}"
    with ThreadPoolExecutor(16) as ex:
        results = dict(zip(unique, ex.map(safe, unique.values())))
    return results


def channel_items(channel, fetched, now):
    fresh_after = now - timedelta(hours=channel.get("max_age_hours", 8))
    found = {}
    for src in channel["sources"]:
        items = [i for i in fetched[src_key(src)][0]
                 if fresh_after <= i["date"] <= now + timedelta(minutes=10) and not i.get("minor")]
        for it in sorted(items, key=lambda x: x["date"], reverse=True)[:src.get("limit", 40)]:
            found.setdefault(it["link"], it)
    return sorted(found.values(), key=lambda x: x["date"], reverse=True)


COMMON = {"для", "про", "під", "над", "від", "або", "але", "який", "яка", "які", "може", "буде", "було",
          "росі", "укра", "після", "післ", "через", "чере", "його", "проти", "прот", "the", "and", "for", "with"}


def has_video(item):
    return any(m["type"] == "video" for m in item["media"])


def stems(text):
    return {w[:4] for w in re.findall(r"[^\W\d_]{3,}|\d{2,}", text.lower())} - COMMON


SAME_LETTERS = str.maketrans("іїєґыэё", "ииегиее")  # щоб «Іран» і «Иран» збігалися


def similar(about, date, everything, skip=(), hours=10, top=8, video=True):
    """Пости (video: лише ті, що з відео), схожі на цю новину. Ширше за related: дивиться і в текст, і в російськомовні джерела.

    Рідкісні слова («GBU», назва міста) важать більше за часті («удар», «США»).
    Остаточно, чи це та сама подія, вирішує ШІ.
    """
    def words(text):
        return stems(text.lower().translate(SAME_LETTERS))
    bags = [(o, words(f"{o['title']} {o['text'][:600]}")) for o in everything]
    often = Counter(w for _, bag in bags for w in bag)
    weight = {w: math.log((len(bags) + 1) / (1 + often[w])) for w in words(about)}
    total, out = sum(weight.values()) or 1, []
    for o, bag in bags:
        if video and not has_video(o) or o["link"] in skip or abs((o["date"] - date).total_seconds()) > hours * 3600:
            continue
        common = weight.keys() & bag
        score = sum(weight[w] for w in common) / total
        if len(common) >= 2 and score >= 0.2:
            out.append((score, o))
    found = {o["link"]: o for _, o in sorted(out, key=lambda x: -x[0])}
    return list(found.values())[:top]


def coverage(items, everything, hours=8):
    """Скільки різних джерел пишуть про ту саму подію. Записує в кожну новину coverage і склеює копії.

    Рідкісні слова («імпічмент», «Багдад») важать більше за часті («США», «удар»).
    Однаковий текст у кількох каналах (репост) рахується як одне джерело.
    Повертає новини по одній на подію в тому ж порядку, решта копій лежить у copies.
    """
    def words(item):
        return frozenset(stems(item["title"].lower().translate(SAME_LETTERS)))
    unique = {o["link"]: o for o in everything}.values()
    bags = [(o, words(o)) for o in unique]
    often = Counter(w for _, bag in bags for w in bag)
    weight = {w: math.log((len(bags) + 1) / (1 + n)) for w, n in often.items()}

    def size(bag):
        return sum(weight.get(w, 0) for w in bag)

    def alike(one, two):
        common = one & two
        return 2 * size(common) / (size(one) + size(two) or 1) if len(common) >= 2 else 0

    for it in items:
        mine = words(it)
        names, texts = {it["source"].removesuffix(" TG")}, {mine}
        for o, bag in bags:
            name = o["source"].removesuffix(" TG")
            if name in names or bag in texts or abs((o["date"] - it["date"]).total_seconds()) > hours * 3600:
                continue
            if alike(mine, bag) >= 0.3:
                names.add(name)
                texts.add(bag)
        it["coverage"] = len(names)
    events = []
    for it in items:  # склеюємо обережніше, ніж рахуємо: різні події не мають злитися
        mine = words(it)
        twin = next((e for e, bag in events if alike(mine, bag) >= 0.4), None)
        if twin:
            twin["copies"].append(it["link"])
            twin["coverage"] = max(twin["coverage"], it["coverage"])
        else:
            it["copies"] = []
            events.append((it, mine))
    return [e for e, _ in events]


def related(item, everything, hours=8):
    """Та сама подія в інших джерелах: для перевірки й додаткових деталей."""
    mine, out = stems(item["title"]), []
    for other in everything:
        if other["source"] == item["source"] or other["link"] == item["link"]:
            continue
        if abs((other["date"] - item["date"]).total_seconds()) > hours * 3600:
            continue
        theirs = stems(other["title"])
        common = len(mine & theirs)
        if common >= 3 and common / max(1, min(len(mine), len(theirs))) >= 0.4:
            out.append((common, other))
    best, names = [], set()
    for _, o in sorted(out, key=lambda x: -x[0] - has_video(x[1])):  # джерело з відео трохи вище
        if o["source"] not in names:
            names.add(o["source"])
            best.append(o)
    return best[:6]
