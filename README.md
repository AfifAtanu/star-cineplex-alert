# Star Cineplex ticket alert

Get a message the moment tickets go on sale at [Star Cineplex](https://starcineplex.com), with links straight to seat selection. Choose your movies, branches and show days.

## Get it

**On a phone, or any device with Telegram:** the bot isn't open to the public yet. Its link will be here.
<!-- When your bot is running, replace the line above with:
**On a phone, or any device with Telegram:** [**Open in Telegram**](https://t.me/YOUR_BOT) and tap **Start**.
-->

**On a Windows PC:** [**Download the ZIP**](https://github.com/AfifAtanu/star-cineplex-alert/archive/refs/heads/main.zip), right-click it and choose **Extract All**, then double-click **Install.cmd** in the new folder. Windows may warn that the file came from the internet.

| | Telegram | Windows app |
| --- | --- | --- |
| Alerts arrive | On every device with your Telegram | On the PC, and by Telegram or email if you set them up |
| Works when your PC is off | Yes | No |
| Set up | Tap Start | Download and install |

It only alerts. It never books or pays for anything: you pick seats and pay on the site yourself. This is an unofficial project, not connected to Star Cineplex.

**Privacy.** The Telegram version keeps your chat id, your alert settings and your last 30 alerts. Send `/stop` to delete them.

## The Windows app

**Install.cmd** installs Python first if the PC doesn't have it. Put the folder where you want to keep it before installing, because the app runs from there. If you move it, run **Install.cmd** again. It also replaces any older copy.

After that it checks in the background whenever you're logged in. Open **Star Cineplex Alert** from the Start menu or desktop to:

- turn all alerts on or off
- choose all movies or only some, including ones not listed yet
- choose all branches or only some
- choose any day, or only certain show days
- choose which events alert you, and whether they arrive on this PC, on Telegram or by email (each has a Test button)
- see what's on sale now by day, movie, location and hall, and hide locations you never go to
- see the alerts already sent

Changes save as you click. Closing the window keeps alerts running; **Quit** stops them until you open the app again or log in again. The window is only reachable from this PC.

## Run the Telegram version for everyone

One bot checks the schedule for everybody, and each person chooses their own alerts in Telegram. It runs on the free plans of [Vercel](https://vercel.com) and [Supabase](https://supabase.com), so there's no server to look after. Supabase stores everyone's settings and wakes the bot once a minute.

1. **Make a new Telegram bot.** Open **@BotFather**, send `/newbot` and copy the token. Don't reuse the bot from your Windows app: two programs can't share one.
2. **Make the database.** Create a Supabase project, open its SQL Editor and run [supabase/schema.sql](supabase/schema.sql).
3. **Put the bot on Vercel.** Import this repository as a new project. Before you press Deploy, add these environment variables:

   | Name | Value |
   | --- | --- |
   | `BOT_TOKEN` | The token from @BotFather |
   | `SUPABASE_URL` | `https://YOUR-PROJECT.supabase.co` |
   | `SUPABASE_KEY` | A **secret** key from Supabase, under Project Settings > API Keys |

4. **Start the checks.** In [supabase/schedule.sql](supabase/schedule.sql), put your Vercel address in the last line, then run the file in Supabase. Within a minute the bot connects itself to Telegram and sets up its menu.
5. **Open the bot and tap Start** before you share the link. The first person to start it is the one told if checks stop working, and can send `/people` to see how many use it.

Every push to `main` updates the live bot. The bot token and the secret key belong only in Vercel, never in this repository.

- **Is it checking?** Vercel shows each check under the project's Logs.
- **Changed the address?** Run the last line of `schedule.sql` again with the new one.
- **Free plan limits.** Vercel's free plan is for personal, non-commercial use and pauses a project that goes over its limits. Supabase pauses free projects it considers inactive; the check every minute should prevent that, but it isn't guaranteed.

## What you get alerted about

- **New day on sale.** The latest bookable day for a movie you watch moves later, for example 25 Dec opens when 24 Dec was the furthest day on sale (the "ticket drop"). The alert names the new day and lists only its shows, grouped by branch, each time linking to its seat page. A movie's very first tickets get a "Tickets on sale" alert.
- **More shows added** (off by default, `extra_shows` in `config.toml`). The site keeps adding shows to days already on sale; turn this on to hear about those too.
- **New movie listed.** A movie on your watchlist is added to the site.
- **Now showing.** A watched movie moves from Coming Soon to Now Showing.
- **Bot trouble.** After 10 failed checks in a row (site down or changed) you get one warning, and another message when checks work again.

On its very first run the bot remembers everything already on sale and sends one "running" summary instead of a flood of alerts. After that, only new things trigger alerts.

## Setup without the app

Everything the Windows app does can also be done by hand.

Needs Python 3.11 or newer and nothing else (no `pip install`).

1. **Choose what to watch.** Copy [config.example.toml](config.example.toml) to `config.toml` and edit it. To see branch codes and every current movie:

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

3. **Email (optional).** Alerts by email go through [Resend](https://resend.com), which is free for up to 100 emails a day.
   1. Sign up at resend.com, then create an API key at [resend.com/api-keys](https://resend.com/api-keys) (it starts with `re_`).
   2. In `.env`, paste the key after `RESEND_API_KEY=` and put your email address after `EMAIL_TO=`.

   Until you verify a domain of your own in Resend, emails come from Resend's test sender (`onboarding@resend.dev`) and can only go to the address you signed up to Resend with. To email other people, verify a domain in Resend, set `EMAIL_FROM=Star Cineplex Alert <alerts@yourdomain.com>`, and list several addresses in `EMAIL_TO`, separated by commas. Check your spam folder for the first email.

4. **Test the alerts:**

   ```powershell
   python cineplex_alert.py --test-notify
   ```

5. **Start it** and leave the window open:

   ```powershell
   python cineplex_alert.py
   ```

Edits to `config.toml` apply on the next check, without a restart.

## Changing the Windows app's alerts from Telegram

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
| `/pause`, `/resume` | Turn all alerts off or on |
| `/movies` | What's on sale now and what's coming soon |
| `/branches` | Branch codes |
| `/help` | The command list |

These commands edit `config.toml`, so the file always shows the current settings.

## Keeping it running

The bot alerts only while it runs and the PC is awake. Only one copy runs at a time: a second copy exits with "already running".

`install-startup.ps1` (see [The Windows app](#the-windows-app)) sets up a Task Scheduler task named **Star Cineplex Alert** that starts the checker hidden every time you log in. It keeps running on battery and restarts itself if it crashes. Stop any copy running in a terminal first (Ctrl+C).

The hidden copy writes its log to `cineplex_alert.log`. To manage it by hand:

```powershell
Stop-ScheduledTask -TaskName 'Star Cineplex Alert'
```

```powershell
Start-ScheduledTask -TaskName 'Star Cineplex Alert'
```

```powershell
Unregister-ScheduledTask -TaskName 'Star Cineplex Alert' -Confirm:$false
```

Restart the task (stop, then start) after changing the `.py` files. Changes to `config.toml` and `.env` are picked up automatically.

## Files

| File | What it is |
| --- | --- |
| `cineplex_app.py`, `app.html`, `app.ico` | The app: window, settings and background start |
| `cineplex_alert.py` | The bot that does the checking |
| `cineplex_cloud.py`, `api/`, `public/`, `vercel.json` | The Telegram version for everyone, on Vercel. It shows `app.html` inside Telegram |
| `supabase/` | Its database, and the once-a-minute schedule |
| `Install.cmd` | Double-click to install the Windows app |
| `config.toml` | What to watch, how often, which channels (private, made from `config.example.toml`) |
| `.env` | Your Telegram token, chat id and Resend key (private, created by you) |
| `state.json` | What the bot has already seen (created automatically; delete it to start fresh) |
| `install-startup.ps1` | Installs the app: start at login, Start menu and desktop shortcuts |
| `cineplex_alert.log` | Log of the hidden copy |

## How it works

This started from [m4hi2/cineTicketAlert](https://github.com/m4hi2/cineTicketAlert). The API that project used no longer exists; this one reads the public feed behind the new starcineplex.com. It needs no login and no Star Cineplex account.

Every `interval_seconds` (default 60) the bot fetches three JSON lists from `api.kichole.com`, about 40 KB in total with gzip:

- `/catalog/api/venues`: the 9 branches
- `/catalog/api/movies`: every listed movie, with Now Showing / Coming Soon flags
- `/inventory/api/shows`: every show currently published, usually today and tomorrow

A show counts as bookable when the site would sell it online: status "Selling", seats left, and before the online cutoff (60 minutes before start). For each watched movie the bot remembers the furthest day ever on sale (`latest_day` in `state.json`); a bookable show on a later day is a new ticket drop. Changing the watchlist resets this without alerting, since the "Watchlist updated" message already lists what's on sale.

If you picked certain show days, each of those days alerts once when it opens, in whatever order they open.

If Star Cineplex changes its site again, the bot starts logging "Check failed" and warns you after 10 failures in a row.
