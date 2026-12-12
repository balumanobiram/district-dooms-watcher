"""
District show watcher
---------------------
Checks a District (district.in) movie page and emails you when:
  * a NEW show is listed, or
  * a SOLD-OUT show gets seats again (e.g. after cancellations).

How it reads the page: District embeds each show's details as JSON in the page
(__NEXT_DATA__ -> movieSessions -> nearbyCinemas/farCinemas -> sessions).
Each session has a unique id, the time, format, language and the exact number
of seats available ("avail") out of the total.

Setup:
    pip install playwright
    python -m playwright install chromium

Settings come from environment variables (GitHub secrets when run on GitHub):
    EMAIL_FROM          Gmail address that sends the mails
    EMAIL_TO            one or more addresses, separated by commas
    GMAIL_APP_PASSWORD  Gmail app password
    HEARTBEAT_TO        (optional) who gets the "still online" mails; defaults to EMAIL_TO

Run:
    python district_show_watcher.py            # keeps running, checks every 5 min
    python district_show_watcher.py --once     # single check (GitHub Actions uses this)
    python district_show_watcher.py --test     # print current shows + send a test email
"""

import json
import os
import smtplib
import sys
import time
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path

from playwright.sync_api import sync_playwright

# ----------------------------- CONFIG ---------------------------------------
URL = (
    "https://www.district.in/movies/avengers-doomsday-movie-tickets-in-chennai-"
    "MV176735?frmtid=chjP5dFQh1&fromdate=2026-12-17"
)
CHECK_EVERY_MINUTES = 5
ALERT_ON_NEW_SHOW = True
ALERT_ON_SEATS_REOPENED = True   # sold-out show gets seats back
MIN_SEATS = 1                    # only alert for reopened shows with at least this many seats free
# Only watch theatres whose name contains one of these words (case-insensitive).
# Leave empty to watch every theatre. Example: ["PVR", "Sathyam", "Velachery"]
THEATRE_FILTER = []

HEARTBEAT_EVERY_MINUTES = 30    # "system is online" mail; set 0 to turn off

EMAIL_FROM = os.environ.get("EMAIL_FROM", "you@gmail.com").strip()


def _emails(value: str) -> list[str]:
    return [e.strip() for e in value.replace(";", ",").split(",") if e.strip()]


EMAIL_TO = _emails(os.environ.get("EMAIL_TO", "")) or [EMAIL_FROM]
HEARTBEAT_TO = _emails(os.environ.get("HEARTBEAT_TO", "")) or EMAIL_TO
IST = timezone(timedelta(hours=5, minutes=30), "IST")
SMTP_PASSWORD = os.environ.get("GMAIL_APP_PASSWORD", "")
SMTP_HOST, SMTP_PORT = "smtp.gmail.com", 465

STATE_FILE = Path(__file__).with_name("district_seen_shows.json")
# ----------------------------------------------------------------------------

# Runs inside the page: pull every session out of the embedded JSON.
EXTRACT_JS = r"""
() => {
  const el = document.getElementById('__NEXT_DATA__');
  if (!el) return null;
  let data;
  try { data = JSON.parse(el.textContent); } catch (e) { return null; }
  const ms = data?.props?.pageProps?.data?.serverState?.movieSessions;
  if (!ms) return null;
  const out = [];
  for (const key of Object.keys(ms)) {
    const pd = ms[key]?.pageData || {};
    const cinemas = [...(pd.nearbyCinemas || []), ...(pd.farCinemas || [])];
    for (const c of cinemas) {
      for (const s of (c.sessions || [])) {
        out.push({
          id: s.encSessionId || `${c.id}-${s.sid}`,
          theatre: c?.cinemaInfo?.name || 'Unknown theatre',
          date: s.showDate,
          time: s.showTimeText,
          format: s.scrnFmt || '',
          lang: s.lang || '',
          avail: Number(s.avail ?? 0),
          total: Number(s.total ?? 0),
          status: s.seatStatus || '',
          disabled: !!s.disableClick,
        });
      }
    }
  }
  return out;
}
"""


def fetch_sessions():
    """Return list of session dicts, or None if the page data couldn't be read."""
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
            )
        )
        resp = page.goto(URL, wait_until="domcontentloaded", timeout=60_000)
        page.wait_for_timeout(2000)
        sessions = page.evaluate(EXTRACT_JS)
        if sessions is None:
            # Print what the site actually returned, so the cause shows in the log
            html = page.content()
            body = page.evaluate("() => (document.body ? document.body.innerText : '')")
            print("---- page diagnostics ----")
            print("HTTP status:", resp.status if resp else "no response")
            print("final URL:  ", page.url)
            print("title:      ", page.title())
            print("HTML length:", len(html), "| has __NEXT_DATA__:", "__NEXT_DATA__" in html)
            print("page text:  ", " ".join(body.split())[:400])
            print("--------------------------")
        browser.close()
    if sessions is None:
        return None
    if THEATRE_FILTER:
        words = [w.lower() for w in THEATRE_FILTER]
        sessions = [s for s in sessions if any(w in s["theatre"].lower() for w in words)]
    # de-duplicate by id
    return list({s["id"]: s for s in sessions}.values())


def is_bookable(s) -> bool:
    return s["avail"] > 0 and not s["disabled"]


def has_seats(s) -> bool:
    return is_bookable(s) and s["avail"] >= MIN_SEATS


def describe(s) -> str:
    seats = f"{s['avail']}/{s['total']} seats" if is_bookable(s) else "SOLD OUT"
    fmt = " ".join(x for x in (s["format"], s["lang"]) if x)
    return f"{s['theatre']}\n   {s['date']}  {s['time']}  {fmt}  —  {seats}"


