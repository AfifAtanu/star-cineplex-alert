#!/usr/bin/env python3
"""Star Cineplex Alert, the app.

  pythonw cineplex_app.py                open the app window (starts the checker if needed)
  pythonw cineplex_app.py --background   just the checker, no window (what runs at login)

The checker is the bot in cineplex_alert.py. This file adds a small web server that only
this PC can reach (127.0.0.1) and shows app.html in its own window. Closing the window
doesn't stop the alerts.
"""

from __future__ import annotations

import argparse
import copy
import ctypes
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
import xml.etree.ElementTree as ET
from collections import Counter
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import cineplex_alert as bot

HERE = Path(__file__).resolve().parent
APP_PORT = 47816
TASK_NAME = "Star Cineplex Alert"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
CHANNELS = ("desktop", "telegram", "email")
ALERT_TYPES = tuple(bot.DEFAULT_CONFIG["alerts"])
ENV_KEYS = ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "RESEND_API_KEY", "EMAIL_TO", "EMAIL_FROM")
MAX_BODY = 64 * 1024


class UserError(Exception):
    """A problem to show in the app as is."""


# --------------------------------------------------------------------------- start with Windows


def startup_enabled(task: str) -> bool | None:
    """True/False, or None if install-startup.ps1 hasn't been run."""
    result = subprocess.run(
        ["schtasks", "/query", "/tn", task, "/xml"], capture_output=True, creationflags=NO_WINDOW, timeout=20
    )
    if result.returncode != 0:
        return None
    text = result.stdout.decode("utf-8", errors="replace")
    root = ET.fromstring(re.sub(r"^.*?<Task", "<Task", text, count=1, flags=re.S))
    enabled = root.find("{*}Settings/{*}Enabled")
    return enabled is None or (enabled.text or "").strip().lower() != "false"


def set_startup(task: str, on: bool) -> None:
    result = subprocess.run(
        ["schtasks", "/change", "/tn", task, "/enable" if on else "/disable"],
        capture_output=True,
        text=True,
        errors="replace",
        creationflags=NO_WINDOW,
        timeout=20,
    )
    if result.returncode != 0:
        raise UserError(f"Windows didn't allow that change: {(result.stderr or result.stdout).strip()}")


# --------------------------------------------------------------------------- shared with the phone version (cineplex_cloud.py)


def hall_view(show: dict, halls: dict) -> dict:
    hall = halls.get(show.get("hallId")) or {}
    tier = str(hall.get("tier") or "")
    name = bot._lang(hall.get("name"), "Hall not named")
    # "Hall 6 (Atmos)" with class Atmos: the class is shown separately
    name = re.sub(rf"\s*\({re.escape(tier)}\)$", "", name, flags=re.I) if tier else name
    return {"hall": name, "tier": tier, "hall_seats": hall.get("capacity") or show.get("totalSeats")}


def site_view(cfg: dict, snap: bot.Snapshot, halls: dict, now: datetime) -> dict:
    """Movies, branches, days and matching shows, as the page needs them."""
    out: dict = {}
    watch = bot.Watch(cfg, snap)
    bookable = sorted((s for s in snap.shows if bot.is_bookable(s, now)), key=bot.show_start)
    per_movie = Counter(s["movieId"] for s in bookable)
    out["open_days"] = sorted({s["date"] for s in bookable})
    out["movies"] = [
        {
            "id": m["id"],
            "title": bot.movie_title(m),
            "poster": m.get("posterUrl") or "",
            "shows": per_movie.get(m["id"], 0),
            "showing": bool(m.get("isNowShowing")),
            "release": bot._release_date(m),
            "on": bool(watch.movie_terms) and watch.movie_ok(m),
        }
        for m in sorted(
            snap.movies.values(),
            key=lambda m: (
                -per_movie.get(m["id"], 0),
                not m.get("isNowShowing"),
                bot._release_date(m) or "9999",
                bot.movie_title(m),
            ),
        )
    ]
    out["unlisted"] = [
        t for t in watch.movie_terms if not any(watch.term_matches(t, m) for m in snap.movies.values())
    ]
    out["branches"] = [
        {
            "code": bot.venue_code(v),
            "name": bot.venue_name(v),
            "city": v.get("cityName") or "Other",
            "on": watch.venue_ids is not None and v["id"] in watch.venue_ids,
        }
        for v in sorted(snap.venues.values(), key=bot.venue_name)
    ]
    out["shows"] = [
        {
            "movie": bot.movie_title(snap.movies[s["movieId"]]),
            "branch": bot.venue_name(snap.venues[s["venueId"]]),
            "code": bot.venue_code(snap.venues[s["venueId"]]),
            **hall_view(s, halls),
            "date": s["date"],
            "time": bot.fmt_time(bot.show_start(s)),
            "format": s.get("format") or "",
            "seats": s.get("availableSeats"),
            "url": bot.seats_url(s),
        }
        for s in bookable
        if watch.show_ok(s, snap)
    ]
    return out


