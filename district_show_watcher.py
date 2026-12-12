# District show watcher — one file.
#
# One-time install (in a terminal):
#     pip install playwright
#     python -m playwright install chromium
#
# Run:
#     python district_watcher.py
#
# Stop: Ctrl+C

import json
import smtplib
import time
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path

from playwright.sync_api import sync_playwright

# ======================= FILL THESE IN =======================
URL = "https://www.district.in/movies/avengers-doomsday-movie-tickets-in-chennai-MV176735?frmtid=chjP5dFQh1&fromdate=2026-12-17"

EMAIL_FROM = "bmanobiram@gmail.com"                      # Gmail that sends the mails
APP_PASSWORD = "qikr kgbb mvlv mftc"              # Gmail app password
EMAIL_TO = ["bmanobiram@gmail.com", "pavansai5448@gmail.com"]  # everyone who gets alerts

CHECK_EVERY_MINUTES = 5
ONLINE_MAIL_EVERY_MINUTES = 30   # "still running" mail; 0 = off
MIN_SEATS = 1                    # alert for reopened shows with at least this many seats
THEATRE_FILTER = []              # e.g. ["PVR", "Sathyam"]; empty = all theatres
# =============================================================

STATE_FILE = Path(__file__).with_name("seen_shows.json")
IST = timezone(timedelta(hours=5, minutes=30))

READ_SHOWS_JS = r"""
() => {
  const el = document.getElementById('__NEXT_DATA__');
  if (!el) return null;
  const ms = JSON.parse(el.textContent)?.props?.pageProps?.data?.serverState?.movieSessions;
  if (!ms) return null;
  const out = [];
  for (const k of Object.keys(ms)) {
    const pd = ms[k]?.pageData || {};
    for (const c of [...(pd.nearbyCinemas || []), ...(pd.farCinemas || [])]) {
      for (const s of (c.sessions || [])) {
        out.push({
          id: s.encSessionId || `${c.id}-${s.sid}`,
          theatre: c?.cinemaInfo?.name || '?',
          date: s.showDate, time: s.showTimeText,
          format: s.scrnFmt || '', lang: s.lang || '',
          avail: Number(s.avail ?? 0), total: Number(s.total ?? 0),
          disabled: !!s.disableClick,
        });
      }
    }
  }
  return out;
}
"""


def now():
    return datetime.now(IST).strftime("%d %b %Y %I:%M %p")


def get_shows():
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        resp = page.goto(URL, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(2000)
        shows = page.evaluate(READ_SHOWS_JS)
        if shows is None:
            print(f"   page problem: HTTP {resp.status if resp else '?'}, title: {page.title()}")
        browser.close()
    if shows is None:
        return None
    if THEATRE_FILTER:
        words = [w.lower() for w in THEATRE_FILTER]
        shows = [s for s in shows if any(w in s["theatre"].lower() for w in words)]
    return list({s["id"]: s for s in shows}.values())


def has_seats(s):
    return s["avail"] >= max(MIN_SEATS, 1) and not s["disabled"]


def describe(s):
    seats = f"{s['avail']}/{s['total']} seats" if s["avail"] > 0 and not s["disabled"] else "SOLD OUT"
    return f"{s['theatre']}\n   {s['date']}  {s['time']}  {s['format']} {s['lang']}  —  {seats}"


def send_mail(subject, body):
    msg = EmailMessage()
    msg["From"] = EMAIL_FROM
    msg["To"] = EMAIL_FROM
    msg["Bcc"] = ", ".join(EMAIL_TO)
    msg["Subject"] = subject
    msg.set_content(body)
    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as smtp:
        smtp.login(EMAIL_FROM, APP_PASSWORD)
        smtp.send_message(msg)
    print(f"   mail sent: {subject}")


def main():
    state = json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else None
    seen = state["shows"] if state else {}
    last_online_mail = time.time()

    print(f"Watching every {CHECK_EVERY_MINUTES} min. Ctrl+C to stop.")
    while True:
        try:
            shows = get_shows()
            if shows is None:
                print(f"[{now()}] couldn't read the page, will retry")
            elif not shows and seen:
                print(f"[{now()}] page came back empty, skipping")
            else:
                new, reopened = [], []
                for s in shows:
                    prev = seen.get(s["id"])
                    if prev is None:
                        new.append(s)
                    elif not prev and has_seats(s):
                        reopened.append(s)
                    seen[s["id"]] = has_seats(s)
                STATE_FILE.write_text(json.dumps({"shows": seen}))

                if state is None:
                    state = {"shows": seen}
                    listing = "\n\n".join(describe(s) for s in shows) or "No shows yet."
                    send_mail(f"[TEST] District watcher started – {len(shows)} shows",
                              f"Test mail: the watcher is running.\n\n{listing}\n\n{URL}")
                    print(f"[{now()}] first run, {len(shows)} shows saved")
                elif new or reopened:
                    body = ""
                    if new:
                        body += "NEW SHOWS:\n\n" + "\n\n".join(describe(s) for s in new) + "\n\n\n"
                    if reopened:
                        body += "SEATS OPENED UP:\n\n" + "\n\n".join(describe(s) for s in reopened) + "\n\n\n"
                    send_mail(f"District: {len(new)} new, {len(reopened)} reopened", body + URL)
                else:
                    print(f"[{now()}] nothing new ({len(shows)} shows)")

                if ONLINE_MAIL_EVERY_MINUTES and time.time() - last_online_mail >= ONLINE_MAIL_EVERY_MINUTES * 60 - 30:
                    sold_out = sum(1 for s in shows if s["avail"] == 0 or s["disabled"])
                    send_mail(f"District watcher online – {len(shows)} shows, {sold_out} sold out",
                              f"Still running.\nLast check: {now()}\n\n{URL}")
                    last_online_mail = time.time()
        except Exception as e:
            print(f"[{now()}] error: {e}")
        time.sleep(CHECK_EVERY_MINUTES * 60)


if __name__ == "__main__":
    main()
