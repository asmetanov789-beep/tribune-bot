"""Бот мережі Tribune: новини, фронт, фінанси, ігри.

  python bot.py --check               які джерела працюють (ключі не потрібні)
  python bot.py --preview             підготувати по одному посту в папку out/, нічого не публікуючи
  python bot.py --now                 опублікувати по одному посту зараз
  python bot.py                       звичайний запуск за розкладом
  --channel front                     лише один канал
  --state state-ukraine.json          окремий файл стану (для каналу з separate: true)
"""
import argparse
import html
import json
import os
import re
import shutil
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
import yaml

import ai as editor
import media
import sources

BASE = Path(__file__).resolve().parent
STATE_FILE = BASE / "state.json"
OUT_DIR = BASE / "out"
TOP, URGENT, GOOD, FINE = 10, 9, 8, 6     # пороги оцінки: найголовніше / терміново / понад норму / звичайний пост
THREAT = re.compile(r"загроз|стратег\w+ ав[иі]а|ту-?(?:95|160|22)|м[иі]г-?31|бал+[иі]ст|ракетн\w+ удар", re.I)
FOLLOW_HOURS = 5                 # стільки годин після публікації чекаємо на відео до поста
TIME_BUDGET = 15 * 60            # після цього нові пости не починаємо, щоб встигнути зберегти стан


# ---------- стан ----------

def read_state(path):
    state = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    if state.get("version") != 3:
        state = {"version": 3, "channels": {}, "published": []}
    return state


def load_state(channels):
    state = read_state(STATE_FILE)
    main_file = BASE / "state.json"
    if not STATE_FILE.exists() and STATE_FILE != main_file:  # перший окремий запуск: беремо пам'ять зі спільного файлу
        old = read_state(main_file)["channels"]
        state["channels"] = {c["id"]: old[c["id"]] for c in channels if c["id"] in old}
    return state


def other_published():
    """Що вийшло в каналах, які працюють окремим процесом і мають свій файл стану."""
    return [p for f in sorted(BASE.glob("state*.json")) if f != STATE_FILE for p in read_state(f)["published"]]


def save_state(state):
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(STATE_FILE)


def channel_state(state, channel, local, now):
    st = state["channels"].setdefault(channel["id"], {})
    for key, empty in (("scores", {}), ("media", []), ("lessons", []), ("games", [])):
        st.setdefault(key, empty)
    if st.get("day") != local.date().isoformat():
        st.update(day=local.date().isoformat(), count=0, deals=0, live=0, flash=0)
    old = (now - timedelta(hours=40)).timestamp()
    month = (now - timedelta(days=30)).timestamp()  # знижки тривають довго, їх пам'ятаємо довше
    st["scores"] = {k: v for k, v in st["scores"].items()
                    if v[1] > (month if k.startswith("steam-deal:") else old)}
    return st


# ---------- розклад ----------

def minutes(clock):
    h, m = clock.split(":")
    return int(h) * 60 + int(m)