def read_settings(body: dict) -> dict[tuple[str, str], object]:
    """Check the settings a page sent, in the form update_config() takes."""
    changes: dict[tuple[str, str], object] = {}
    for key, value in body.items():
        if key == "enabled" and isinstance(value, bool):
            changes["", key] = value
        elif key in ("movies", "branches", "dates") and value == []:
            changes["", key] = []  # "all"; picking single ones goes through pick()
        elif key == "formats" and value in ([], ["2D"], ["3D"]):
            changes["", key] = value
        elif key == "interval_seconds" and value in (30, 60, 120, 300, 600):
            changes["", key] = value
        elif key in ("alerts", "notify") and isinstance(value, dict):
            allowed = ALERT_TYPES if key == "alerts" else CHANNELS
            for name, on in value.items():
                if name not in allowed or not isinstance(on, bool):
                    raise UserError(f"Unknown setting: {key}.{name}")
                changes[key, name] = on
        else:
            raise UserError(f"Unknown setting: {key}")
    return changes


def hide_branches(cfg: dict, snap: bot.Snapshot | None, body: dict) -> list[str]:
    codes, hide = body.get("codes"), body.get("hide")
    known = {bot.venue_code(v) for v in snap.venues.values()} if snap else set()
    if not isinstance(codes, list) or not isinstance(hide, bool) or not all(c in known for c in codes):
        raise UserError("Unknown branch.")
    hidden = set(cfg["hide_branches"])
    return sorted(hidden | set(codes) if hide else hidden - set(codes))


def pick(cfg: dict, snap: bot.Snapshot | None, body: dict) -> tuple[str, list[str]]:
    """Tick or untick one movie, branch or day. Returns the list's name and its new contents."""
    kind, value, on = body.get("kind"), str(body.get("value") or "").strip()[:200], bool(body.get("on"))
    if not value:
        raise UserError("Nothing to add.")
    if kind == "movies":
        new, what = _pick_movie(cfg, snap, value, on), "movie"
    elif kind == "branches":
        if not snap:
            raise UserError("Still loading the branch list. Try again in a moment.")
        codes = {bot.venue_code(v): vid for vid, v in snap.venues.items()}
        if value not in codes:
            raise UserError(f"Unknown branch: {value}")
        current = bot.Watch(cfg, snap).venue_ids or set()
        new = [c for c in sorted(codes) if (on if c == value else codes[c] in current)]
        what = "branch"
    elif kind == "dates":
        try:
            day = datetime.strptime(value, "%Y-%m-%d").date().isoformat()
        except ValueError:
            raise UserError("That isn't a valid date.") from None
        today = datetime.now(bot.DHAKA).date().isoformat()
        if on and day < today:
            raise UserError("That day has already passed.")
        keep = {d for d in cfg["dates"] if d >= today and d != day}
        new, what = sorted(keep | ({day} if on else set())), "day"
    else:
        raise UserError("Unknown list.")
    if not new:  # an empty list means "everything", which is not what unticking the last one says
        raise UserError(f"Keep at least one {what}, or switch back to all.")
    return kind, new


