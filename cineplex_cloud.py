"""Star Cineplex Alert for everyone: one Telegram bot, many people. Runs on Vercel, for free.

Anyone who taps Start gets their own alerts, and changes them on a settings page that opens
inside Telegram (app.html, the same page as the PC app). Nothing runs in between requests:

  /tick       Supabase calls this every minute to check the schedule and send alerts
  /telegram   Telegram calls this when someone messages the bot
  / and /api  the settings page

People's settings are in Supabase (supabase/schema.sql). Environment variables, set in Vercel:

  BOT_TOKEN      from @BotFather. Use a bot that no other copy of this project uses
  SUPABASE_URL   https://....supabase.co
  SUPABASE_KEY   the project's secret key (sb_secret_...)

Python 3.12+, no packages. It keeps each person's chat id, alert settings and last alerts,
nothing else; /stop deletes them.
"""

from __future__ import annotations

import copy
import hashlib
import hmac
import http.client
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import cineplex_alert as bot
import cineplex_app as app
from cineplex_app import UserError

HERE = Path(__file__).resolve().parent
TELEGRAM_API = os.environ.get("TELEGRAM_API", "https://api.telegram.org")
CHECK_SECONDS = 60  # how often Supabase calls /tick
SEND_UNTIL = 45  # seconds into a tick; what's left goes out on the next one
SENDS_PER_SECOND = 25  # Telegram allows about 30 a second in total and 1 a second per chat
SENDERS = 8
MAIL_BATCH = 1000
SIGN_IN_MAX_AGE = 24 * 3600
MAX_PICKS = 60  # movies or days one person can choose
REQUESTS_PER_MINUTE = 120  # per person
SETUP_VERSION = "1"  # raise it when the bot's menu or description changes
PERSON_KEYS = ("enabled", "movies", "branches", "formats", "dates", "hide_branches", "alerts")
SHOW_KEYS = ("id", "movieId", "venueId", "hallId", "date", "time", "format", "status", "salesChannel",
             "effectiveSalesChannel", "effectiveOnlineSalesCutoffMinutes", "totalSeats", "priceRange")
VENUE_KEYS = ("id", "shortCode", "name", "slug", "cityName")
MOVIE_KEYS = ("id", "title", "slug", "isNowShowing", "releaseDate", "localReleaseDate", "posterUrl")

COMMANDS = [
    ("settings", "Choose movies, branches and days"),
    ("status", "What you're alerted about and what's on sale"),
    ("pause", "Turn your alerts off"),
    ("resume", "Turn your alerts back on"),
    ("stop", "Leave and delete your settings"),
    ("help", "All commands"),
]
HELP = (
    "🎟 <b>Star Cineplex ticket alerts</b>\n"
    "I message you when tickets go on sale.\n\n"
    "/settings: choose movies, branches and days\n"
    "/status: what you're alerted about and what's on sale now\n"
    "/pause and /resume: turn your alerts off and on\n"
    "/stop: leave, and delete your settings\n\n"
    "This is an unofficial, free alert. You book and pay on starcineplex.com yourself."
)


# --------------------------------------------------------------------------- Telegram


class TelegramError(RuntimeError):
    def __init__(self, code: int, text: str, retry_after: int = 0):
        super().__init__(f"{code} {text}")
        self.code = code
        self.retry_after = retry_after

    @property
    def gone(self) -> bool:
        """The person blocked the bot, never started it, or deleted their account."""
        return self.code == 403 or (self.code == 400 and "chat not found" in str(self))


