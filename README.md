# Star Cineplex ticket alert

Alerts you the moment tickets go on sale at [Star Cineplex](https://starcineplex.com) for the movies and branches you pick. Alerts arrive as a Windows notification and, if you set it up, a Telegram message with a direct link to seat selection for each show.

This started from [m4hi2/cineTicketAlert](https://github.com/m4hi2/cineTicketAlert). The API that project used (`cineplex-web-api.cineplexbd.com`) no longer exists: it now redirects to the new site. The new starcineplex.com loads its schedule from a public feed at `api.kichole.com`, and this bot reads that feed. It needs no login and no Star Cineplex account.

It only alerts. It never books or pays for anything: you pick seats and pay on the site yourself.

## What you get alerted about

- **New day on sale.** The latest bookable day for a movie you watch moves later, for example 25 Dec opens when 24 Dec was the furthest day on sale (the "ticket drop"). The alert names the new day and lists only its shows, grouped by branch, each time linking to its seat page. A movie's very first tickets get a "Tickets on sale" alert.
- **More shows added** (off by default, `extra_shows` in `config.toml`). The site keeps adding shows to days already on sale; turn this on to hear about those too.
- **New movie listed.** A movie on your watchlist is added to the site.
- **Now showing.** A watched movie moves from Coming Soon to Now Showing.
- **Bot trouble.** After 10 failed checks in a row (site down or changed) you get one warning, and another message when checks work again.

On its very first run the bot remembers everything already on sale and sends one "running" summary instead of a flood of alerts. After that, only new things trigger alerts.

## Setup

Needs Python 3.11 or newer and nothing else (no `pip install`).

1. **Choose what to watch.** Edit [config.toml](config.toml). To see branch codes and every current movie:

   ```powershell
   python cineplex_alert.py --list
   ```

2. **Telegram (optional, but it's how alerts reach your phone).**
   1. In Telegram, open **@BotFather**, send `/newbot`, and follow the steps. It gives you a token.
   2. Copy `.env.example` to `.env` and paste the token after `TELEGRAM_BOT_TOKEN=`.
   3. Open your new bot in Telegram and tap **Start**.
   4. Run this. It finds your chat id, saves it to `.env`, and sends you a test message:

      ```powershell
      python cineplex_alert.py --telegram-setup
      ```

   To alert friends too, add the bot to a Telegram group, send a message there, and run `--telegram-setup` again. It lists the group's chat id; put several ids in `.env`, separated by commas.

3. **Test the alerts:**

   ```powershell
   python cineplex_alert.py --test-notify
   ```

4. **Start it** and leave the window open:

   ```powershell
   python cineplex_alert.py
   ```

Edits to `config.toml` apply on the next check, without a restart.

## Changing alerts from Telegram

Once Telegram is set up, message your bot to change what it watches. Changes take effect at once, and the bot replies with what's on sale now. It only answers the chat ids in `.env` and ignores everyone else.

| Command | What it does |
| --- | --- |
| `/status` | What it's watching, plus matching shows on sale now with booking links |
| `/watch Spider-Man` | Add a movie (part of the title is enough) |
| `/unwatch Spider-Man` | Remove a movie |
| `/branch BSC` | Add a branch by code or name (`/branch uttara` works too) |
| `/branch all` | Watch every branch |
| `/unbranch BSC` | Remove a branch |
| `/format 3D` | Only 3D (or `2D`, or `any`) |
| `/movies` | What's on sale now and what's coming soon |
| `/branches` | Branch codes |
| `/help` | The command list |

These commands edit `config.toml`, so the file always shows the current settings.

## Keeping it running

The bot alerts only while it runs and the PC is awake. Only one copy runs at a time: a second copy exits with "already running".

`install-startup.ps1` makes the bot start hidden every time you log in to Windows, and starts it right away. It's a Task Scheduler task named **Star Cineplex Alert**. It keeps running on battery and restarts itself if it crashes. Stop any copy running in a terminal first (Ctrl+C), then:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File "D:\Aert for cineplex\install-startup.ps1"
```

The hidden copy writes its log to `cineplex_alert.log`. To manage it:

```powershell
Stop-ScheduledTask -TaskName 'Star Cineplex Alert'
```

```powershell
Start-ScheduledTask -TaskName 'Star Cineplex Alert'
```

```powershell
Unregister-ScheduledTask -TaskName 'Star Cineplex Alert' -Confirm:$false
```

Restart the task (stop, then start) after changing `cineplex_alert.py`. Changes to `config.toml` and `.env` are picked up automatically.

## Files

| File | What it is |
| --- | --- |
| `cineplex_alert.py` | The bot |
| `config.toml` | What to watch, how often, which channels |
| `.env` | Your Telegram token and chat id (private, created by you) |
| `state.json` | What the bot has already seen (created automatically; delete it to start fresh) |
| `install-startup.ps1` | Sets up the hidden start-at-login task |
| `cineplex_alert.log` | Log of the hidden copy |

## How it works

Every `interval_seconds` (default 60) the bot fetches three JSON lists from `api.kichole.com`, about 40 KB in total with gzip:

- `/catalog/api/venues`: the 9 branches
- `/catalog/api/movies`: every listed movie, with Now Showing / Coming Soon flags
- `/inventory/api/shows`: every show currently published, usually today and tomorrow

A show counts as bookable when the site would sell it online: status "Selling", seats left, and before the online cutoff (60 minutes before start). For each watched movie the bot remembers the furthest day ever on sale (`latest_day` in `state.json`); a bookable show on a later day is a new ticket drop. Changing the watchlist resets this without alerting, since the "Watchlist updated" message already lists what's on sale.

If Star Cineplex changes its site again, the bot starts logging "Check failed" and warns you after 10 failures in a row.