def _pick_movie(cfg: dict, snap: bot.Snapshot | None, value: str, on: bool) -> list[str]:
    terms = cfg["movies"]
    movie = snap.movies.get(value) if snap else None
    if movie is None:  # typed by name: a movie that isn't on the site yet
        if not bot.norm(value):
            raise UserError("Type a movie name.")
        keep = [t for t in terms if bot.norm(t) != bot.norm(value)]
        return keep + [value] if on else keep
    matches = bot.Watch.term_matches
    if on:
        return terms if any(matches(t, movie) for t in terms) else terms + [bot.movie_title(movie)]
    dropped = [t for t in terms if matches(t, movie)]
    new = [t for t in terms if t not in dropped]
    # A broad word like "avatar" may have covered other movies too: keep those ticked.
    for other in snap.movies.values():
        if other["id"] != value and any(matches(t, other) for t in dropped):
            title = bot.movie_title(other)
            if not matches(title, movie) and not any(matches(t, other) for t in new):
                new.append(title)
    return new


# --------------------------------------------------------------------------- what the window asks for


class App:
    def __init__(self, engine: bot.Engine, task: str):
        self.engine = engine
        self.args = engine.args
        self.task = task
        self.check_queued = threading.Event()
        self.startup = startup_enabled(task) if sys.platform == "win32" else None

    # ---- reading

    def state(self) -> dict:
        cfg = bot.load_config(self.args.config)
        env = bot.load_env(self.args.env)
        engine, snap = self.engine, self.engine.snapshot
        now = datetime.now(bot.DHAKA)
        out = {
            "today": now.date().isoformat(),
            "checked": engine.last_checked.isoformat() if engine.last_checked else None,
            "error": engine.last_error,
            "startup": self.startup,
            "settings": {k: cfg[k] for k in ("enabled", "movies", "branches", "formats", "dates", "hide_branches", "interval_seconds")}
            | {"alerts": {k: bool(cfg["alerts"].get(k)) for k in ALERT_TYPES}}
            | {"notify": {k: bool(cfg["notify"].get(k)) for k in CHANNELS}},
            # Secrets never go to the window, only whether they're filled in.
            "connections": {
                "telegram": bool(env.get("TELEGRAM_BOT_TOKEN") and env.get("TELEGRAM_CHAT_ID")),
                "email": bool(env.get("RESEND_API_KEY") and env.get("EMAIL_TO")),
                "saved": [k for k in ENV_KEYS if env.get(k)],
                "email_to": env.get("EMAIL_TO", ""),
                "email_from": env.get("EMAIL_FROM", ""),
                "chat_id": env.get("TELEGRAM_CHAT_ID", ""),
            },
            "history": list(engine.state.get("history", [])),
            "movies": [],
            "branches": [],
            "shows": [],
            "open_days": [],
            "unlisted": [],
            "ready": snap is not None,
        }
        if snap is None:
            return out

        return out | site_view(cfg, snap, engine.halls, now)

    # ---- changing

    def _save(self, changes: dict) -> None:
        with bot.CONFIG_LOCK:
            cfg = bot.load_config(self.args.config)
            for (section, key), value in changes.items():
                (cfg[section] if section else cfg)[key] = value
            if self.engine.snapshot:  # the window shows the change, so no "Watchlist updated" message
                self.engine.quiet_keys.add(bot.Watch(cfg, self.engine.snapshot).key())
            bot.update_config(self.args.config, changes)
        self.check_soon()

    def check_soon(self) -> None:
        """Check in the background. Clicks in quick succession share one check."""

        def work() -> None:
            with self.engine.lock:
                self.check_queued.clear()  # a change from here on needs a check of its own
                self.engine.check_now()

        if not self.check_queued.is_set():
            self.check_queued.set()
            threading.Thread(target=work, daemon=True).start()

    def settings(self, body: dict) -> None:
        changes = read_settings(body)
        if changes:
            self._save(changes)

    def hide(self, body: dict) -> None:
        """Hide or show branches on the On sale page. Alerts don't change."""
        with bot.CONFIG_LOCK:
            hidden = hide_branches(bot.load_config(self.args.config), self.engine.snapshot, body)
            bot.update_config(self.args.config, {("", "hide_branches"): hidden})

    def pick(self, body: dict) -> None:
        with bot.CONFIG_LOCK:
            kind, new = pick(bot.load_config(self.args.config), self.engine.snapshot, body)
            self._save({("", kind): new})

    def connection(self, body: dict) -> None:
        for key, value in body.items():
            if key not in ENV_KEYS or not isinstance(value, str) or not value.isprintable() or len(value) > 500:
                raise UserError("That value can't be saved.")
        for key, value in body.items():
            bot.set_env_value(self.args.env, key, value.strip())

    def test(self, body: dict) -> None:
        channel = body.get("channel")
        cfg = copy.deepcopy(bot.load_config(self.args.config))
        cfg["notify"] = {c: c == channel for c in CHANNELS}
        env = bot.load_env(self.args.env)
        alert = bot.plain_alert("Test alert from Star Cineplex Alert", "This is where your ticket alerts will arrive.", "🔔")
        notifier = bot.Notifier()
        try:
            if channel == "desktop":
                bot.desktop_toast(alert.title, alert.toast, alert.url)
            elif channel == "telegram":
                _, token, chats = notifier.channels(cfg, env)
                if not token:
                    raise UserError("Add your Telegram bot token and chat id first.")
                for chat in chats:
                    bot.telegram_call(token, "sendMessage", {"chat_id": chat, "text": alert.html, "parse_mode": "HTML"})
            elif channel == "email":
                key, sender, to = notifier.email_settings(cfg, env)
                if not key:
                    raise UserError("Add your Resend key and email address first.")
                payload = {"from": sender, "to": to, "subject": alert.title, "html": bot.email_html(alert), "text": alert.text}
                bot.resend_send(key, payload, str(bot.uuid.uuid4()))
            else:
                raise UserError("Unknown channel.")
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as e:
            raise UserError(f"The test didn't go through: {e}") from None

    def set_startup(self, body: dict) -> None:
        set_startup(self.task, bool(body.get("on")))
        self.startup = startup_enabled(self.task)

    @staticmethod
    def open_link(body: dict) -> None:
        url = str(body.get("url") or "")
        if not url.startswith(bot.SITE + "/"):
            raise UserError("Only starcineplex.com links can be opened.")
        webbrowser.open(url)

    def quit(self) -> None:
        def stop() -> None:
            time.sleep(0.5)  # let the reply reach the window
            self.engine.lock.acquire(timeout=10)  # don't cut off a check that is saving
            bot.log("Quit from the app.")
            os._exit(0)

        threading.Thread(target=stop, daemon=True).start()