def load_state():
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    return None


def save_state(state) -> None:
    STATE_FILE.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")


def now_ist() -> str:
    return datetime.now(IST).strftime("%d %b %Y, %I:%M %p IST")


def send_mail(subject: str, body: str, to: list[str] | None = None) -> None:
    to = to or EMAIL_TO
    if not SMTP_PASSWORD:
        print(f"!! GMAIL_APP_PASSWORD not set – email to {to} not sent. Message:\n" + body)
        raise SystemExit(1)   # make the GitHub run fail (red cross)
    msg = EmailMessage()
    msg["From"], msg["Subject"] = EMAIL_FROM, subject
    msg["To"] = EMAIL_FROM          # recipients go in Bcc so they don't see each other
    msg["Bcc"] = ", ".join(to)
    msg.set_content(body)
    with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT) as s:
        s.login(EMAIL_FROM, SMTP_PASSWORD)
        s.send_message(msg)
    print(f"   mail sent to {len(to)} address(es): {subject}")


failed = [False]


def check_once() -> None:
    stamp = datetime.now(IST).strftime("%Y-%m-%d %H:%M")
    sessions = fetch_sessions()
    state = load_state()

    if sessions is None:
        print(f"[{stamp}] couldn't read show data from the page")
        if "--once" in sys.argv:
            failed[0] = True
        if state is not None and not state.get("_warned"):
            send_mail(
                "District watcher: can't read the page",
                "The show data wasn't found on the page. District may have changed "
                f"the page or blocked the request.\n\n{URL}",
            )
            state["_warned"] = True
            save_state(state)
        return

    shows = state.get("shows", {}) if state else {}
    first_run = state is None

    if not sessions and shows:
        # Page briefly came back empty – treat as a glitch, keep the old state.
        print(f"[{stamp}] page returned no shows this time; skipping")
        return
    new, reopened = [], []

    for s in sessions:
        prev = shows.get(s["id"])
        if prev is None:
            new.append(s)
        elif not prev["bookable"] and has_seats(s):
            reopened.append(s)
        shows[s["id"]] = {"label": describe(s), "bookable": has_seats(s)}

    now_ts = datetime.now(timezone.utc).timestamp()
    last_hb = state.get("_last_heartbeat", 0) if state else 0
    new_state = {"shows": shows, "_warned": False, "_last_heartbeat": last_hb}

    if first_run:
        print(f"[{stamp}] baseline saved: {len(sessions)} shows")
        body = "\n\n".join(describe(s) for s in sessions) or "No shows listed yet."
        send_mail(
            f"[TEST] District watcher is set up – {len(sessions)} shows listed",
            "This is a test mail: the watcher is working and can send email.\n"
            "From now on you'll get a mail when a new show is listed or a sold-out "
            "show gets seats again"
            + (f", plus a 'still online' mail every {HEARTBEAT_EVERY_MINUTES} minutes"
               if HEARTBEAT_EVERY_MINUTES else "")
            + f".\n\nChecked at {now_ist()}\n\nShows listed right now:\n\n{body}\n\n{URL}",
            to=sorted(set(EMAIL_TO) | set(HEARTBEAT_TO)),
        )
        new_state["_last_heartbeat"] = now_ts
        save_state(new_state)
        return

    if HEARTBEAT_EVERY_MINUTES and now_ts - last_hb >= HEARTBEAT_EVERY_MINUTES * 60 - 60:
        sold_out = sum(1 for s in sessions if not is_bookable(s))
        send_mail(
            f"District watcher online – {len(sessions)} shows, {sold_out} sold out",
            f"The watcher is running.\n\nLast check: {now_ist()}\n"
            f"Shows listed: {len(sessions)}\nSold out: {sold_out}\n"
            f"Bookable: {len(sessions) - sold_out}\n\n{URL}",
            to=HEARTBEAT_TO,
        )
        new_state["_last_heartbeat"] = now_ts
    save_state(new_state)

    parts = []
    if ALERT_ON_NEW_SHOW and new:
        parts.append("NEW SHOWS:\n\n" + "\n\n".join(describe(s) for s in new))
    if ALERT_ON_SEATS_REOPENED and reopened:
        parts.append("SEATS OPENED UP (was sold out):\n\n" + "\n\n".join(describe(s) for s in reopened))

    if parts:
        bits = []
        if new:
            bits.append(f"{len(new)} new show{'s' if len(new) > 1 else ''}")
        if reopened:
            bits.append(f"{len(reopened)} reopened")
        print(f"[{stamp}] ALERT: {', '.join(bits)}")
        send_mail(f"District: {', '.join(bits)}", "\n\n\n".join(parts) + f"\n\nBook here:\n{URL}")
    else:
        print(f"[{stamp}] nothing new ({len(sessions)} shows listed)")


def main() -> None:
    if "--test" in sys.argv:
        sessions = fetch_sessions()
        if sessions is None:
            print("Couldn't read show data from the page.")
            return
        text = "\n\n".join(describe(s) for s in sessions) or "No shows listed yet."
        print(f"Found {len(sessions)} shows:\n\n{text}")
        send_mail("District watcher test", f"Email works. Found {len(sessions)} shows.\n\n{text}")
        return

    if "--once" in sys.argv:
        check_once()
        if failed[0]:
            sys.exit(1)
        return

    print(f"Watching every {CHECK_EVERY_MINUTES} min. Ctrl+C to stop.")
    while True:
        try:
            check_once()
        except Exception as e:
            print(f"[{datetime.now():%H:%M}] error: {e}")
        time.sleep(CHECK_EVERY_MINUTES * 60)


if __name__ == "__main__":
    main()
