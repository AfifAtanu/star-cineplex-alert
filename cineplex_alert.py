#!/usr/bin/env python3
"""Star Cineplex ticket alert bot.

Watches the public schedule feed behind starcineplex.com (api.kichole.com) and
alerts you when tickets go on sale for the movies and branches you choose.

  python cineplex_alert.py                   run forever, checking every interval
  python cineplex_alert.py --once            one check, then exit
  python cineplex_alert.py --list            branches, movies and what's on sale
  python cineplex_alert.py --test-notify     send a test alert to every channel
  python cineplex_alert.py --telegram-setup  find your Telegram chat id

Settings live in config.toml, Telegram secrets in .env. Python 3.11+, no packages.
cineplex_app.py runs this same bot with an app window for changing the settings.
"""

from __future__ import annotations

import argparse
import base64
import gzip
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import tomllib
import uuid
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from html import escape as h
from pathlib import Path
from xml.sax.saxutils import escape as xml_escape, quoteattr

HERE = Path(__file__).resolve().parent
API = "https://api.kichole.com"
SITE = "https://starcineplex.com"
STAR_ORG_ID = "0ab00001-0000-0000-0000-000000000001"  # Star Cineplex on the kichole platform
DHAKA = timezone(timedelta(hours=6), "Asia/Dhaka")
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) StarCineplexAlert/1.0"
RESEND_API = "https://api.resend.com/emails"
DEFAULT_EMAIL_FROM = "Star Cineplex Alert <onboarding@resend.dev>"  # Resend's test sender, no domain needed
MAX_EMAIL_QUEUE = 20  # emails held for retry while Resend is unreachable
MIN_INTERVAL = 30
WARN_AFTER_FAILURES = 10  # consecutive failed checks before you get a warning
KEEP_SEEN_DAYS = 3
HALLS_MAX_AGE = 6 * 3600  # seconds before hall names are fetched again
KEEP_HISTORY = 50  # sent alerts remembered for the app's Recent alerts list
LOCK_PORT = 47815  # held on 127.0.0.1 while the bot runs, so two copies can't double-alert
CHECK_ERRORS = (OSError, ValueError, KeyError, TypeError)  # network, bad JSON, changed feed

# The app window and Telegram commands both read and write config.toml. Windows refuses to
# replace a file another thread has open, so every read and write takes this lock.
CONFIG_LOCK = threading.RLock()

DEFAULT_CONFIG = {
    "enabled": True,
    "movies": [],
    "branches": [],
    "formats": [],
    "dates": [],
    "hide_branches": [],
    "interval_seconds": 60,
    "alerts": {"new_dates": True, "extra_shows": False, "new_movies": True, "now_showing": True},
    "notify": {"desktop": True, "telegram": True, "email": True},
}


def log(msg: str) -> None:
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}", flush=True)


# --------------------------------------------------------------------------- config


def load_config(path: Path) -> dict:
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))  # deep copy
    with CONFIG_LOCK:
        raw = path.read_text(encoding="utf-8-sig") if path.exists() else ""
    if raw:
        user = tomllib.loads(raw)
        for key, value in user.items():
            if isinstance(value, dict) and isinstance(cfg.get(key), dict):
                cfg[key].update(value)
            else:
                cfg[key] = value
    for key in ("movies", "branches", "formats", "dates", "hide_branches"):
        value = cfg[key]
        if not isinstance(value, list):
            value = [value]
        cfg[key] = [str(v).strip() for v in value if str(v).strip()]
    cfg["interval_seconds"] = max(MIN_INTERVAL, int(cfg["interval_seconds"]))
    return cfg


def load_env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if path.exists():
        with CONFIG_LOCK:
            content = path.read_text(encoding="utf-8-sig")
        for raw in content.splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            values[key.strip()] = value.strip().strip('"').strip("'")
    for key in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "RESEND_API_KEY", "EMAIL_TO", "EMAIL_FROM"):
        if os.environ.get(key):
            values[key] = os.environ[key]
    return values


def set_env_value(path: Path, key: str, value: str) -> None:
    with CONFIG_LOCK:
        lines = path.read_text(encoding="utf-8-sig").splitlines() if path.exists() else []
        for i, line in enumerate(lines):
            if line.strip().startswith(f"{key}=") or line.strip().startswith(f"{key} ="):
                lines[i] = f"{key}={value}"
                break
        else:
            lines.append(f"{key}={value}")
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def load_state(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        log(f"{path.name} was unreadable; starting fresh.")
        return {}
    return data if isinstance(data, dict) else {}


def save_state(path: Path, state: dict) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1), encoding="utf-8")
    os.replace(tmp, path)


# --------------------------------------------------------------------------- feed