def plan(channel, st, local, now):
    """Повертає мінімальну оцінку новини, з якою зараз можна публікувати, або None."""
    posts, count = channel["posts"], st["count"]
    urgent = URGENT if channel.get("breaking") and count < posts["surge"] else None
    if urgent and now.timestamp() - st.get("last", 0) < channel.get("urgent_gap_minutes", 0) * 60:
        urgent = TOP  # щойно був пост: перебити паузу може лише найголовніше
        hour = [t for t in st.get("breaks", []) if t > now.timestamp() - 3600]
        if len(hour) >= channel.get("top_per_hour", 99):
            urgent = None  # запобіжник від спаму, якщо ШІ вважає найголовнішим усе підряд
    start, end = (minutes(c) for c in channel["hours"])
    clock = local.hour * 60 + local.minute
    if not start <= clock < end or count >= posts["max"]:
        return urgent
    if now.timestamp() - st.get("last", 0) < channel["gap_minutes"] * 60:
        return urgent
    step = (end - start) / posts["min"]
    due = min(posts["min"], int((clock - start) // step) + 1)
    return FINE if count < due else GOOD


# ---------- текст поста ----------

def rich(text):
    text = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", html.escape(text.strip(), quote=False))
    return text.replace("**", "")


def visible(markup):
    """Довжина так, як її рахує Telegram: без тегів, в одиницях UTF-16."""
    return len(html.unescape(re.sub(r"<[^>]+>", "", markup)).encode("utf-16-le")) // 2


def shorten(text, room):
    if len(text) <= room:
        return text
    cut = text[:room]
    end = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "))
    return cut[:end + 1] if end > 0 else cut.rsplit(" ", 1)[0] + "…"


def footer(channel):
    return f'<a href="https://t.me/{channel["chat"].lstrip("@")}">{html.escape(channel.get("footer") or channel["name"])}</a>'


def caption(channel, post, link=None, limit=1000):
    if post.get("flash"):  # найважливіше: один рядок без фото, відео й підпису
        return f"‼️ ‼️ {html.escape(post['flash'].strip().rstrip('.').upper(), quote=False)}"
    head = (f"{html.escape(post['emoji'].strip()[:8])} "
            f"<b>{html.escape(shorten(post['headline'].replace('**', '').rstrip('.'), 170), quote=False)}</b>").strip()
    paras = [rich(p) for p in post["paragraphs"] if p.strip()]
    quote = f"<blockquote>{html.escape(post['quote'].strip(' «»\"'), quote=False)}</blockquote>" \
        if post.get("quote", "").strip() else ""
    points = [rich(p.strip().lstrip("•▪️- ")) for p in post.get("summary") or [] if p.strip()]
    while True:
        if points:
            quote = "<blockquote>" + "\n".join(f"▪️ {p}" for p in points) + "</blockquote>"
        body = ""
        for p in paras:  # пункти списку йдуть щільно, абзаци через порожній рядок
            tight = p.startswith("• ") and body.rsplit("\n", 1)[-1].startswith("• ")
            body += ("\n" if tight else "\n\n" if body else "") + p
        text = "\n\n".join(x for x in (head, body, quote, link, footer(channel)) if x)
        if visible(text) <= limit:
            return text
        if len(points) > 3:  # не вмістилося: прибираємо найменш важливі пункти
            points.pop()
        elif quote:
            quote, points = "", []
        elif len(paras) > 1:
            paras.pop()
        else:
            paras = [rich(shorten(re.sub(r"<[^>]+>", "", html.unescape(paras[0])), 500))]
            limit = 10 ** 6


# ---------- Telegram ----------

class TelegramError(RuntimeError):
    pass


def telegram(method, data, files=None):
    token = os.environ["TELEGRAM_BOT_TOKEN"]
    for _ in range(3):
        opened = {k: open(p, "rb") for k, p in (files or {}).items()}
        try:
            r = requests.post(f"https://api.telegram.org/bot{token}/{method}", data=data,
                              files=opened, timeout=(15, 180))
        except requests.ReadTimeout:
            # файл уже передано, пост найімовірніше вийшов: повтор дав би дубль
            print("  ! Telegram довго не відповідає, вважаю пост опублікованим")
            return None
        except requests.RequestException as e:
            # у тексті помилки requests є адреса з токеном, тому в журнал іде лише тип
            raise RuntimeError(f"немає зв'язку з Telegram ({type(e).__name__})") from None
        finally:
            for f in opened.values():
                f.close()
        answer = r.json()
        if answer.get("ok"):
            return answer["result"]
        wait = answer.get("parameters", {}).get("retry_after")
        if not wait:
            break
        time.sleep(min(wait, 60) + 1)
    raise TelegramError(f"Telegram: {answer.get('description')}")


def describe(f, key):
    d = {"type": f["type"], "media": f"attach://{key}"}
    if f["type"] == "video":
        d.update(width=f["w"], height=f["h"], duration=int(f["seconds"]), supports_streaming=True)
    return d


def send(chat, text, files):
    base = {"chat_id": chat, "parse_mode": "HTML"}
    if not files:
        return telegram("sendMessage", {**base, "text": text,
                                        "link_preview_options": '{"is_disabled": true}'})
    if len(files) == 1:
        f = files[0]
        data = {**base, "caption": text}
        if f["type"] == "video":
            data.update(width=f["w"], height=f["h"], duration=int(f["seconds"]), supports_streaming="true")
        method = "sendVideo" if f["type"] == "video" else "sendPhoto"
        return telegram(method, data, {f["type"]: f["path"]})
    album = [describe(f, f"file{i}") for i, f in enumerate(files)]
    album[0].update(caption=text, parse_mode="HTML")
    return telegram("sendMediaGroup", {"chat_id": chat, "media": json.dumps(album, ensure_ascii=False)},
                    {f"file{i}": f["path"] for i, f in enumerate(files)})


def put_video(chat, message_id, video, text=None):
    """Міняє фото в уже опублікованому пості на відео. text потрібен, коли підпис саме на цьому фото."""
    new = describe(video, "file0")
    if text:
        new.update(caption=text, parse_mode="HTML")
    telegram("editMessageMedia", {"chat_id": chat, "message_id": message_id,
                                  "media": json.dumps(new, ensure_ascii=False)}, {"file0": video["path"]})


def send_safely(chat, text, files):
    """Якщо Telegram не прийняв відео чи альбом, пробує простіший варіант.

    Повертає відповідь Telegram і те, що справді вийшло."""
    photos = [f for f in files if f["type"] == "photo"]
    variants = [files] + ([photos] if photos and photos != files else []) + ([photos[:1]] if len(photos) > 1 else []) + [[]]
    for n, v in enumerate(variants):
        try:
            return send(chat, text, v), v
        except TelegramError as e:
            if n == len(variants) - 1 or not files:
                raise
            print(f"  ! {e}; пробую простіший варіант")


# ---------- робота каналу ----------

class Run:
    def __init__(self, ai, cfg, state, fetched, mode, folder):
        self.ai, self.cfg, self.state, self.fetched = ai, cfg, state, fetched
        self.mode, self.folder = mode, folder
        self.now = datetime.now(timezone.utc)
        self.local = self.now.astimezone(ZoneInfo(cfg["timezone"]))
        everything = [i for items, _ in fetched.values() for i in items]
        # scene: канали очевидців, звідти беремо лише відео, а не новини чи підтвердження
        self.scenes = [i for i in everything if i.get("scene") and not i.get("minor")]
        self.everything = [i for i in everything if not i.get("minor") and not i.get("scene")]
        fresh = self.now - timedelta(minutes=90)
        self.alerts = sorted({i["link"]: i for i in everything if i.get("alert") and i["date"] >= fresh}.values(),
                             key=lambda i: i["date"])[-15:]
        self.started, self.serial, self.previews = time.time(), 0, []
        old = (self.now - timedelta(hours=48)).timestamp()
        state["published"] = [p for p in state["published"] if p["ts"] > old]
        self.elsewhere = [p for p in other_published() if p["ts"] > old]

    def history(self):
        """Усе, що вийшло за дві доби в мережі каналів."""
        return sorted(self.elsewhere + self.state["published"], key=lambda p: p["ts"])

    def late(self):
        return time.time() - self.started > TIME_BUDGET

    # --- фото та відео ---

    def media_for(self, channel, st, post, candidates, limit=5):
        self.serial += 1
        folder = self.folder / str(self.serial)
        files = media.gather(candidates, folder, set(st["media"]), limit + 3)
        if channel.get("unique_video"):
            files = media.drop_repeats(files, self.known_videos(channel, st))
        if post.get("object_photo"):  # показати саму річ, про яку новина
            try:
                files += media.gather(media.stock(post["object_photo"], exact=True)[:2],
                                      folder / "object", set(st["media"]))
            except Exception as e:
                print(f"  ! фото предмета: {type(e).__name__}")
        good = media.fit(self.check(channel, post, files, folder), limit)
        if not good and post.get("photo_query"):
            files = media.gather(media.stock(post["photo_query"]), folder / "stock", set(st["media"]), 3)
            good = self.check(channel, post, files, folder)[:1]
        return good

    def known_videos(self, channel, st):
        """Відбитки відео, які вже були в каналі. Першого разу збирає їх із самого каналу."""
        if "prints" not in st:
            st["prints"] = []
            try:
                posts = sources.fetch_tg({"tg": channel["chat"].lstrip("@"), "name": channel["name"], "pages": 2})
                old = [m for p in posts for m in p["media"] if m["type"] == "video"]
                for f in media.gather(old, self.folder / "old", set(), 40, 40):
                    st["prints"].append(media.fingerprint(f["path"]))
                    Path(f["path"]).unlink(missing_ok=True)
            except Exception as e:
                print(f"  ! відео з каналу: {type(e).__name__}")
            print(f"  запам'ятав відео, які вже були в каналі: {len(st['prints'])}")
        return st["prints"]

    def videos_for(self, about, date, skip=(), official_only=False, words=()):
        """Відео цієї самої події з усіх джерел мережі. words: та сама подія іншими мовами."""
        pool = sources.similar(about, date, self.everything, skip)
        if self.scenes:
            for text in (about, *words):
                pool += sources.similar(text, date, self.scenes, skip, top=5)
            pool = list({o["link"]: o for o in pool}.values())[:20]
        if official_only:
            pool = [o for o in pool if o["trust"] != "osint"]
        if not pool:
            return [], []
        try:
            same = editor.same_videos(self.ai, about, pool)
        except Exception as e:  # без додаткового відео пост однаково вийде
            print(f"  ! пошук відео: {e}")
            return [], []
        return [m for o in same for m in [m for m in o["media"] if m["type"] == "video"][:2]], pool

    def add_videos(self, channel, st):
        """Відео часто з'являється пізніше за новину. Додає його у пости, які вийшли без відео."""
        since = self.now.timestamp() - FOLLOW_HOURS * 3600
        for p in self.state["published"]:
            f = p.get("follow")
            if not f or p["ch"] != channel["name"] or self.late():
                continue
            if p["ts"] < since:
                del p["follow"]  # більше не чекаємо
                continue
            when = datetime.fromtimestamp(p["ts"], timezone.utc)
            found, pool = self.videos_for(f["about"], when, set(f["seen"]), f["official_only"],
                                          f.get("words", ()))
            f["seen"] += [o["link"] for o in pool]  # кожен пост перевіряємо один раз
            if not found:
                continue
            post = {"headline": f["about"], "paragraphs": []}
            good = [x for x in self.media_for(channel, st, post, found) if x["type"] == "video"]
            if not good:
                continue
            try:
                put_video(channel["chat"], f["msg"], good[0], f["text"])
            except (TelegramError, RuntimeError) as e:
                print(f"  ! не вдалося додати відео: {e}")
                continue
            del p["follow"]
            st["media"] = (st["media"] + [good[0]["url"].split("?")[0]])[-300:]
            if good[0].get("print"):
                st["prints"] = (st["prints"] + [good[0]["print"]])[-150:]
            save_state(self.state)
            print(f"  додано відео до поста: {p['title'][:80]}")

    def check(self, channel, post, files, folder):
        if not files:
            return []
        try:
            media.contact_sheet(files, folder / "sheet.jpg")
            good = editor.check_media(self.ai, channel, post, files, folder / "sheet.jpg")
        except Exception as e:  # неперевірене фото не публікуємо
            print(f"  ! перевірка фото: {e}")
            return []
        if channel.get("steam_media"):  # в офіційних трейлерах ігор титри це норма
            return good
        out, videos = [], 0
        for f in good:
            if f["type"] == "video":
                if videos >= 2 or not self.clean(post, f, folder):  # більше двох відео в пост не йде
                    continue
                videos += 1
            out.append(f)
        return out

    def clean(self, post, video, folder):
        """Дивиться відео великим планом: чужі субтитри, підписи блогерів, інша тема."""
        try:
            media.closeup(video, folder / "closeup.jpg")
            why = editor.clean_video(self.ai, post, folder / "closeup.jpg")
        except Exception as e:  # неперевірене відео не публікуємо
            why = f"перевірка не вдалася: {e}"
        if why:
            print(f"  відео не беру, {why}")
        return not why

    # --- публікація ---

    def publish(self, channel, st, post, files, link=None, follow=None):
        text = caption(channel, post, link)
        kinds = ", ".join(f["type"] for f in files) or "без медіа"
        if self.mode == "preview":
            self.previews.append((channel, text, files))
            print(f"  [чернетка, {kinds}] {post['headline']}")
            return
        sent, files = send_safely(channel["chat"], text, files)
        kinds = ", ".join(f["type"] for f in files) or "без медіа"
        ts = self.now.timestamp()
        st["count"] += 1
        st["last"] = ts
        if channel.get("calm_emoji") and not post.get("flash"):
            st["emojis"] = (st.get("emojis", []) + [post["emoji"].strip()[:8]])[-4:]
        st["media"] = (st["media"] + [f["url"].split("?")[0] for f in files])[-300:]
        fresh = [f["print"] for f in files if f.get("print")]
        if fresh:
            st["prints"] = (st["prints"] + fresh)[-150:]
        self.state["published"].append(
            {"ch": channel["name"], "title": post.get("event") or post["headline"], "ts": ts})
        if follow and sent and not any(f["type"] == "video" for f in files):
            album = isinstance(sent, list)  # в альбомі міняємо останнє фото, підпис лишається на першому
            follow.update(msg=(sent[-1] if album else sent)["message_id"], text=None if album else text)
            self.state["published"][-1]["follow"] = follow
        save_state(self.state)
        print(f"  опубліковано ({kinds}): {post['headline']}")

    # --- новини ---

    def score_new(self, channel, st, items):
        new = [i for i in items if i["link"] not in st["scores"]][:90]
        if not new:
            return
        scores = editor.triage(self.ai, channel, new)
        for n, it in enumerate(new):
            st["scores"][it["link"]] = [scores.get(n, 0), self.now.timestamp()]
        print(f"  нових заголовків: {len(new)}, вартих уваги: {sum(s >= FINE for s in scores.values())}")

    def level(self, item, others):
        if item["trust"] == "official":
            return "official"
        return "several" if others else "single"

    def score(self, channel, st, item):
        """Оцінка новини. За відео +1, але терміновою (9-10) вона від цього не стає."""
        score = st["scores"].get(item["link"], [0])[0]
        if channel.get("prefer_video") and FINE <= score < GOOD and sources.has_video(item):
            score += 1
        return score

    def by_coverage(self, pool):
        """Про що пишуть усі, те важливіше: 3 джерела +1, 5 джерел +2, але терміновою новина від цього не стає."""
        pool = sorted(pool, key=lambda i: (i["score"], i["date"]), reverse=True)
        pool = sources.coverage(pool, self.everything)
        for i in pool:
            bonus = 2 if i["coverage"] >= 5 else 1 if i["coverage"] >= 3 else 0
            if i["score"] < GOOD:
                i["score"] = min(GOOD, i["score"] + bonus)
        return pool

    def news(self, channel, st, items, floor, limit):
        pool = [dict(i, score=self.score(channel, st, i)) for i in items]
        if channel.get("coverage"):
            pool = [i for i in pool if i["score"] >= 5]  # дрібниці не піднімаємо, навіть якщо про них пишуть усі
            pool = self.by_coverage(pool)
        # удень те, про що пишуть усі, виходить нарівні з терміновим: інакше термінове щоразу його випереджає
        start, end = (minutes(c) for c in channel["hours"])
        day = start <= self.local.hour * 60 + self.local.minute < end
        pool = [i for i in pool if i["score"] >= floor
                or floor == URGENT and day and i["score"] >= GOOD and i.get("coverage", 0) >= 5]
        if st["deals"] >= channel.get("deals_per_day", 0):
            pool = [i for i in pool if i["kind"] != "deal"]
        pool = sorted(pool, key=lambda i: (i["score"], i.get("coverage", 0), i["date"]), reverse=True)
        pool = pool[:40 if channel.get("coverage") else 20]
        if not pool:
            print("  вартих новин зараз немає")
            return 0
        picks, dups = editor.pick(self.ai, channel, pool, self.history())
        for d in dups:
            for link in [d["link"], *d.get("copies", [])]:
                st["scores"][link][0] = 0
        done = 0
        for item in picks[:4]:
            if done >= limit or self.late():
                break
            if self.one_news(channel, st, item):
                done += 1
        return done

    def one_news(self, channel, st, item):
        link, app = None, None
        if item["kind"] == "deal":
            app = sources.steam_app(item["appid"])
            if not app or not (app.get("price_overview") or {}).get("discount_percent"):
                st["scores"][item["link"]][0] = 0
                return False
            item["text"] = sources.steam_text(app)
            if item["until"]:
                end = datetime.fromtimestamp(item["until"], ZoneInfo(self.cfg["timezone"]))
                item["text"] += f"\nЗнижка діє до {end:%d.%m.%Y %H:%M} за Києвом"
        sources.open_article(item)
        others = sources.related(item, self.everything)
        post = {"ok": False, "reason": "замало тексту"}
        # лише із заголовка не пишемо: ШІ почне вигадувати
        known = len(item["text"]) + sum(len(o["text"]) for o in others)
        if known >= (50 if item["kind"] == "tg" else 150):
            alerts = self.alerts if THREAT.search(f"{item['title']} {item['text']}") else ()
            level, today = self.level(item, others), self.local.date().isoformat()
            # зведення пунктами: лише для великих новин, про які пишуть усі, і не частіше разу на день
            roundup = bool(channel.get("roundup") and st.get("roundup_day") != today
                           and item.get("score", 0) >= GOOD)
            if roundup:
                seen = {item["link"], *(o["link"] for o in others)}
                wide = others + sources.similar(item["title"], item["date"], self.everything, seen,
                                                top=10, video=False)
                roundup = len({o["source"] for o in wide} - {item["source"]}) >= 4
                others = wide if roundup else others
            age = (datetime.now(timezone.utc) - item["date"]).total_seconds() / 60
            # «Прямо зараз»: лише термінове, щойно і підтверджене, і не частіше за межу на день
            live = channel.get("live")
            live = bool(live and item.get("score", 0) >= URGENT and level != "single"
                        and age <= live["max_age_minutes"] and st.get("live", 0) < live["per_day"])
            flash = bool(channel.get("flash") and item.get("score", 0) >= TOP and level != "single"
                         and age <= channel["flash"]["max_age_minutes"]
                         and st.get("flash", 0) < channel["flash"]["per_day"])
            post = editor.write_post(self.ai, channel, item, others, level,
                                     self.history(), alerts, roundup, live, flash,
                                     st.get("emojis", ()) if channel.get("calm_emoji") else ())
            if not roundup:
                post["summary"] = []
            if channel.get("calm_emoji") and not post["threat"] and re.search("[❗‼❕]", post["emoji"]):
                post["emoji"] = "💥" if post["inside_ukraine_strike"] else "📰"
            post["live"] = bool(live and post.get("live") and not post["summary"])
            if not flash or post["live"] and st.get("form") == "flash":  # формати чергуються
                post["flash"] = ""
            if post.get("flash", "").strip():
                post["live"] = False
            # застаріле попередження шкідливе: люди вирішать, що загроза саме зараз
            if post["ok"] and post["threat"] and age > channel.get("threat_max_minutes", 90):
                post.update(ok=False, reason=f"загроза застаріла, минуло {age:.0f} хв")
        if not post["ok"]:
            score = st["scores"][item["link"]]
            waits = score[2] if len(score) > 2 else 0
            waiting = post["reason"].strip().lower().startswith("wait") and waits < channel.get("wait_checks", 4)
            # непідтверджене лишається в черзі ще на кілька перевірок (близько години), решту відкидаємо
            score[:] = [score[0], score[1], waits + 1] if waiting else [0, score[1]]
            print(f"  {'чекаю підтвердження' if waiting else 'пропуск'}: {item['title'][:80]} ({post['reason'][:80]})")
            return False

        if item.get("score", 0) >= TOP:
            hour = self.now.timestamp() - 3600
            st["breaks"] = [t for t in st.get("breaks", []) if t > hour] + [self.now.timestamp()]
        words = [w for w in post.get("video_words", []) if w.strip()][:4]
        if post.get("flash", "").strip():  # не чекаємо ні фото, ні відео
            post["event"] += " (вийшло одним рядком, пост із подробицями ще потрібен)"
            self.publish(channel, st, post, [])
            st.update(flash=st.get("flash", 0) + 1, form="flash")
            st["scores"][item["link"]][0] = 0
            return True

        candidates = list(item["media"])
        same = [others[n] for n in dict.fromkeys(post["same_event"]) if 0 <= n < len(others)]
        # кадри влучань в Україні беремо, лише коли про удар уже повідомили влада чи медіа
        unconfirmed = post["inside_ukraine_strike"] and all(i["trust"] == "osint" for i in [item, *same])
        if unconfirmed:
            candidates, same = [], []
        if post["inside_ukraine_strike"] or post["threat"]:
            post["photo_query"] = post["object_photo"] = ""  # архівне фото тут вводило б в оману
        follow = None
        if item["kind"] != "deal" and not post["threat"]:
            # шукаємо завжди: власне відео новини може бути з водяним знаком, а в іншого джерела чисте
            about = f"{post['headline']}. {post['event']}"
            found, pool = self.videos_for(about, item["date"], {item["link"]}, unconfirmed, words)
            own = [c for c in candidates if c["type"] == "video"]
            candidates = own[:1] + found[:3] + own[1:] + [c for c in candidates if c["type"] != "video"]
            follow = {"about": about, "official_only": unconfirmed, "words": words,
                      "seen": [item["link"]] + [o["link"] for o in pool]}
        if channel.get("steam_media") and (app or post["game"].strip()):
            try:
                if not app:
                    found = sources.steam_find(post["game"])
                    app = sources.steam_app(found) if found else None
                if app:
                    extra = sources.steam_media(app, trailer=post["trailer"] or item["kind"] == "deal")
                    if sources.steam_adult(app):
                        candidates = [c for c in candidates if c["type"] == "photo"]
                    candidates = [e for e in extra if e["type"] == "video"] + candidates \
                        + ([] if candidates else [e for e in extra if e["type"] == "photo"])
            except Exception as e:
                print(f"  ! Steam: {type(e).__name__}")
        files = []
        if candidates:  # запасне фото з архіву шукаємо, лише якщо не підійде нічого про саму подію
            files = self.media_for(channel, st, {**post, "photo_query": ""} if same else post, candidates)
        if not files and (same or not candidates):
            for o in same[:3]:
                sources.open_article(o)
            files = self.media_for(channel, st, post, [m for o in same[:3] for m in o["media"][:2]])

        if item["kind"] == "deal":
            link = f'<a href="{sources.STEAM}/app/{item["appid"]}/">Сторінка гри у Steam</a>'
        elif channel.get("steam_media") and post["trailer"] and item.get("youtube") \
                and not any(f["type"] == "video" for f in files):
            link = f'▶️ <a href="{item["youtube"]}">Дивитися трейлер</a>'
        if post["live"]:
            fact = re.sub(r"^\W*прямо зараз[\s:,.—–-]*", "", post["headline"], flags=re.I)
            post.update(emoji="🔴", headline=f"Прямо зараз: {fact}")
            st.update(live=st.get("live", 0) + 1, form="live")
        self.publish(channel, st, post, files, link, follow)
        st["scores"][item["link"]][0] = 0
        st["deals"] += item["kind"] == "deal"
        if post["summary"]:
            st["roundup_day"] = self.local.date().isoformat()
        return True

    # --- рубрики ---

    def lesson(self, channel, st):
        """Одна навчальна публікація на день."""
        spec = channel["lesson"]
        bases = spec["bases"]
        for shift in range(len(bases)):
            base = bases[(self.local.toordinal() + shift) % len(bases)]
            item = sources.find_lesson(base, set(st["lessons"]))
            if not item:
                continue
            post = editor.write_lesson(self.ai, channel, item)
            st["lessons"].append(item["link"])
            if not post["ok"]:
                print(f"  урок не підійшов: {item['title'][:70]} ({post['reason'][:80]})")
                continue
            files = self.media_for(channel, st, post, item["media"], limit=1)
            self.publish(channel, st, post, files)
            return True
        return False

    def digest(self, channel, st):
        """Добірка ігор одного жанру."""
        genres = channel["digest"]["genres"]
        n = st.get("genre", 0)
        genre = genres[n % len(genres)]
        apps = sources.steam_genre(genre["tag"], set(st["games"]))
        if len(apps) < 5:
            st["genre"] = n + 1
            print(f"  для жанру «{genre['name']}» замало нових ігор")
            return False
        draft = editor.write_digest(self.ai, channel, genre["name"], apps,
                                    [sources.steam_text(a) for a in apps])
        chosen = [(apps[g["n"]], g["why"]) for g in draft["games"] if 0 <= g["n"] < len(apps)][:7]
        if len(chosen) < 4:
            return False
        head = f"{html.escape(draft['emoji'][:8])} <b>{html.escape(draft['headline'], quote=False)}</b>"
        rows = []
        for app, why in chosen:
            price = app.get("price_overview")
            cost = "безкоштовно" if app.get("is_free") else f"{price['final'] // 100} грн" if price else ""
            url = f"{sources.STEAM}/app/{app['steam_appid']}/"
            rows.append(f'• <a href="{url}">{html.escape(app["name"].strip(), quote=False)}</a>'
                        f'{f" ({cost})" if cost else ""}: {html.escape(shorten(why, 110), quote=False)}')
        while True:
            text = "\n\n".join([head, html.escape(draft["intro"], quote=False), "\n".join(rows), footer(channel)])
            if visible(text) <= 1000 or len(rows) <= 4:
                break
            rows.pop()
        post = {"headline": draft["headline"], "event": f"Добірка: {genre['name']}",
                "paragraphs": ["Добірка ігор: " + ", ".join(a["name"] for a, _ in chosen)]}
        shots = [m for app, _ in chosen[:len(rows)] for m in sources.steam_media(app, trailer=False)[:1]]
        shots += [m for app, _ in chosen[:2] for m in sources.steam_media(app) if m["type"] == "video"]
        files = self.media_for(channel, st, post, shots, limit=7)
        if self.mode == "preview":
            self.previews.append((channel, text, files))
            print(f"  [чернетка добірки] {draft['headline']}")
            return True
        send_safely(channel["chat"], text, files)
        st.update(genre=n + 1, count=st["count"] + 1, last=self.now.timestamp(),
                  games=(st["games"] + [str(a["steam_appid"]) for a, _ in chosen])[-300:])
        self.state["published"].append({"ch": channel["name"], "title": post["event"], "ts": self.now.timestamp()})
        save_state(self.state)
        print(f"  опубліковано добірку: {draft['headline']}")
        return True

    def rubrics(self, channel, st):
        """Рубрики за часом. Повертає True, якщо щось вийшло."""
        today, clock = self.local.date().isoformat(), self.local.strftime("%H:%M")
        for name in ("lesson", "digest"):
            spec = channel.get(name)
            if not spec or st.get(f"{name}_day") == today or clock < spec["time"] or clock > channel["hours"][1]:
                continue
            if name == "digest" and self.local.isoweekday() not in spec["weekdays"]:
                continue
            tries = f"{name}_tries"
            if st.get(tries, [today, 0])[0] != today:
                st[tries] = [today, 0]
            st.setdefault(tries, [today, 0])
            if st[tries][1] >= 3:  # не витрачати ліміти на рубрику, яка сьогодні не вдається
                continue
            st[tries][1] += 1
            if getattr(self, name)(channel, st):
                st[f"{name}_day"] = today
                return True
        return False

    # --- один канал ---

    def channel(self, channel):
        st = channel_state(self.state, channel, self.local, self.now)
        items = sources.channel_items(channel, self.fetched, self.now)
        if self.mode in ("preview", "now"):
            self.score_new(channel, st, items)
            if self.mode == "preview":
                for name in ("lesson", "digest"):
                    if channel.get(name):
                        getattr(self, name)(channel, st)
            self.news(channel, st, items, FINE, 1)
            return
        try:
            self.add_videos(channel, st)
        except Exception as e:  # пошук відео не має зупиняти нові пости
            print(f"  ! відео до старих постів: {type(e).__name__}: {e}")
        posted = self.rubrics(channel, st)
        floor = plan(channel, st, self.local, self.now)
        print(f"  сьогодні постів: {st['count']}, поріг оцінки: {floor or 'не час'}")
        if floor is None:
            return
        self.score_new(channel, st, items)
        if posted:
            floor = max(floor, URGENT)
            if not channel.get("breaking"):
                return
        self.news(channel, st, items, floor, 2 if floor == URGENT and not channel.get("urgent_gap_minutes") else 1)


# ---------- перегляд без публікації ----------

def save_preview(previews):
    shutil.rmtree(OUT_DIR, ignore_errors=True)
    OUT_DIR.mkdir()
    blocks = []
    for n, (channel, text, files) in enumerate(previews):
        tags = ""
        for f in files:
            name = f"{n}_{Path(f['path']).name}"
            shutil.copy(f["path"], OUT_DIR / name)
            tags += f'<video src="{name}" controls></video>' if f["type"] == "video" else f'<img src="{name}">'
        blocks.append(f"<article><h3>{html.escape(channel['name'])}</h3>{tags}<p>{text}</p>"
                      f"<small>{visible(text)} символів</small></article>")
    page = ("<!doctype html><meta charset=utf-8><title>Чернетки</title><style>"
            "body{background:#0e1621;color:#fff;font:16px/1.4 system-ui;display:flex;flex-wrap:wrap;gap:20px;padding:20px}"
            "article{background:#182533;border-radius:14px;padding:14px;width:420px}"
            "img,video{width:100%;border-radius:8px;margin-bottom:6px}p{white-space:pre-wrap}"
            "a{color:#6ab3f3}h3{margin:0 0 8px;color:#6ab3f3}small{color:#7d8b99}"
            "blockquote{border-left:3px solid #6ab3f3;margin:0;padding-left:10px}</style>" + "".join(blocks))
    (OUT_DIR / "index.html").write_text(page, encoding="utf-8")


def check_sources(channels, fetched):
    broken = 0
    for ch in channels:
        print(f"\n{ch['name']}")
        for src in ch["sources"]:
            items, error = fetched[sources.src_key(src)]
            broken += not items
            newest = f"остання {max(i['date'] for i in items):%d.%m %H:%M} UTC" if items else error or "порожньо"
            print(f"  {'OK ' if items else '?? '} {src['name']}: {len(items)}, {newest}")
    print(f"\nНе працює джерел: {broken}. Кілька несправних не заважають боту.")


def main():
    global STATE_FILE
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--preview", action="store_true")
    ap.add_argument("--now", action="store_true")
    ap.add_argument("--channel", default="all")
    ap.add_argument("--state", default="state.json")
    args = ap.parse_args()
    STATE_FILE = BASE / args.state
    cfg = yaml.safe_load((BASE / "config.yaml").read_text(encoding="utf-8"))
    enabled = [c for c in cfg["channels"] if c.get("enabled", True)]
    channels = [c for c in enabled if args.channel in ("all", c["id"])]
    if not channels:
        sys.exit(f"Немає увімкненого каналу: {args.channel}")
    mode = "preview" if args.preview else "now" if args.now else "auto"
    if not args.check:
        if mode != "preview" and not os.environ.get("TELEGRAM_BOT_TOKEN"):
            sys.exit("Не задано ключ: TELEGRAM_BOT_TOKEN")
        ai = editor.AI(cfg["models"])
    helpers = {h for c in channels for h in c.get("read_also", [])}
    scenes = [{"sources": [{**s, "scene": True, "trust": "osint"} for s in c["video_sources"]]}
              for c in channels if c.get("video_sources") and (args.channel != "all" or mode == "preview")]
    fetched = sources.collect_all(channels + [c for c in enabled if c["id"] in helpers and c not in channels] + scenes)
    if args.check:
        return check_sources(channels, fetched)
    if args.channel == "all" and mode != "preview":  # канал з separate: true веде окремий процес (news.yml)
        channels = [c for c in channels if not c.get("separate")]

    state, failed = load_state(channels), False
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        run = Run(ai, cfg, state, fetched, mode, Path(folder))
        for ch in channels:
            print(f"\n{ch['name']}")
            if run.late():
                print("  не вистачило часу, продовжу наступного запуску")
                continue
            try:
                run.channel(ch)
            except Exception as e:  # збій в одному каналі не зупиняє решту
                failed = True
                print(f"  ПОМИЛКА: {type(e).__name__}: {e}")
            if mode != "preview":
                save_state(state)
        if mode == "preview":
            save_preview(run.previews)
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)
    main()