def telegram(token: str, method: str, params: dict, timeout: float = 20):
    req = urllib.request.Request(
        f"{TELEGRAM_API}/bot{token}/{method}",
        data=json.dumps(params).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.load(resp)["result"]
    except urllib.error.HTTPError as e:
        try:
            data = json.load(e)
        except (ValueError, OSError):
            data = {}
        wait = (data.get("parameters") or {}).get("retry_after") or 0
        raise TelegramError(e.code, str(data.get("description") or ""), int(wait)) from None
    except http.client.HTTPException as e:  # its text can hold the address, which has the token in it
        raise OSError(f"Telegram connection problem ({type(e).__name__})") from None


def signed_in(init_data: str, token: str, now: float) -> int:
    """The Telegram user id behind a settings page request.

    Telegram signs initData with the bot's token, so nobody can open someone else's settings.
    https://core.telegram.org/bots/webapps#validating-data-received-via-the-mini-app
    """
    fields = dict(urllib.parse.parse_qsl(init_data, keep_blank_values=True))
    given = fields.pop("hash", "")
    lines = "\n".join(f"{k}={fields[k]}" for k in sorted(fields))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    expected = hmac.new(secret, lines.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(given.encode(), expected.encode()):
        raise PermissionError("Open this page from the bot in Telegram.")
    try:
        user, age = int(json.loads(fields["user"])["id"]), now - int(fields["auth_date"])
    except (KeyError, ValueError, TypeError):
        raise PermissionError("Open this page from the bot in Telegram.") from None
    if age > SIGN_IN_MAX_AGE:
        raise PermissionError("This page has been open too long. Close it and open it again from the bot.")
    return user


# --------------------------------------------------------------------------- database


class DatabaseError(OSError):
    pass


class Database:
    """Calls the bot_* functions in Supabase."""

    def __init__(self, url: str, key: str):
        self.url = url.rstrip("/") + "/rest/v1/rpc/"
        self.headers = {"apikey": key, "Content-Type": "application/json"}
        if key.startswith("eyJ"):  # an older service_role key also goes here
            self.headers["Authorization"] = f"Bearer {key}"

    def __call__(self, function: str, **args):
        req = urllib.request.Request(self.url + function, data=json.dumps(args).encode("utf-8"), headers=self.headers)
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                return json.loads(resp.read() or b"null")
        except urllib.error.HTTPError as e:
            raise DatabaseError(f"{function}: {e.code} {e.read()[:300].decode('utf-8', 'replace')}") from None


def full_settings(saved: dict) -> dict:
    cfg = copy.deepcopy(bot.DEFAULT_CONFIG)
    cfg.update({k: v for k, v in saved.items() if k in PERSON_KEYS and k != "alerts"})
    cfg["alerts"].update(saved.get("alerts", {}))
    cfg["notify"] = {"desktop": False, "telegram": True, "email": False}
    return cfg


def slim(snap: bot.Snapshot, now: datetime) -> dict:
    """What's bookable now, without the parts that change every minute (seats left)."""
    def part(item: dict, keys: tuple) -> dict:
        return {k: item[k] for k in keys if item.get(k) is not None}

    return {
        "venues": [part(v, VENUE_KEYS) for _, v in sorted(snap.venues.items())],
        "movies": [part(m, MOVIE_KEYS) for _, m in sorted(snap.movies.items())],
        "shows": [part(s, SHOW_KEYS) for s in sorted(snap.shows, key=lambda s: s["id"]) if bot.is_bookable(s, now)],
    }


def unslim(data: dict) -> bot.Snapshot:
    return bot.Snapshot({v["id"]: v for v in data["venues"]}, {m["id"]: m for m in data["movies"]}, data["shows"])


def compare(snap: bot.Snapshot, seen: dict, cfg: dict, progress: dict, now: datetime) -> tuple[list[bot.Alert], dict]:
    """Alerts for one person, plus how far they've been told. `seen` is shared by everyone."""
    state = {**copy.deepcopy(progress), "initialized": seen.get("initialized", False)}
    state["movies"], state["shows"] = dict(seen.get("movies", {})), dict(seen.get("shows", {}))
    alerts = bot.check(snap, state, bot.Watch(cfg, snap), cfg, now)
    # Forget movies that stopped showing long ago. A movie that's only missing from the
    # schedule right now must be kept, or its return would look like a new ticket drop.
    old = (now - timedelta(days=60)).date().isoformat()
    for key in ("latest_day", "open_days"):
        state[key] = {mid: day for mid, day in state[key].items() if (day[-1] if isinstance(day, list) else day) >= old}
    return alerts, {k: state[k] for k in ("latest_day", "latest_day_watch", "open_days")}


def progress_now(snap: bot.Snapshot | None, cfg: dict, old: dict) -> dict:
    """Mark what was on sale at the last check as known, so that only later days alert."""
    return compare(snap, {"initialized": True}, cfg, old, datetime.now(bot.DHAKA))[1] if snap else old


# --------------------------------------------------------------------------- the service


class Person:
    """Someone's row, plus the site as of the last check."""

    def __init__(self, data: dict, snap: bot.Snapshot | None, halls: dict):
        row = data["person"] or {}
        self.data, self.snap, self.halls = data, snap, halls
        self.known, self.active = bool(row), bool(row.get("active"))
        self.cfg = full_settings(row.get("settings") or {})
        self.progress, self.version = row.get("progress") or {}, row.get("version", 0)

    def watching(self):
        return bot.Watch(self.cfg, self.snap).key() if self.snap else None


class Service:
    def __init__(self, token: str, db):
        self.token, self.db = token, db
        self.hook_secret = hmac.new(token.encode(), b"telegram webhook", hashlib.sha256).hexdigest()
        self.cached: tuple[str, bot.Snapshot | None, dict] = ("", None, {})  # kept while Vercel keeps us warm
        self.lock = threading.Lock()
        self.next_send = 0.0
        self.recent: dict[int, deque] = defaultdict(deque)
        self.last_test: dict[int, float] = {}

    def call(self, method: str, params: dict | None = None, timeout: float = 15):
        return telegram(self.token, method, params or {}, timeout)

    # ---- once a minute

    def tick(self, token: str) -> str:
        started = time.monotonic()
        state = self.db("bot_begin", token=token)
        if not state:
            return "skipped"
        try:
            self._introduce(state)
            result = self._check(state)
            self.send_waiting(started + SEND_UNTIL)
            return result
        finally:
            self.db("bot_end")

    def _introduce(self, state: dict) -> None:
        """Connect Telegram to this address and set the menu: once, and again if either changes."""
        url = state["url"]
        done = hashlib.sha256(f"{SETUP_VERSION}|{url}|{self.hook_secret}".encode()).hexdigest()[:16]
        if state["setup"] == done or not url:
            return
        try:
            username = self.call("getMe")["username"]
            self.call("setMyCommands", {"commands": [{"command": c, "description": d} for c, d in COMMANDS]})
            self.call("setMyShortDescription", {"short_description": "Get a message when Star Cineplex tickets go on sale. Unofficial and free."})
            self.call("setMyDescription", {"description": "Get a message when Star Cineplex tickets go on sale. Tap Start, then choose your movies, branches and days.\n\nUnofficial. You book and pay on starcineplex.com yourself."})
            self.call("setChatMenuButton", {"menu_button": {"type": "web_app", "text": "My alerts", "web_app": {"url": url + "/"}}})
            self.call("setWebhook", {"url": url + "/telegram", "secret_token": self.hook_secret, "allowed_updates": ["message", "my_chat_member"], "max_connections": 10})
            self.db("bot_note", username=username, setup=done)
            bot.log(f"Bot ready: https://t.me/{username}")
        except (OSError, ValueError, KeyError, TelegramError) as e:
            bot.log(f"Couldn't set up the bot, will try again: {type(e).__name__}: {e}")

    def _check(self, state: dict) -> str:
        now = datetime.now(bot.DHAKA)
        try:
            snap = bot.fetch_snapshot()
            if not snap.venues or not snap.movies:
                raise ValueError("the schedule came back empty")
            site = slim(snap, now)
        except bot.CHECK_ERRORS as e:
            failures = self.db("bot_checked", ok=False)
            bot.log(f"Check failed ({failures} in a row): {type(e).__name__}: {e}")
            if failures == bot.WARN_AFTER_FAILURES and state["owner"]:
                text = f"⚠️ {failures} checks in a row failed. Nobody gets alerts until this works again.\n{bot.h(f'{type(e).__name__}: {e}')}"
                self.db("bot_post", chat=state["owner"], html=text)
            return "failed"

        sig = hashlib.sha256(json.dumps(site, sort_keys=True).encode()).hexdigest()[:24]
        result = "nothing new"
        if sig != state["sig"]:  # otherwise nobody can have a new alert
            self._halls(site, state["halls"])
            result = self._tell_everyone(unslim(site), site, sig, now)
        self.db("bot_checked", ok=True)
        if state["failures"] >= bot.WARN_AFTER_FAILURES and state["owner"]:
            self.db("bot_post", chat=state["owner"], html="✅ Checks are working again.")
        return result

    def _tell_everyone(self, snap: bot.Snapshot, site: dict, sig: str, now: datetime) -> str:
        """Everyone's alerts, their progress and what's been seen are saved together or not at all,
        so a crash can neither lose an alert nor write it twice."""
        for _ in range(4):
            got = self.db("bot_people")
            seen, progress, mail, events = got["seen"], {}, [], []
            for person in got["people"]:
                cfg = full_settings(person["settings"])
                alerts, after = compare(snap, seen, cfg, person["progress"], now)
                if after != person["progress"]:
                    progress[person["chat"]] = after
                if not cfg["enabled"]:
                    continue  # paused: remember what's new, but say nothing
                for alert in alerts:
                    mail += [[person["chat"], part] for part in bot._chunks(alert.html)]
                    events.append([person["chat"], alert.title, alert.toast, alert.url])
            bot.check(snap, seen, bot.Watch(bot.DEFAULT_CONFIG, snap), bot.DEFAULT_CONFIG, now)
            keep = {k: seen[k] for k in ("initialized", "movies", "shows")}
            if self.db("bot_commit", rev=got["rev"], sig=sig, seen=keep, snapshot=site, progress=progress, mail=mail, events=events):
                bot.log(f"Checked for {len(got['people'])} people: {len(events)} alert(s) to send.")
                return f"{len(events)} alerts"
        bot.log("People kept changing settings during the check; trying again next minute.")
        return "busy"

    def _halls(self, site: dict, halls: dict) -> None:
        """Hall names for the On sale page. Alerts don't need them."""
        if all(s.get("hallId") in halls for s in site["shows"]):
            return
        try:
            rows = bot._expect_list(bot.http_json(f"{bot.API}/catalog/api/halls", timeout=8), "halls")
            self.db("bot_note", halls={x["id"]: {k: x.get(k) for k in ("name", "tier", "capacity")} for x in rows})
        except bot.CHECK_ERRORS as e:
            bot.log(f"Couldn't load hall names, will try again: {type(e).__name__}: {e}")

    # ---- sending

    def say(self, chat: int, html: str, button: str = "", url: str = "") -> None:
        params = {"chat_id": chat, "text": html, "parse_mode": "HTML", "link_preview_options": {"is_disabled": True}}
        if button and url:
            params["reply_markup"] = {"inline_keyboard": [[{"text": button, "web_app": {"url": url + "/"}}]]}
        with self.lock:
            now = time.monotonic()
            at = max(now, self.next_send)
            self.next_send = at + 1 / SENDS_PER_SECOND
        time.sleep(at - now)
        self.call("sendMessage", params)

    def _send_to(self, chat: int, messages: list[tuple[int, str]], deadline: float) -> None:
        """Send one person's waiting messages in order. Whatever fails stays for the next tick."""
        for i, (row, html) in enumerate(messages):
            if i:
                time.sleep(1.05)
            if max(time.monotonic(), self.next_send) > deadline:
                return
            try:
                self.say(chat, html)
            except TelegramError as e:
                if e.gone:
                    self.db("bot_leave", who=chat, forget=False)
                    return
                if e.code == 429:
                    with self.lock:  # Telegram asked everyone to slow down
                        self.next_send = max(self.next_send, time.monotonic() + e.retry_after + 1)
                    return
                if e.code != 400:  # 400: a message Telegram will never accept, so drop it
                    return
                bot.log(f"Telegram refused a message: {e}")
            except (OSError, ValueError, KeyError):
                return
            self.db("bot_sent", ids=[row])

    def send_waiting(self, deadline: float) -> None:
        rows = self.db("bot_mail", most=MAIL_BATCH)
        if not rows:
            return
        by_chat: dict[int, list] = defaultdict(list)
        for row, chat, html in rows:
            by_chat[chat].append((row, html))
        with ThreadPoolExecutor(SENDERS) as pool:
            for job in [pool.submit(self._send_to, chat, messages, deadline) for chat, messages in by_chat.items()]:
                try:
                    job.result()
                except Exception as e:
                    bot.log(f"Sending failed: {type(e).__name__}: {e}")

    # ---- one person

    def person(self, chat: int) -> Person:
        sig, snap, halls = self.cached
        data = self.db("bot_person", who=chat, known_sig=sig)
        if data["sig"] != sig:
            snap, halls = unslim(data["snapshot"]) if data["snapshot"] else None, data["halls"]
            self.cached = (data["sig"], snap, halls)
        return Person(data, snap, halls)

    def update(self, chat: int, change, joining: bool = False) -> None:
        """Read someone's settings, let `change` alter them, and save. Starts over if the row or the
        schedule changed meanwhile, so no click is lost and no newly opened day is skipped."""
        for _ in range(8):
            person = self.person(chat)
            if not person.active and not joining:
                raise UserError("Go back to the chat and tap Start first.")
            before = person.watching()
            change(person)
            if not person.active:
                person.progress = progress_now(person.snap, person.cfg, {})  # start from what's on sale now
            elif person.watching() != before:
                person.progress = progress_now(person.snap, person.cfg, person.progress)
            settings = {k: person.cfg[k] for k in PERSON_KEYS}
            if self.db("bot_save", who=chat, settings=settings, progress=person.progress, version=person.version, sig=person.data["sig"]):
                return
        raise UserError("That didn't save. Try again.")

    def allow(self, chat: int) -> bool:
        with self.lock:
            if len(self.recent) > 10_000:
                self.recent.clear()
            times, now = self.recent[chat], time.monotonic()
            while times and times[0] < now - 60:
                times.popleft()
            if len(times) >= REQUESTS_PER_MINUTE:
                return False
            times.append(now)
            return True

    # ---- chat commands

    def handle(self, update: dict) -> None:
        event = update.get("message") or update.get("my_chat_member") or {}
        if (event.get("chat") or {}).get("type") != "private":
            return
        chat = int(event["chat"]["id"])
        if "my_chat_member" in update:
            if event["new_chat_member"]["status"] == "kicked":
                self.db("bot_leave", who=chat, forget=False)
            return
        if not self.allow(chat):
            return
        command = (event.get("text") or "").strip().split(" ")[0].split("@")[0].lower()
        if command == "/stop":
            self.db("bot_leave", who=chat, forget=True)
            self.say(chat, "You've left, and your settings are deleted. Send /start any time to come back.")
            return
        person = self.person(chat)
        url = person.data["url"]
        if command == "/start" or not person.active:
            self._start(chat, person)
        elif command == "/status":
            self._status(chat, person)
        elif command in ("/pause", "/resume"):
            on = command == "/resume"
            self.update(chat, lambda p: p.cfg.update(enabled=on))
            self.say(chat, "🔔 Your alerts are <b>on</b>." if on else "🔕 Your alerts are <b>off</b>. Send /resume to turn them back on.")
        elif command == "/settings":
            self.say(chat, "Choose your movies, branches and days:", "Choose my alerts", url)
        elif command == "/people" and chat == person.data["owner"]:
            self.say(chat, f"{self.db('bot_count')} using the bot.")
        else:
            self.say(chat, HELP, "Choose my alerts", url)

    def _start(self, chat: int, person: Person) -> None:
        self.update(chat, lambda p: p.cfg.update(enabled=True), joining=True)
        what = "Your settings are as you left them" if person.known else "You're watching <b>every movie at every branch</b>"
        self.say(
            chat,
            f"🎟 <b>Star Cineplex ticket alerts</b>\nYou're in. I'll message you when tickets go on sale.\n\n{what}. "
            "Tap below to choose movies, branches and days.\n\n/help lists the commands. Unofficial and free: you book and pay on starcineplex.com yourself.",
            "Choose my alerts",
            person.data["url"],
        )

    def _status(self, chat: int, person: Person) -> None:
        if person.snap is None:
            self.say(chat, "I've just started and haven't checked the schedule yet. Try again in a minute.")
            return
        cfg = person.cfg | {"interval_seconds": CHECK_SECONDS}
        alert = bot.status_alert("Your alerts", person.snap, bot.Watch(cfg, person.snap), cfg, datetime.now(bot.DHAKA), limit=15)
        for part in bot._chunks(alert.html):
            self.say(chat, part)

    # ---- the settings page

    def settings(self, chat: int, body: dict) -> None:
        changes = app.read_settings(body)
        if any(section == "notify" or key == "interval_seconds" for section, key in changes):
            raise UserError("That setting isn't available here.")

        def change(person: Person) -> None:
            for (section, key), value in changes.items():
                (person.cfg[section] if section else person.cfg)[key] = value

        self.update(chat, change)

    def pick(self, chat: int, body: dict) -> None:
        def change(person: Person) -> None:
            kind, new = app.pick(person.cfg, person.snap, body)
            if len(new) > MAX_PICKS:
                raise UserError(f"You can pick up to {MAX_PICKS}.")
            person.cfg[kind] = new

        self.update(chat, change)

    def hide(self, chat: int, body: dict) -> None:
        self.update(chat, lambda p: p.cfg.update(hide_branches=app.hide_branches(p.cfg, p.snap, body)))

    def test(self, chat: int, body: dict) -> None:
        now = time.monotonic()
        if now - self.last_test.get(chat, -60) < 10:
            raise UserError("Wait a few seconds before testing again.")
        self.last_test[chat] = now
        try:
            self.say(chat, "🔔 <b>Test alert</b>\nThis is where your ticket alerts will arrive.")
        except (OSError, ValueError, TelegramError) as e:
            bot.log(f"Test message failed: {e}")
            raise UserError("The test didn't go through. Try again in a minute.") from None

    def state(self, chat: int) -> dict:
        person = self.person(chat)
        if not person.active:
            raise UserError("Go back to the chat and tap Start first.")
        now, cfg, data = datetime.now(bot.DHAKA), person.cfg, person.data
        out = {
            "today": now.date().isoformat(),
            "checked": data["checked"],
            "error": data["failures"] > 0,
            "bot": data["username"],
            "settings": {k: cfg[k] for k in PERSON_KEYS} | {"notify": cfg["notify"], "interval_seconds": CHECK_SECONDS},
            "connections": {"telegram": True},
            "history": data["history"],
            "movies": [], "branches": [], "shows": [], "open_days": [], "unlisted": [],
            "ready": person.snap is not None,
        }
        return out | app.site_view(cfg, person.snap, person.halls, now) if person.snap else out


# --------------------------------------------------------------------------- web requests


def phone_page() -> bytes:
    html = (HERE / "app.html").read_text(encoding="utf-8")
    html = html.replace('<html lang="en">', '<html lang="en" class="phone">', 1)
    return html.replace("<style>", '<script src="https://telegram.org/js/telegram-web-app.js"></script>\n<style>', 1).encode("utf-8")


class Handler(BaseHTTPRequestHandler):
    service: Service

    def log_message(self, *args) -> None:
        pass

    def reply(self, status: int, body: bytes, kind: str, cache: str = "no-store") -> None:
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline' https://telegram.org; connect-src 'self'; "
            "img-src 'self' https://cdn.kichole.com; frame-ancestors https://web.telegram.org; base-uri 'none'; form-action 'none'",
        )
        self.end_headers()
        self.wfile.write(body)

    def json(self, data: dict, status: int = 200) -> None:
        self.reply(status, json.dumps(data, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def route(self) -> str:
        """The address asked for. vercel.json passes it along as ?path= when it sends everything here."""
        path, _, query = self.path.partition("?")
        return "/" + urllib.parse.parse_qs(query, keep_blank_values=True).get("path", [path])[0].strip("/")

    def do_GET(self) -> None:
        path = self.route()
        if path == "/":
            self.reply(200, phone_page(), "text/html; charset=utf-8", "public, max-age=0, s-maxage=3600")  # new versions clear it
        elif path in ("/app.ico", "/favicon.ico"):
            self.reply(200, (HERE / "app.ico").read_bytes(), "image/x-icon", "public, max-age=86400")
        elif path == "/api/state":
            self.run(lambda chat: None)
        else:
            self.json({"error": "not found"}, 404)

    def do_POST(self) -> None:
        path, service = self.route(), self.service
        actions = {"/api/settings": service.settings, "/api/pick": service.pick, "/api/hide": service.hide, "/api/test": service.test}
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if path not in actions and path not in ("/tick", "/telegram") or not 0 <= length <= app.MAX_BODY:
                raise ValueError
            body = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(body, dict):
                raise ValueError
        except ValueError:
            self.close_connection = True
            self.json({"error": "bad request"}, 400)
            return
        if path == "/tick":
            self.tick()
        elif path == "/telegram":
            self.telegram(body)
        else:
            self.run(lambda chat: actions[path](chat, body))

    def tick(self) -> None:
        try:
            self.json({"result": self.service.tick(self.headers.get("X-Tick-Token") or "")})
        except Exception as e:
            bot.log(f"Check crashed: {type(e).__name__}: {e}")
            self.json({"error": "the check crashed; see the log"}, 500)

    def telegram(self, update: dict) -> None:
        given = self.headers.get("X-Telegram-Bot-Api-Secret-Token") or ""
        if not hmac.compare_digest(given.encode(), self.service.hook_secret.encode()):
            self.json({"error": "forbidden"}, 403)
            return
        try:
            self.service.handle(update)
        except DatabaseError as e:
            bot.log(f"Database problem: {e}")
            self.json({"error": "try again"}, 500)  # Telegram sends the message again later
            return
        except Exception as e:  # a strange message must not come back forever
            bot.log(f"Couldn't handle a message: {type(e).__name__}: {e}")
        self.json({})

    def run(self, action) -> None:
        """Check who's asking, do it, then answer with their fresh state."""
        service = self.service
        try:
            chat = signed_in(self.headers.get("X-Telegram-Init-Data") or "", service.token, time.time())
            if not service.allow(chat):
                result, status = {"error": "Too many changes at once. Wait a minute."}, 429
            else:
                action(chat)
                result, status = service.state(chat), 200
        except PermissionError as e:
            result, status = {"error": str(e)}, 401
        except UserError as e:
            result, status = {"error": str(e)}, 400
        except Exception as e:
            bot.log(f"Page request failed: {type(e).__name__}: {e}")
            result, status = {"error": "Something went wrong. Try again in a minute."}, 500
        self.json(result, status)


def handler() -> type[Handler]:
    env = {k: os.environ.get(k, "").strip() for k in ("BOT_TOKEN", "SUPABASE_URL", "SUPABASE_KEY")}
    missing = [k for k, v in env.items() if not v]
    if missing:
        raise RuntimeError(f"Set {', '.join(missing)} in Vercel under Settings > Environment Variables, then redeploy.")
    if not re.fullmatch(r"\d+:[A-Za-z0-9_-]{30,}", env["BOT_TOKEN"]):
        raise RuntimeError("BOT_TOKEN isn't a valid bot token. Copy only the token from @BotFather, with nothing after it, save it in Vercel and redeploy.")
    Handler.service = Service(env["BOT_TOKEN"], Database(env["SUPABASE_URL"], env["SUPABASE_KEY"]))
    return Handler