def http_json(url: str, data: bytes | None = None, timeout: float = 30):
    req = urllib.request.Request(
        url,
        data=data,
        headers={"User-Agent": USER_AGENT, "Accept": "application/json", "Accept-Encoding": "gzip"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = resp.read()
        if resp.headers.get("Content-Encoding", "").lower() == "gzip":
            body = gzip.decompress(body)
    return json.loads(body.decode("utf-8"))


def _expect_list(value, what: str) -> list:
    if not isinstance(value, list):
        raise ValueError(f"unexpected {what} response from {API} (the site may have changed)")
    return value


@dataclass
class Snapshot:
    venues: dict[str, dict]
    movies: dict[str, dict]
    shows: list[dict]


def fetch_snapshot() -> Snapshot:
    venues = _expect_list(http_json(f"{API}/catalog/api/venues"), "venues")
    movies = _expect_list(http_json(f"{API}/catalog/api/movies"), "movies")
    shows = _expect_list(http_json(f"{API}/inventory/api/shows"), "shows")
    venues_by_id = {
        v["id"]: v
        for v in venues
        if v.get("id") and v.get("ownerOrgId", STAR_ORG_ID) == STAR_ORG_ID and v.get("isActive", True)
    }
    movies_by_id = {
        m["id"]: m for m in movies if m.get("id") and m.get("organizerOrgId", STAR_ORG_ID) == STAR_ORG_ID
    }
    shows = [
        s
        for s in shows
        if s.get("id") and s.get("venueId") in venues_by_id and s.get("movieId") in movies_by_id
    ]
    return Snapshot(venues_by_id, movies_by_id, shows)


# --------------------------------------------------------------------------- helpers


def norm(text) -> str:
    """Lower-case and drop spaces/punctuation, so 'spiderman' matches 'Spider-Man'."""
    return "".join(ch for ch in str(text or "").casefold() if ch.isalnum())


def _lang(field, fallback: str = "") -> str:
    if isinstance(field, dict):
        return field.get("en") or field.get("bn") or fallback
    return field or fallback


def movie_title(movie: dict) -> str:
    return _lang(movie.get("title"), movie.get("slug") or "Unknown movie")


def venue_name(venue: dict) -> str:
    return _lang(venue.get("name"), venue.get("slug") or "Unknown branch")


def venue_code(venue: dict) -> str:
    return venue.get("shortCode") or venue_name(venue)


def venue_label(venue: dict) -> str:
    code = venue.get("shortCode")
    return f"{venue_name(venue)} ({code})" if code else venue_name(venue)


def show_start(show: dict) -> datetime:
    return datetime.strptime(f"{show['date']} {str(show['time'])[:5]}", "%Y-%m-%d %H:%M").replace(tzinfo=DHAKA)


def fmt_day(dt: datetime) -> str:
    return f"{dt:%a} {dt.day} {dt:%b}"


def fmt_iso_day(date: str) -> str:
    try:
        return fmt_day(datetime.strptime(date, "%Y-%m-%d"))
    except ValueError:
        return date


def fmt_time(dt: datetime) -> str:
    return dt.strftime("%I:%M %p").lstrip("0")


def show_label(show: dict) -> str:
    return f"{fmt_time(show_start(show))} {show.get('format') or ''}".strip()


def seats_url(show: dict) -> str:
    return f"{SITE}/shows/{show['id']}/seats"


def movie_url(movie: dict) -> str:
    return f"{SITE}/movies/{movie['slug']}" if movie.get("slug") else f"{SITE}/showtimes"


def is_bookable(show: dict, now: datetime) -> bool:
    """True if the site would let you book this show online right now."""
    if str(show.get("status", "")).casefold() != "selling":
        return False
    channel = str(show.get("effectiveSalesChannel") or show.get("salesChannel") or "").casefold()
    if channel == "counter":
        return False
    seats = show.get("availableSeats")
    if isinstance(seats, int) and seats <= 0:
        return False
    try:
        start = show_start(show)
    except (KeyError, ValueError):
        return False
    cutoff = show.get("effectiveOnlineSalesCutoffMinutes") or 0
    return start - timedelta(minutes=cutoff) > now


class Watch:
    """The movies / branches / formats from config.toml, resolved against the live site."""

    def __init__(self, cfg: dict, snap: Snapshot):
        self.movie_terms = cfg["movies"]
        self.branch_terms = cfg["branches"]
        self.formats = {norm(f) for f in cfg["formats"]}
        self.dates = set(cfg["dates"])  # "2026-12-31"; empty = any day
        self.venue_ids: set[str] | None = None
        self.unknown_branches: list[str] = []
        if self.branch_terms:
            self.venue_ids = set()
            codes = {norm(v.get("shortCode")): vid for vid, v in snap.venues.items() if v.get("shortCode")}
            for term in self.branch_terms:
                t = norm(term)
                if t in codes:
                    self.venue_ids.add(codes[t])
                    continue
                hits = {
                    vid
                    for vid, v in snap.venues.items()
                    if t and (t in norm(v.get("slug")) or t in norm(venue_name(v)))
                }
                if hits:
                    self.venue_ids |= hits
                else:
                    self.unknown_branches.append(term)

    @staticmethod
    def term_matches(term: str, movie: dict) -> bool:
        t = norm(term)
        title = movie.get("title")
        fields = [movie.get("slug")] + (list(title.values()) if isinstance(title, dict) else [title])
        return bool(t) and any(t in norm(f) for f in fields)

    def movie_ok(self, movie: dict) -> bool:
        return not self.movie_terms or any(self.term_matches(t, movie) for t in self.movie_terms)

    def show_ok(self, show: dict, snap: Snapshot) -> bool:
        return (
            (self.venue_ids is None or show["venueId"] in self.venue_ids)
            and (not self.formats or norm(show.get("format")) in self.formats)
            and (not self.dates or show["date"] in self.dates)
            and self.movie_ok(snap.movies[show["movieId"]])
        )

    def key(self) -> tuple:
        base = (tuple(self.movie_terms), tuple(sorted(self.venue_ids or [])), tuple(sorted(self.formats)))
        return base + (tuple(sorted(self.dates)),) if self.dates else base

    def describe(self, snap: Snapshot) -> str:
        movies = ", ".join(self.movie_terms) if self.movie_terms else "all movies"
        if self.venue_ids is None:
            branches = "all branches"
        else:
            branches = ", ".join(sorted(venue_code(snap.venues[v]) for v in self.venue_ids)) or "no known branch"
        formats = ", ".join(sorted(f.upper() for f in self.formats)) if self.formats else "any format"
        days = " | " + ", ".join(fmt_iso_day(d) for d in sorted(self.dates)) if self.dates else ""
        return f"{movies} | {branches} | {formats}{days}"


# --------------------------------------------------------------------------- alerts


@dataclass
class Alert:
    title: str
    text: str  # full plain text for the console
    html: str  # Telegram (HTML parse mode)
    toast: str  # one short line for the desktop notification
    url: str


def shows_on_sale_alert(movie: dict, shows: list[dict], snap: Snapshot, kind: str = "extra") -> Alert:
    """kind: "first" (movie's first tickets), "new_day" (a later day opened) or "extra" (more shows)."""
    name = movie_title(movie)
    shows = sorted(shows, key=show_start)
    days = sorted({s["date"] for s in shows})
    day_names = ", ".join(fmt_day(show_start(next(s for s in shows if s["date"] == d))) for d in days)
    if kind == "new_day":
        title = f"{day_names} now on sale: {name}"
        text = [f"NEW DAY ON SALE: {day_names} · {name}"]
        html = [f"🎟 <b>{h(day_names)} now on sale: {h(name)}</b>"]
    elif kind == "first":
        title = f"Tickets on sale: {name}"
        text = [f"TICKETS ON SALE: {name} (up to {fmt_day(show_start(shows[-1]))})"]
        html = [f"🎟 <b>Tickets on sale: {h(name)}</b> (up to {h(fmt_day(show_start(shows[-1])))})"]
    else:
        title = f"More shows added: {name}"
        text = [f"MORE SHOWS ADDED: {name}"]
        html = [f"➕ <b>More shows added: {h(name)}</b>"]

    by_venue: dict[str, list[dict]] = defaultdict(list)
    for s in shows:
        by_venue[s["venueId"]].append(s)
    for vid in sorted(by_venue, key=lambda v: venue_name(snap.venues[v])):
        label = venue_label(snap.venues[vid])
        text.append(f"  {label}")
        html.append(f"\n📍 <b>{h(label)}</b>")
        by_day: dict[str, list[dict]] = defaultdict(list)
        for s in by_venue[vid]:
            by_day[s["date"]].append(s)
        for day_shows in by_day.values():
            day = fmt_day(show_start(day_shows[0]))
            text.append(f"    {day}: " + ", ".join(show_label(s) for s in day_shows))
            links = ", ".join(f'<a href="{h(seats_url(s))}">{h(show_label(s))}</a>' for s in day_shows)
            html.append(f"{day}: {links}")

    prices = [
        s["priceRange"]["minPaisa"]
        for s in shows
        if isinstance(s.get("priceRange"), dict) and isinstance(s["priceRange"].get("minPaisa"), (int, float))
    ]
    if prices:
        price = f"From ৳{min(prices) / 100:,.0f}"
        text.append(f"  {price}")
        html.append(f"\n💰 {price}")

    url = seats_url(shows[0]) if len(shows) == 1 else movie_url(movie)
    text.append(f"  Book: {url}")
    html.append(f'<a href="{h(url)}">Book on starcineplex.com</a>')

    codes = sorted({venue_code(snap.venues[s["venueId"]]) for s in shows})
    plural = "show" if len(shows) == 1 else "shows"
    if kind == "new_day":
        toast = f"{day_names}: {len(shows)} {plural} at {', '.join(codes)}. Book now."
    elif kind == "first":
        toast = f"{len(shows)} {plural} at {', '.join(codes)}, up to {fmt_day(show_start(shows[-1]))}."
    else:
        toast = f"{len(shows)} more {plural} at {', '.join(codes)} on {day_names}."
    return Alert(title, "\n".join(text), "\n".join(html), toast, url)


def _release_date(movie: dict) -> str:
    return movie.get("localReleaseDate") or movie.get("releaseDate") or ""


def _release_note(movie: dict) -> str:
    date = _release_date(movie)
    try:
        return f"releases {datetime.strptime(date, '%Y-%m-%d'):%d %b %Y}"
    except (TypeError, ValueError):
        return "release date not announced"


def new_movie_alert(movie: dict) -> Alert:
    name = movie_title(movie)
    status = "Now showing" if movie.get("isNowShowing") else f"Coming soon, {_release_note(movie)}"
    url = movie_url(movie)
    return Alert(
        f"New movie listed: {name}",
        f"NEW MOVIE LISTED: {name} ({status})\n  {url}",
        f'🆕 <b>New on Star Cineplex: {h(name)}</b>\n{h(status)}\n<a href="{h(url)}">Movie page</a>',
        status,
        url,
    )


def now_showing_alert(movie: dict) -> Alert:
    name = movie_title(movie)
    url = movie_url(movie)
    note = "Moved to Now Showing. You'll get another alert when its shows go on sale."
    return Alert(
        f"Now showing: {name}",
        f"NOW SHOWING: {name}\n  {note}\n  {url}",
        f'🍿 <b>Now showing: {h(name)}</b>\n{h(note)}\n<a href="{h(url)}">Movie page</a>',
        note,
        url,
    )


def status_alert(
    headline: str, snap: Snapshot, watch: Watch, cfg: dict, now: datetime, limit: int = 8
) -> Alert:
    matching = sorted(
        (s for s in snap.shows if is_bookable(s, now) and watch.show_ok(s, snap)), key=show_start
    )
    notes = [f"Watching: {watch.describe(snap)}"]
    missing = [t for t in watch.movie_terms if not any(watch.term_matches(t, m) for m in snap.movies.values())]
    if missing:
        notes.append(f"Not on the site yet (you'll be alerted when listed): {', '.join(missing)}")
    if watch.unknown_branches:
        notes.append(f"Unknown branch (send /branches for codes): {', '.join(watch.unknown_branches)}")
    text = [headline] + notes
    html = [f"✅ <b>{h(headline)}</b>"] + [h(n) for n in notes]

    if matching:
        summary = f"On sale right now: {len(matching)} matching show(s)."
        text.append(summary)
        html.append(f"\n{h(summary)}")
        for s in matching[:limit]:
            label = (
                f"{fmt_day(show_start(s))} {show_label(s)} · {movie_title(snap.movies[s['movieId']])}"
                f" · {venue_code(snap.venues[s['venueId']])}"
            )
            text.append(f"  {label}")
            html.append(f'<a href="{h(seats_url(s))}">{h(label)}</a>')
        if len(matching) > limit:
            more = f"...and {len(matching) - limit} more"
            text.append(f"  {more}")
            html.append(h(more))
    else:
        summary = "No matching shows on sale yet. You'll be alerted the moment tickets open."
        text.append(summary)
        html.append(f"\n{h(summary)}")
    tail = f"Checking every {cfg['interval_seconds']}s."
    if not cfg["enabled"]:
        tail = "Alerts are paused. Send /resume or use the app to turn them back on."
    text.append(tail)
    html.append(h(tail))
    return Alert(headline, "\n  ".join(text), "\n".join(html), summary, f"{SITE}/showtimes")


def plain_alert(title: str, body: str, emoji: str = "") -> Alert:
    return Alert(title, f"{title}\n  {body}", f"{emoji} <b>{h(title)}</b>\n{h(body)}".strip(), body, f"{SITE}/showtimes")


def check(snap: Snapshot, state: dict, watch: Watch, cfg: dict, now: datetime) -> list[Alert]:
    """Compare the feed with what we've seen before and return alerts for what's new."""
    alerts: list[Alert] = []
    baseline = not state.get("initialized")  # first run: remember everything, alert nothing
    want = cfg["alerts"]

    seen_movies: dict = state.setdefault("movies", {})
    for mid, movie in snap.movies.items():
        now_showing = bool(movie.get("isNowShowing"))
        if not baseline and watch.movie_ok(movie):
            if mid not in seen_movies:
                if want.get("new_movies"):
                    alerts.append(new_movie_alert(movie))
            elif seen_movies[mid] is False and now_showing and want.get("now_showing"):
                alerts.append(now_showing_alert(movie))
        seen_movies[mid] = now_showing

    seen_shows: dict = state.setdefault("shows", {})
    fresh: dict[str, list[dict]] = defaultdict(list)  # bookable shows we haven't seen before
    matching: dict[str, list[dict]] = defaultdict(list)  # every bookable show you watch
    for show in snap.shows:
        if not is_bookable(show, now):
            continue
        ok = watch.show_ok(show, snap)
        if ok:
            matching[show["movieId"]].append(show)
        if show["id"] in seen_shows:
            continue
        seen_shows[show["id"]] = show["date"]
        if not baseline and ok:
            fresh[show["movieId"]].append(show)

    # The ticket drop: a movie's latest bookable day moves later (24 Dec -> 25 Dec).
    # latest_day remembers the furthest day ever on sale per movie, so extra shows
    # added to days already open never count as a drop.
    # Just remember (no alert) on the first run, and when the watchlist changes: the
    # "Watchlist updated" message already lists what's on sale.
    watch_key = json.dumps(watch.key())
    seeding = baseline or state.get("latest_day_watch") != watch_key
    if seeding:
        state["latest_day"] = {}
        state["open_days"] = {}
    state["latest_day_watch"] = watch_key
    latest: dict = state.setdefault("latest_day", {})
    open_days: dict = state.setdefault("open_days", {})
    for mid, shows in matching.items():
        if watch.dates:
            # You picked exact days, and they can open in any order: alert once for each.
            known = set(open_days.get(mid, []))
            new = [s for s in shows if s["date"] not in known]
            if not new:
                continue
            open_days[mid] = sorted(known | {s["date"] for s in new})
            if seeding or not want.get("new_dates", True):
                continue
            alerts.append(shows_on_sale_alert(snap.movies[mid], new, snap, "new_day"))
            covered = {s["id"] for s in new}
            fresh[mid] = [s for s in fresh.get(mid, []) if s["id"] not in covered]
            continue
        prev = latest.get(mid)
        top = max(s["date"] for s in shows)
        if prev is not None and top <= prev:
            continue
        latest[mid] = top
        if seeding or not want.get("new_dates", True):
            continue
        new = [s for s in shows if prev is None or s["date"] > prev]
        kind = "first" if prev is None else "new_day"
        alerts.append(shows_on_sale_alert(snap.movies[mid], new, snap, kind))
        covered = {s["id"] for s in new}
        fresh[mid] = [s for s in fresh.get(mid, []) if s["id"] not in covered]

    if want.get("extra_shows"):
        for mid, shows in fresh.items():
            if shows:
                alerts.append(shows_on_sale_alert(snap.movies[mid], shows, snap, "extra"))

    oldest = (now - timedelta(days=KEEP_SEEN_DAYS)).date().isoformat()
    state["shows"] = {sid: day for sid, day in seen_shows.items() if day >= oldest}
    state["initialized"] = True
    return alerts


# --------------------------------------------------------------------------- notifications


def telegram_call(token: str, method: str, params: dict | None = None, timeout: float = 20):
    data = urllib.parse.urlencode(params).encode() if params is not None else None
    try:
        resp = http_json(f"https://api.telegram.org/bot{token}/{method}", data=data, timeout=timeout)
    except urllib.error.HTTPError as e:
        try:
            desc = json.loads(e.read().decode("utf-8")).get("description")
        except (ValueError, OSError):
            desc = None
        raise RuntimeError(f"Telegram {method} failed: {desc or f'HTTP {e.code}'}") from None
    if not resp.get("ok"):
        raise RuntimeError(f"Telegram {method} failed: {resp.get('description')}")
    return resp["result"]


def _chunks(text: str, limit: int = 3900) -> list[str]:
    out, cur = [], ""
    for line in text.split("\n"):
        if cur and len(cur) + len(line) + 1 > limit:
            out.append(cur)
            cur = line
        else:
            cur = f"{cur}\n{line}" if cur else line
    return out + [cur] if cur else out


TOAST_PS = r"""
$ErrorActionPreference = 'Stop'
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null
[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom, ContentType = WindowsRuntime] > $null
$doc = New-Object Windows.Data.Xml.Dom.XmlDocument
$doc.LoadXml([Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($env:CINEPLEX_ALERT_TOAST)))
$app = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe'
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($app).Show([Windows.UI.Notifications.ToastNotification]::new($doc))
"""


def desktop_toast(title: str, body: str, url: str) -> None:
    link = quoteattr(url)
    xml = (
        f'<toast activationType="protocol" launch={link} scenario="reminder">'
        f'<visual><binding template="ToastGeneric"><text>{xml_escape(title)}</text>'
        f"<text>{xml_escape(body)}</text></binding></visual>"
        f'<actions><action content="Open" activationType="protocol" arguments={link}/>'
        f'<action content="" activationType="system" arguments="dismiss"/></actions>'
        f'<audio src="ms-winsoundevent:Notification.Reminder"/></toast>'
    )
    env = dict(os.environ, CINEPLEX_ALERT_TOAST=base64.b64encode(xml.encode("utf-8")).decode("ascii"))
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", TOAST_PS],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if result.returncode != 0:
        raise RuntimeError((result.stderr or result.stdout).strip()[-300:] or f"exit {result.returncode}")


class EmailError(RuntimeError):
    def __init__(self, msg: str, retry: bool):
        super().__init__(msg)
        self.retry = retry  # False for problems a retry won't fix (bad key, unverified sender)


def resend_send(api_key: str, payload: dict, idempotency_key: str, timeout: float = 20) -> str:
    """Send one email through Resend (https://resend.com/docs/api-reference/emails/send-email)."""
    req = urllib.request.Request(
        RESEND_API,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
            "Idempotency-Key": idempotency_key,  # a retry after a timeout won't send it twice
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8")).get("id", "")
    except urllib.error.HTTPError as e:
        try:
            body = json.loads(e.read().decode("utf-8"))
            desc = body.get("message") or body.get("name")
        except (ValueError, OSError, AttributeError):
            desc = None
        retry = e.code == 429 or e.code >= 500
        raise EmailError(f"Resend HTTP {e.code}: {desc or e.reason}", retry) from None


def email_html(alert: Alert) -> str:
    body = alert.html.replace("\n", "<br>")
    return (
        '<div style="font-family:Segoe UI,Arial,sans-serif;font-size:15px;line-height:1.6;color:#222">'
        f"{body}"
        '<p style="color:#888;font-size:12px;margin-top:24px">Sent by your Star Cineplex alert bot.</p></div>'
    )


class Notifier:
    def __init__(self) -> None:
        self.pending: list[tuple[str, str]] = []  # Telegram messages to retry
        self.email_pending: list[tuple[str, dict]] = []  # (idempotency key, Resend payload) to retry
        self._warned = False
        self._email_warned = False
        self.email_failed = False  # a send was dropped because of a setup problem

    def email_settings(self, cfg: dict, env: dict) -> tuple[str, str, list[str]]:
        """(api key, from, recipients); an empty key means email is off."""
        key = env.get("RESEND_API_KEY", "")
        to = [a.strip() for a in env.get("EMAIL_TO", "").split(",") if a.strip()]
        sender = env.get("EMAIL_FROM") or DEFAULT_EMAIL_FROM
        if not cfg["notify"].get("email"):
            return "", sender, []
        if not (key and to):
            if not self._email_warned:
                log("Email: no RESEND_API_KEY / EMAIL_TO in .env yet, so email is skipped.")
                self._email_warned = True
            return "", sender, []
        return key, sender, to

    def send_email(self, alert: Alert, cfg: dict, env: dict) -> None:
        key, sender, to = self.email_settings(cfg, env)
        if not key:
            return
        payload = {"from": sender, "to": to, "subject": alert.title, "html": email_html(alert), "text": alert.text}
        self.email_pending.append((str(uuid.uuid4()), payload))
        del self.email_pending[:-MAX_EMAIL_QUEUE]
        self.flush_email(key)

    def flush_email(self, key: str) -> None:
        while self.email_pending:
            idem, payload = self.email_pending[0]
            try:
                resend_send(key, payload, idem)
            except EmailError as e:
                if e.retry:
                    log(f"Email send failed, will retry next check: {e}")
                    return
                log(f"Email send failed, not retrying (check RESEND_API_KEY, EMAIL_TO and EMAIL_FROM): {e}")
                self.email_failed = True
            except (OSError, ValueError) as e:
                log(f"Email send failed, will retry next check: {e}")
                return
            self.email_pending.pop(0)

    def channels(self, cfg: dict, env: dict) -> tuple[bool, str, list[str]]:
        desktop = bool(cfg["notify"].get("desktop")) and sys.platform == "win32"
        token = env.get("TELEGRAM_BOT_TOKEN", "")
        chats = [c.strip() for c in env.get("TELEGRAM_CHAT_ID", "").split(",") if c.strip()]
        if cfg["notify"].get("telegram") and not (token and chats) and not self._warned:
            log("Telegram: no TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID in .env yet, so Telegram is skipped.")
            self._warned = True
        if not (cfg["notify"].get("telegram") and token and chats):
            token, chats = "", []  # also keeps the bot from eating the /start that --telegram-setup needs
        return desktop, token, chats

    def send(self, alert: Alert, cfg: dict, env: dict) -> None:
        print(f"\n{'=' * 60}\n{alert.text}\n{'=' * 60}", flush=True)
        desktop, token, chats = self.channels(cfg, env)
        if desktop:
            try:
                desktop_toast(alert.title, alert.toast, alert.url)
            except (OSError, RuntimeError, subprocess.SubprocessError) as e:
                log(f"Desktop notification failed: {e}")
        if token:
            for chat in chats:
                for part in _chunks(alert.html):
                    self.pending.append((chat, part))
            self.flush(token)
        self.send_email(alert, cfg, env)

    def flush(self, token: str) -> None:
        while self.pending:
            chat, text = self.pending[0]
            try:
                telegram_call(
                    token,
                    "sendMessage",
                    {"chat_id": chat, "text": text, "parse_mode": "HTML", "disable_web_page_preview": "true"},
                )
            except (OSError, RuntimeError, ValueError) as e:
                log(f"Telegram send failed, will retry next check: {e}")
                return
            self.pending.pop(0)


# --------------------------------------------------------------------------- Telegram commands


def _set_toml_value(lines: list[str], section: str, key: str, value) -> None:
    """Set one value in place, keeping the rest of the file (and its comments) as is."""

    def header(line: str) -> str | None:
        s = line.partition("#")[0].strip()
        return s[1:-1].strip() if s.startswith("[") and s.endswith("]") and "=" not in s else None

    new = json.dumps(value, ensure_ascii=False)
    begin = 0
    if section:
        begin = next((i + 1 for i, line in enumerate(lines) if header(line) == section), -1)
        if begin < 0:
            lines += ["", f"[{section}]", f"{key} = {new}"]
            return
    for i in range(begin, len(lines)):
        stripped = lines[i].strip()
        if not stripped.startswith("#") and stripped.partition("=")[0].strip() == key:
            simple = re.match(r"(\s*\w+\s*=\s*)(?:true|false|\d+)(\s*(?:#.*)?)$", lines[i])
            if simple:
                lines[i] = f"{simple[1]}{new}{simple[2]}"
                return
            end = i  # the value may span several lines
            for j in range(i, len(lines)):
                try:
                    tomllib.loads("\n".join(lines[i : j + 1]))
                except tomllib.TOMLDecodeError:
                    continue
                end = j
                break
            lines[i : end + 1] = [f"{key} = {new}"]
            return
        if header(lines[i]) is not None:
            lines[i:i] = [f"{key} = {new}", ""]  # not set yet: add it at the end of this section
            return
    lines.append(f"{key} = {new}")


def update_config(path: Path, changes: dict[tuple[str, str], object]) -> None:
    """Write several settings at once: {("", "movies"): [...], ("notify", "email"): True}."""
    with CONFIG_LOCK:
        lines = path.read_text(encoding="utf-8-sig").splitlines() if path.exists() else []
        for (section, key), value in changes.items():
            _set_toml_value(lines, section, key, value)
        text = "\n".join(lines) + "\n"
        parsed = tomllib.loads(text)
        for (section, key), value in changes.items():
            if (parsed.get(section, {}) if section else parsed).get(key) != value:
                raise ValueError(f"couldn't update {key} in {path.name}")
        tmp = path.with_suffix(".tmp")
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)


def write_config_list(path: Path, key: str, values: list[str]) -> None:
    update_config(path, {("", key): values})


def resolve_branches(term: str, snap: Snapshot) -> list[str]:
    """Branch codes for a code or part of a branch name ("uttara" -> ["CPU"])."""
    t = norm(term)
    if not t:
        return []
    exact = [venue_code(v) for v in snap.venues.values() if norm(v.get("shortCode")) == t]
    if exact:
        return exact
    return sorted(
        venue_code(v)
        for v in snap.venues.values()
        if t in norm(v.get("slug")) or t in norm(venue_name(v))
    )


def movies_html(snap: Snapshot, cfg: dict, now: datetime) -> str:
    watch = Watch(cfg, snap)
    on_sale = Counter(s["movieId"] for s in snap.shows if is_bookable(s, now))

    def star(m: dict) -> str:
        return "⭐ " if watch.movie_terms and watch.movie_ok(m) else ""

    lines = ["🎬 <b>On sale now</b>"]
    for m in sorted((m for m in snap.movies.values() if on_sale.get(m["id"])), key=lambda m: -on_sale[m["id"]]):
        lines.append(f'{star(m)}<a href="{h(movie_url(m))}">{h(movie_title(m))}</a> ({on_sale[m["id"]]} shows)')
    coming = sorted(
        (m for m in snap.movies.values() if not m.get("isNowShowing") and not on_sale.get(m["id"])),
        key=lambda m: _release_date(m) or "9999",
    )
    if coming:
        lines.append("\n🗓 <b>Coming soon</b>")
        lines += [f"{star(m)}{h(movie_title(m))} ({h(_release_note(m))})" for m in coming]
    lines.append("\n⭐ = on your watchlist. Add one with <code>/watch name</code>.")
    return "\n".join(lines)


def branches_html(snap: Snapshot, cfg: dict) -> str:
    watch = Watch(cfg, snap)
    lines = ["📍 <b>Branches</b>"]
    for v in sorted(snap.venues.values(), key=venue_code):
        mark = "⭐ " if watch.venue_ids is not None and v["id"] in watch.venue_ids else ""
        lines.append(f"{mark}<code>{h(v.get('shortCode') or '')}</code> {h(venue_name(v))}")
    lines.append("\nAdd one with <code>/branch CODE</code>, or <code>/branch all</code> for every branch.")
    return "\n".join(lines)


BOT_COMMANDS = [
    ("status", "What I'm watching and what's on sale"),
    ("watch", "Add a movie, e.g. /watch Spider-Man"),
    ("unwatch", "Remove a movie"),
    ("branch", "Add a branch, e.g. /branch BSC, or /branch all"),
    ("unbranch", "Remove a branch"),
    ("format", "2D, 3D or any"),
    ("pause", "Turn all alerts off"),
    ("resume", "Turn alerts back on"),
    ("movies", "What's on sale and coming soon"),
    ("branches", "Branch codes"),
    ("help", "All commands"),
]

HELP_HTML = (
    "🎟 <b>Star Cineplex alert bot</b>\n"
    "I message you the moment tickets go on sale. Change what I watch any time:\n\n"
    "/status: what I'm watching and what's on sale now\n"
    "/watch <i>movie</i>: add a movie, e.g. <code>/watch Spider-Man</code>\n"
    "/unwatch <i>movie</i>: remove a movie\n"
    "/branch <i>code</i>: add a branch, e.g. <code>/branch BSC</code>, or <code>/branch all</code>\n"
    "/unbranch <i>code</i>: remove a branch\n"
    "/format <i>2D</i>, <i>3D</i> or <i>any</i>\n"
    "/pause and /resume: turn all alerts off and on\n"
    "/movies: what's on sale and coming soon\n"
    "/branches: branch codes"
)


class TelegramBot:
    """Answers commands sent to your bot, so you can change alerts from your phone.

    Only chats listed in TELEGRAM_CHAT_ID are answered; anyone else is ignored.
    """

    def __init__(self, args, state: dict, state_lock: threading.RLock):
        self.args = args
        self.state = state
        self.state_lock = state_lock
        self.snapshot: Snapshot | None = None
        self.menu_ready = False

    def wait(self, seconds: float, cfg: dict, env: dict, notifier: Notifier) -> None:
        """Sleep until the next check, answering commands meanwhile. Returns early after a change."""
        deadline = time.monotonic() + seconds
        _, token, chats = notifier.channels(cfg, env)
        while (remaining := deadline - time.monotonic()) > 0:
            if not token or remaining < 1:
                time.sleep(remaining)
                return
            if not self.menu_ready:
                self._set_menu(token)
            poll = int(min(25, remaining))
            try:
                updates = telegram_call(
                    token,
                    "getUpdates",
                    {"offset": int(self.state.get("telegram_offset", 0)), "timeout": poll, "allowed_updates": '["message"]'},
                    timeout=poll + 15,
                )
            except (OSError, RuntimeError, ValueError) as e:
                log(f"Telegram: couldn't read commands ({e})")
                time.sleep(min(remaining, 15))
                continue
            changed = False
            if updates:
                with self.state_lock:
                    self.state["telegram_offset"] = int(updates[-1].get("update_id", 0)) + 1
                    save_state(self.args.state, self.state)
            for update in updates:
                message = update.get("message") or {}
                chat = str((message.get("chat") or {}).get("id", ""))
                text = (message.get("text") or "").strip()
                if chat in chats and text.startswith("/"):
                    changed = self.handle(token, chat, text) or changed
            if changed:
                return

    def _set_menu(self, token: str) -> None:
        self.menu_ready = True
        commands = [{"command": c, "description": d} for c, d in BOT_COMMANDS]
        try:
            telegram_call(token, "setMyCommands", {"commands": json.dumps(commands)})
            log("Telegram: connected. Send /help to your bot to change alerts from your phone.")
        except (OSError, RuntimeError, ValueError) as e:
            log(f"Telegram: couldn't set the command menu ({e})")

    def handle(self, token: str, chat: str, text: str) -> bool:
        command, _, arg = text.partition(" ")
        command = command.split("@", 1)[0].lower()
        arg = arg.strip()
        log(f"Telegram command: {command} {arg}".rstrip())
        try:
            reply, changed = self.run_command(command, arg)
        except Exception as e:  # a bad command must never stop the alerts
            log(f"Telegram command failed: {type(e).__name__}: {e}")
            reply, changed = f"Sorry, that didn't work: {h(str(e))}", False
        for part in _chunks(reply):
            try:
                telegram_call(
                    token,
                    "sendMessage",
                    {"chat_id": chat, "text": part, "parse_mode": "HTML", "disable_web_page_preview": "true"},
                )
            except (OSError, RuntimeError, ValueError) as e:
                log(f"Telegram reply failed: {e}")
        return changed

    def run_command(self, command: str, arg: str) -> tuple[str, bool]:
        """Returns (reply HTML, whether config.toml changed)."""
        path = self.args.config
        cfg = load_config(path)  # fresh each time, so several commands in a row add up
        if command in ("/start", "/help"):
            return HELP_HTML, False
        snap = self.snapshot or fetch_snapshot()
        now = datetime.now(DHAKA)

        if command == "/status":
            return status_alert("Status", snap, Watch(cfg, snap), cfg, now, limit=15).html, False
        if command == "/movies":
            return movies_html(snap, cfg, now), False
        if command == "/branches":
            return branches_html(snap, cfg), False

        if command in ("/pause", "/resume"):
            on = command == "/resume"
            update_config(path, {("", "enabled"): on})
            if on:
                return "🔔 Alerts are <b>on</b>.", True
            return "🔕 Alerts are <b>paused</b>. Send /resume to turn them back on.", False

        if command == "/watch":
            if not arg:
                return "Which movie? e.g. <code>/watch Spider-Man</code>. /movies lists them.", False
            if any(norm(m) == norm(arg) for m in cfg["movies"]):
                return f"Already watching <b>{h(arg)}</b>.", False
            write_config_list(path, "movies", cfg["movies"] + [arg])
            return f"👀 Now watching <b>{h(arg)}</b>. Checking now...", True

        if command == "/unwatch":
            if not cfg["movies"]:
                return "You're watching every movie. Pick some with <code>/watch name</code>.", False
            keep = [] if arg.lower() == "all" else [m for m in cfg["movies"] if norm(m) != norm(arg)]
            if keep == cfg["movies"]:
                return f"That's not on your list. You're watching: {h(', '.join(cfg['movies']))}", False
            write_config_list(path, "movies", keep)
            if not keep:
                return "Removed. ⚠️ Your movie list is now empty, so you'll get alerts for <b>every</b> movie.", True
            return f"Removed. Still watching: {h(', '.join(keep))}. Checking now...", True

        if command == "/branch":
            if not arg:
                return "Which branch? e.g. <code>/branch BSC</code>. /branches lists the codes.", False
            if arg.lower() == "all":
                if not cfg["branches"]:
                    return "Already watching all branches.", False
                write_config_list(path, "branches", [])
                return "📍 Now watching <b>all branches</b>. Checking now...", True
            codes = resolve_branches(arg, snap)
            if not codes:
                return f"I don't know the branch <b>{h(arg)}</b>.\n\n{branches_html(snap, cfg)}", False
            current = {c for b in cfg["branches"] for c in resolve_branches(b, snap)}
            new = [c for c in codes if c not in current]
            if not new:
                return f"Already watching {h(', '.join(codes))}.", False
            write_config_list(path, "branches", cfg["branches"] + new)
            return f"📍 Added <b>{h(', '.join(new))}</b>. Checking now...", True

        if command == "/unbranch":
            if not cfg["branches"]:
                return "You're watching all branches. Add one with <code>/branch CODE</code>.", False
            drop = set(resolve_branches(arg, snap))
            keep = [b for b in cfg["branches"] if norm(b) != norm(arg) and not set(resolve_branches(b, snap)) & drop]
            if keep == cfg["branches"]:
                return f"That's not on your list. Branches: {h(', '.join(cfg['branches']))}", False
            write_config_list(path, "branches", keep)
            rest = ", ".join(keep) if keep else "all branches"
            return f"Removed. Now watching: <b>{h(rest)}</b>. Checking now...", True

        if command == "/format":
            value = arg.upper()
            if value in ("ANY", "ALL", "BOTH"):
                new_formats = []
            elif value in ("2D", "3D"):
                new_formats = [value]
            else:
                return "Use <code>/format 2D</code>, <code>/format 3D</code> or <code>/format any</code>.", False
            if [f.upper() for f in cfg["formats"]] == new_formats:
                return "That's already the setting.", False
            write_config_list(path, "formats", new_formats)
            return f"🎞 Format: <b>{h(value if new_formats else 'any')}</b>. Checking now...", True

        return "I don't know that command. /help lists them.", False


def single_instance(port: int = LOCK_PORT) -> socket.socket | None:
    """Hold a local port while running; None if another copy of the bot already holds it."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    try:
        sock.bind(("127.0.0.1", port))
    except OSError:
        sock.close()
        return None
    return sock


# --------------------------------------------------------------------------- commands


class Engine:
    """Runs the checks. The main loop calls check_now() on a timer and the app window calls it on demand."""

    def __init__(self, args):
        self.args = args
        self.lock = threading.RLock()  # guards state and notifier; held for a whole check
        self.state = load_state(args.state)
        self.notifier = Notifier()
        self.bot = TelegramBot(args, self.state, self.lock)
        self.cfg = load_config(args.config)
        self.snapshot: Snapshot | None = None
        self.halls: dict[str, dict] = {}  # hall names for the app's On sale page
        self._halls_at: float | None = None
        self.last_checked: datetime | None = None
        self.last_error = ""
        self.last_key: tuple | None = None
        self.quiet_keys: set[tuple] = set()  # watchlists set in the app: no "Watchlist updated" message

    def _send(self, alert: Alert, env: dict) -> None:
        self.notifier.send(alert, self.cfg, env)
        history = self.state.get("history", [])
        entry = {"at": datetime.now(DHAKA).isoformat(timespec="seconds"), "title": alert.title, "text": alert.toast, "url": alert.url}
        self.state["history"] = ([entry] + history)[:KEEP_HISTORY]

    def check_now(self) -> None:
        with self.lock:
            self._check()

    def _check(self) -> None:
        args, state = self.args, self.state
        try:
            self.cfg = load_config(args.config)  # edits to config.toml apply on the next check
        except (OSError, ValueError, TypeError) as e:
            log(f"config.toml has a problem ({e}); keeping the previous settings.")
        cfg = self.cfg
        env = load_env(args.env)
        now = datetime.now(DHAKA)
        failures = int(state.get("failures", 0))
        try:
            snap = fetch_snapshot()
            self.snapshot = self.bot.snapshot = snap
            watch = Watch(cfg, snap)
            baseline = not state.get("initialized")
            alerts = check(snap, state, watch, cfg, now)
            key = watch.key()
            if baseline or (not args.once and key != self.last_key and key not in self.quiet_keys):
                headline = "Star Cineplex alert is running" if self.last_key is None else "Watchlist updated"
                alerts.insert(0, status_alert(headline, snap, watch, cfg, now))
            if failures >= WARN_AFTER_FAILURES:
                alerts.insert(0, plain_alert("Star Cineplex alert is back online", "Checks are working again.", "✅"))
            self.last_key = key
            self.quiet_keys.discard(key)
            state["failures"] = 0
            if not cfg["enabled"]:
                alerts = []  # paused: remember what's new, but say nothing
            for alert in alerts:
                self._send(alert, env)
            _, token, _ = self.notifier.channels(cfg, env)
            if token:
                self.notifier.flush(token)
            email_key, _, _ = self.notifier.email_settings(cfg, env)
            if email_key:
                self.notifier.flush_email(email_key)
            matching = sum(1 for s in snap.shows if is_bookable(s, now) and watch.show_ok(s, snap))
            paused = "" if cfg["enabled"] else " (alerts paused)"
            log(f"Checked: {matching} matching show(s) on sale, {len(alerts)} alert(s) sent.{paused}")
            self.last_checked, self.last_error = now, ""
        except CHECK_ERRORS as e:
            failures += 1
            state["failures"] = failures
            self.last_error = f"{type(e).__name__}: {e}"
            log(f"Check failed ({failures} in a row): {self.last_error}")
            if failures == WARN_AFTER_FAILURES and cfg["enabled"]:
                body = f"{failures} checks in a row failed, so you may miss alerts. Last error: {e}"
                self._send(plain_alert("Star Cineplex alert can't reach the site", body, "⚠️"), env)
        save_state(args.state, state)

    def refresh_halls(self) -> None:
        """Hall names rarely change, so fetch them every few hours, or sooner if a show has a new hall."""
        if self.snapshot is None:
            return
        age = float("inf") if self._halls_at is None else time.monotonic() - self._halls_at
        unknown = any(s.get("hallId") not in self.halls for s in self.snapshot.shows)
        if age < (600 if unknown else HALLS_MAX_AGE):
            return
        try:
            halls = _expect_list(http_json(f"{API}/catalog/api/halls", timeout=15), "halls")
            self.halls = {hall["id"]: hall for hall in halls}
            self._halls_at = time.monotonic()
        except CHECK_ERRORS as e:  # only the page needs these: never let it affect the alerts
            log(f"Couldn't load hall names, will try again: {type(e).__name__}: {e}")

    def run(self) -> None:
        while True:
            self.check_now()
            self.refresh_halls()
            interval = self.cfg["interval_seconds"]
            failures = int(self.state.get("failures", 0))
            delay = interval if failures == 0 else min(interval * 2 ** min(failures, 4), 900)
            # Answers Telegram commands while waiting.
            self.bot.wait(delay, self.cfg, load_env(self.args.env), self.notifier)


def cmd_run(args) -> int:
    lock = single_instance()
    if lock is None:
        log("The bot is already running (in another window, the app or the startup task). Stop that copy first.")
        return 1
    engine = Engine(args)
    if args.once:
        engine.check_now()
        lock.close()
        return 0 if engine.state.get("failures", 0) == 0 else 1
    log("Star Cineplex alert started. Leave this window open; press Ctrl+C to stop.")
    engine.run()
    return 0


def cmd_list(args) -> int:
    cfg = load_config(args.config)
    snap = fetch_snapshot()
    now = datetime.now(DHAKA)
    watch = Watch(cfg, snap)
    on_sale = Counter(s["movieId"] for s in snap.shows if is_bookable(s, now))
    days = sorted({s["date"] for s in snap.shows})

    print("Branches (use the code in config.toml -> branches):")
    for v in sorted(snap.venues.values(), key=venue_code):
        mark = "*" if watch.venue_ids is not None and v["id"] in watch.venue_ids else " "
        print(f" {mark} {v.get('shortCode') or '-':<4} {venue_name(v)}")

    def row(m: dict) -> str:
        mark = "*" if watch.movie_terms and watch.movie_ok(m) else " "
        n = on_sale.get(m["id"], 0)
        return f" {mark} {movie_title(m)}" + (f"  [{n} show(s) bookable now]" if n else "")

    showing = [m for m in snap.movies.values() if m.get("isNowShowing") or on_sale.get(m["id"])]
    coming = [m for m in snap.movies.values() if m not in showing]
    print(f"\nNow showing (shows listed for {', '.join(days) or 'no dates'}):")
    for m in sorted(showing, key=lambda m: (-on_sale.get(m["id"], 0), movie_title(m))):
        print(row(m))
    print("\nComing soon:")
    for m in sorted(coming, key=lambda m: (_release_date(m) or "9999", movie_title(m))):
        print(f"{row(m)}  ({_release_note(m)})")
    print(f"\nYour watchlist: {watch.describe(snap)}   (* = matches)")
    if watch.unknown_branches:
        print(f"Unknown branch in config.toml: {', '.join(watch.unknown_branches)}")
    return 0


def cmd_test_notify(args) -> int:
    cfg = load_config(args.config)
    env = load_env(args.env)
    notifier = Notifier()
    desktop, token, chats = notifier.channels(cfg, env)
    email_key, sender, to = notifier.email_settings(cfg, env)
    log(
        f"Channels: desktop={'on' if desktop else 'off'}, "
        f"telegram={'on (' + str(len(chats)) + ' chat)' if token else 'off'}, "
        f"email={'on (' + ', '.join(to) + ', from ' + sender + ')' if email_key else 'off'}"
    )
    notifier.send(
        plain_alert("Test alert from your Star Cineplex bot", "If you can read this, alerts will reach you here.", "🔔"),
        cfg,
        env,
    )
    if notifier.pending or notifier.email_pending or notifier.email_failed:
        return 1
    return 0


def cmd_telegram_setup(args) -> int:
    env = load_env(args.env)
    token = env.get("TELEGRAM_BOT_TOKEN")
    if not token:
        print(
            "No TELEGRAM_BOT_TOKEN yet.\n"
            "  1. In Telegram, open @BotFather, send /newbot and follow the steps.\n"
            f"  2. Paste the token it gives you into {args.env} as TELEGRAM_BOT_TOKEN=...\n"
            "  3. Open your new bot in Telegram and tap Start.\n"
            "  4. Run this command again."
        )
        return 1
    me = telegram_call(token, "getMe")
    print(f"Bot found: @{me.get('username')}")
    chats: dict[str, str] = {}
    for update in telegram_call(token, "getUpdates", {"timeout": 0}):
        for key in ("message", "edited_message", "channel_post", "my_chat_member"):
            chat = (update.get(key) or {}).get("chat")
            if chat:
                name = chat.get("title") or " ".join(filter(None, [chat.get("first_name"), chat.get("last_name")]))
                chats[str(chat["id"])] = name or chat.get("username") or chat.get("type", "")
    if not chats:
        print(f"No messages yet. Open https://t.me/{me.get('username')} in Telegram, tap Start, then run this again.")
        return 1
    for cid, name in chats.items():
        print(f"  chat id {cid}  ({name})")
    if not env.get("TELEGRAM_CHAT_ID"):
        if len(chats) == 1:
            cid = next(iter(chats))
            set_env_value(args.env, "TELEGRAM_CHAT_ID", cid)
            print(f"Saved TELEGRAM_CHAT_ID={cid} to {args.env.name}.")
        else:
            print(f"Several chats found: put the one(s) you want in {args.env.name} as TELEGRAM_CHAT_ID= (comma-separated).")
            return 1
    return cmd_test_notify(args)


def setup_output() -> None:
    if sys.stdout is None or Path(sys.executable).stem.lower() == "pythonw":  # hidden: log to a file
        sys.stdout = sys.stderr = open(HERE / "cineplex_alert.log", "a", encoding="utf-8", buffering=1)
    elif hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")


def main(argv: list[str] | None = None) -> int:
    setup_output()
    parser = argparse.ArgumentParser(description="Alerts you when Star Cineplex tickets go on sale.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="run one check and exit")
    mode.add_argument("--list", action="store_true", help="show branch codes, movies and what's on sale")
    mode.add_argument("--test-notify", action="store_true", help="send a test alert to every channel")
    mode.add_argument("--telegram-setup", action="store_true", help="find your Telegram chat id and test it")
    parser.add_argument("--config", type=Path, default=HERE / "config.toml", help=argparse.SUPPRESS)
    parser.add_argument("--env", type=Path, default=HERE / ".env", help=argparse.SUPPRESS)
    parser.add_argument("--state", type=Path, default=HERE / "state.json", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    try:
        if args.list:
            return cmd_list(args)
        if args.test_notify:
            return cmd_test_notify(args)
        if args.telegram_setup:
            return cmd_telegram_setup(args)
        return cmd_run(args)
    except KeyboardInterrupt:
        log("Stopped.")
        return 0
    except (tomllib.TOMLDecodeError, RuntimeError) as e:
        log(f"Error: {e}")
        return 1
    except CHECK_ERRORS as e:
        log(f"Network error, please try again: {type(e).__name__}: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