# --------------------------------------------------------------------------- local web server


class Server(ThreadingHTTPServer):
    allow_reuse_address = False  # on Windows, True would let two copies share the port
    daemon_threads = True

    def __init__(self, port: int, app: App):
        self.app = app
        super().__init__(("127.0.0.1", port), Handler)


class Handler(BaseHTTPRequestHandler):
    server: Server
    timeout = 60

    def log_message(self, *args) -> None:
        pass

    def reply(self, status: int, body: bytes, kind: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'self'; "
            "img-src 'self' https://cdn.kichole.com; frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
        )
        self.end_headers()
        self.wfile.write(body)

    def json(self, data: dict, status: int = 200) -> None:
        self.reply(status, json.dumps(data, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def allowed(self) -> bool:
        """Only our own window: other websites open in the browser must not reach the settings."""
        port = self.server.server_address[1]
        if self.headers.get("Host") in (f"127.0.0.1:{port}", f"localhost:{port}"):
            return True
        self.json({"error": "forbidden"}, 403)
        return False

    def do_GET(self) -> None:
        if not self.allowed():
            return
        if self.path == "/":
            self.reply(200, (HERE / "app.html").read_bytes(), "text/html; charset=utf-8")
        elif self.path in ("/app.ico", "/favicon.ico"):
            self.reply(200, (HERE / "app.ico").read_bytes(), "image/x-icon")
        elif self.path == "/api/ping":
            self.json({"app": TASK_NAME})
        elif self.path == "/api/state":
            self.run(lambda: None)
        else:
            self.json({"error": "not found"}, 404)

    def do_POST(self) -> None:
        if not self.allowed():
            return
        # Browsers won't send a custom header cross-site without a preflight, which we never answer.
        if self.headers.get("X-Cineplex-App") != "1":
            self.json({"error": "forbidden"}, 403)
            return
        app = self.server.app
        actions = {
            "/api/settings": app.settings,
            "/api/pick": app.pick,
            "/api/hide": app.hide,
            "/api/connection": app.connection,
            "/api/test": app.test,
            "/api/startup": app.set_startup,
            "/api/open": app.open_link,
            "/api/check": lambda body: app.engine.check_now(),
            "/api/quit": lambda body: app.quit(),
        }
        action = actions.get(self.path)
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if action is None or not 0 <= length <= MAX_BODY:
                raise ValueError
            body = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(body, dict):
                raise ValueError
        except ValueError:
            self.json({"error": "bad request"}, 400)
            return
        self.run(lambda: action(body))

    def run(self, action) -> None:
        """Do it, then answer with the fresh state."""
        try:
            action()
            result, status = self.server.app.state(), 200
        except UserError as e:
            result, status = {"error": str(e)}, 400
        except bot.tomllib.TOMLDecodeError as e:
            result, status = {"error": f"config.toml has a typo: {e}"}, 500
        except Exception as e:  # show it in the window rather than dropping the connection
            bot.log(f"App request failed: {type(e).__name__}: {e}")
            result, status = {"error": f"Something went wrong: {e}"}, 500
        self.json(result, status)


# --------------------------------------------------------------------------- starting up


def run_background(args) -> int:
    lock = bot.single_instance(args.lock_port)
    if lock is None:
        bot.log("The bot is already running. Stop that copy first.")
        return 1
    engine = bot.Engine(args)
    try:
        server = Server(args.port, App(engine, args.task))
    except OSError as e:
        bot.log(f"The app window is unavailable (port {args.port}: {e}). Alerts still work.")
    else:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        bot.log(f"App ready at http://127.0.0.1:{args.port}")
    bot.log("Star Cineplex alert started in the background.")
    engine.run()
    return 0


def is_up(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/ping", timeout=2) as resp:
            return json.load(resp).get("app") == TASK_NAME
    except (OSError, ValueError, AttributeError):
        return False


def start_background(args) -> bool:
    """Start the checker, through the startup task if there is one so Windows restarts it after a crash."""
    if subprocess.run(["schtasks", "/run", "/tn", args.task], capture_output=True, creationflags=NO_WINDOW).returncode == 0:
        if wait_until_up(args.port, 15):
            return True
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    subprocess.Popen(
        [str(pythonw if pythonw.exists() else sys.executable), str(HERE / "cineplex_app.py"), "--background"],
        cwd=HERE,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=NO_WINDOW | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
    )
    return wait_until_up(args.port, 15)


def wait_until_up(port: int, seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if is_up(port):
            return True
        time.sleep(0.3)
    return False


def open_window(port: int) -> None:
    url = f"http://127.0.0.1:{port}/"
    roots = [os.environ.get(v) for v in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA")]
    for exe in (r"Microsoft\Edge\Application\msedge.exe", r"Google\Chrome\Application\chrome.exe"):
        for path in [Path(root) / exe for root in roots if root] + [Path(shutil.which(Path(exe).name) or "")]:
            if path.is_file():
                subprocess.Popen([str(path), f"--app={url}", "--window-size=1120,860"])
                return
    webbrowser.open(url)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Star Cineplex Alert app")
    parser.add_argument("--background", action="store_true", help="run the checker without opening a window")
    parser.add_argument("--config", type=Path, default=HERE / "config.toml", help=argparse.SUPPRESS)
    parser.add_argument("--env", type=Path, default=HERE / ".env", help=argparse.SUPPRESS)
    parser.add_argument("--state", type=Path, default=HERE / "state.json", help=argparse.SUPPRESS)
    parser.add_argument("--port", type=int, default=APP_PORT, help=argparse.SUPPRESS)
    parser.add_argument("--lock-port", type=int, default=bot.LOCK_PORT, help=argparse.SUPPRESS)
    parser.add_argument("--task", default=TASK_NAME, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    args.once = False
    if args.background:
        bot.setup_output()
        try:
            return run_background(args)
        except KeyboardInterrupt:
            return 0
        except Exception as e:
            bot.log(f"Stopped by an error: {type(e).__name__}: {e}")
            raise
    if is_up(args.port) or start_background(args):
        open_window(args.port)
        return 0
    message = (
        "The alert checker didn't start.\n\nAn older copy may still be running. Run install-startup.ps1 again "
        "to replace it, or look at the end of cineplex_alert.log for the reason."
    )
    ctypes.windll.user32.MessageBoxW(None, message, TASK_NAME, 0x30)
    return 1


if __name__ == "__main__":
    sys.exit(main())
