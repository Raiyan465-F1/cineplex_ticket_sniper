#!/usr/bin/env python3
"""Star Cineplex ticket sniper.

Polls the Cineplex BD ticket API until seats for the configured show go on
sale, then instantly books the configured seat pattern and hands you the
SSLCommerz payment link (printed, desktop-notified, and opened in browser).

A small Chromium window stays open on ticket.cineplexbd.com purely to mint
reCAPTCHA v3 tokens; all API traffic goes over direct HTTP for speed.

Usage:
  python cineplex_bot.py                 # watch + snipe the show in config.json
  python cineplex_bot.py --test-booking  # book 1 seat of an on-sale movie to
                                         # verify the whole chain (don't pay)
"""

import argparse
import json
import random
import re
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

import requests
from playwright.sync_api import sync_playwright

BASE_DIR = Path(__file__).resolve().parent
API = "https://cineplex-ticket-api.cineplexbd.com/api/v1"
SITE = "https://ticket.cineplexbd.com"
SITE_KEY = "6LcnBEcsAAAAAC_qfyMoEJgKLbRDZViNc3Yv79_6"
LOG_FILE = BASE_DIR / "bot.log"

# Seat layout: 10 people spread over a 12-seat window so the two empty seats
# are lone singles nobody wants to buy.  Offsets from window start:
# XXXXXX.X.XXX  (run of 6, gap, 1, gap, run of 3) — and its mirror image.
PATTERN = [0, 1, 2, 3, 4, 5, 7, 9, 10, 11]
PATTERN_MIRROR = sorted(11 - o for o in PATTERN)
WINDOW = 12


def load_config():
    """config.json allows // comments; strip them before parsing."""
    raw = (BASE_DIR / "config.json").read_text()
    return json.loads(re.sub(r"(^|\s)//.*$", "", raw, flags=re.MULTILINE))


def log(msg):
    line = f"[{datetime.now().strftime('%H:%M:%S')}] {msg}"
    print(line, flush=True)
    try:
        with open(LOG_FILE, "a") as f:
            f.write(line + "\n")
    except OSError:
        pass


# ---------------------------------------------------------------- alerting

SOUND_CANDIDATES = [
    "/usr/share/sounds/freedesktop/stereo/alarm-clock-elapsed.oga",
    "/usr/share/sounds/freedesktop/stereo/complete.oga",
    "/usr/share/sounds/freedesktop/stereo/bell.oga",
]


def _sound_loop(times):
    sound = next((s for s in SOUND_CANDIDATES if Path(s).exists()), None)
    for _ in range(times):
        if sound:
            subprocess.run(["paplay", sound], check=False)
        else:
            print("\a", end="", flush=True)
        time.sleep(0.4)


def alarm(title, body, url=None, sound_times=12):
    log(f"ALERT: {title} — {body}")
    subprocess.Popen(
        ["notify-send", "-u", "critical", "-t", "0", f"🎬 {title}", body + (f"\n{url}" if url else "")],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    threading.Thread(target=_sound_loop, args=(sound_times,), daemon=True).start()
    if url:
        subprocess.Popen(["xdg-open", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


# ------------------------------------------------------------- browser/captcha

class CaptchaBrowser:
    def __init__(self, headless, chromium_path="/usr/bin/chromium"):
        self._pw = sync_playwright().start()
        self.ctx = self._pw.chromium.launch_persistent_context(
            user_data_dir=str(BASE_DIR / ".browser_profile"),
            executable_path=chromium_path,
            headless=headless,
            viewport={"width": 500, "height": 400},
            ignore_default_args=["--enable-automation"],
            args=["--disable-blink-features=AutomationControlled"],
        )
        self.page = self.ctx.pages[0] if self.ctx.pages else self.ctx.new_page()
        self.page.goto(SITE, wait_until="domcontentloaded")
        self.page.wait_for_function("typeof grecaptcha !== 'undefined'", timeout=60000)
        log("captcha browser ready")

    def mint(self, action):
        for attempt in range(3):
            try:
                return self.page.evaluate(
                    "(args) => new Promise(res => grecaptcha.ready(() => "
                    "grecaptcha.execute(args.key, {action: args.action}).then(res)))",
                    {"key": SITE_KEY, "action": action},
                )
            except Exception as e:
                log(f"captcha mint failed (try {attempt + 1}): {e}")
                try:
                    self.page.goto(SITE, wait_until="domcontentloaded")
                    self.page.wait_for_function("typeof grecaptcha !== 'undefined'", timeout=60000)
                except Exception:
                    pass
        raise RuntimeError("could not mint recaptcha token")

    def close(self):
        try:
            self.ctx.close()
            self._pw.stop()
        except Exception:
            pass


# ------------------------------------------------------------------ API client

class Api:
    def __init__(self, browser, cfg):
        self.browser = browser
        self.token = None
        self.s = requests.Session()
        self.s.headers.update({
            "accept": "application/json",
            "content-type": "application/json",
            "appsource": "web",
            "device-key": cfg["device_key"],
            "origin": SITE,
            "referer": SITE + "/",
            "user-agent": ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                           "(KHTML, like Gecko) Chrome/148.0.0.0 Safari/537.36"),
        })

    def call(self, path, payload=None, retry_auth=True):
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
        last_err = None
        for attempt in range(3):
            try:
                r = self.s.post(f"{API}/{path}", json=payload or {}, headers=headers, timeout=25)
                j = r.json()
                break
            except (requests.RequestException, ValueError) as e:
                last_err = f"{path}: attempt {attempt + 1} failed: {e}"
                log(last_err)
                time.sleep(2)
        else:
            raise RuntimeError(last_err)
        if j.get("code") == 401 and retry_auth and path != "guest-login":
            log("session expired, re-doing guest login")
            self.guest_login()
            return self.call(path, payload, retry_auth=False)
        return j

    def guest_login(self):
        tok = self.browser.mint("submit")
        j = self.call("guest-login", {"recaptcha_token": tok}, retry_auth=False)
        if j.get("code") != 200:
            raise RuntimeError(f"guest-login failed: {j.get('message')}")
        data = j.get("data") or {}
        self.token = (data.get("token") or data.get("access_token")
                      or (data.get("user") or {}).get("token"))
        if not self.token:
            raise RuntimeError(f"guest-login: no token in response: {json.dumps(data)[:300]}")
        log("guest login ok")


# ------------------------------------------------------------- seat selection

def parse_title(title):
    m = re.match(r"([A-Z]+)0*(\d+)$", title.strip())
    return (m.group(1), int(m.group(2))) if m else (None, None)


def available_by_row(seat_block):
    rows = {}
    for s in seat_block["seatStatus"]:
        if s.get("seatStatus") != 1:
            continue
        row, num = parse_title(s.get("seatTitle", ""))
        if row:
            rows.setdefault(row, {})[num] = s
    return rows


def pick_pattern(rows_avail, cfg):
    lo, hi = cfg["seat_num_min"], cfg["seat_num_max"]
    for row in cfg["preferred_rows"]:
        nums = rows_avail.get(row, {})
        if len(nums) < cfg["tickets"]:
            continue
        for start in range(lo, hi - WINDOW + 2):
            for pat in (PATTERN, PATTERN_MIRROR):
                sel = [start + o for o in pat]
                if all(n in nums for n in sel):
                    return [nums[n] for n in sel]
    return None


def pick_contiguous(rows_avail, cfg, count):
    lo, hi = cfg["seat_num_min"], cfg["seat_num_max"]
    for row in cfg["preferred_rows"]:
        nums = rows_avail.get(row, {})
        for start in range(lo, hi - count + 2):
            sel = list(range(start, start + count))
            if all(n in nums for n in sel):
                return [nums[n] for n in sel]
    return None


# ------------------------------------------------------------------- booking

def fmt_time_12h(t24):
    dt = datetime.strptime(t24, "%H:%M:%S")
    return dt.strftime("%I:%M %p").lstrip("0")


def resolve_show(api, cfg, movie_id=None, any_showtime=False):
    """Find the target showtime; returns dict with program/hall/price info."""
    j = api.call("get-shows", {
        "location": cfg["location_id"],
        "movieId": movie_id or cfg["movie_id"],
        "showDate": cfg["show_date"],
    })
    if j.get("code") != 200:
        log(f"get-shows: {j.get('message')}")
        return None
    for screen in j.get("data") or []:
        if not any_showtime and screen.get("screenTitle") != cfg["hall_name"]:
            continue
        for st in screen.get("showTimes", []):
            if any_showtime or st.get("showTime") == cfg["show_time_24h"]:
                price = next(
                    (p["unitPrice"] for p in st.get("seatPrices", [])
                     if p["seatTypeTitle"] == cfg["seat_type_title"]),
                    None,
                )
                type_id = next(
                    (p["seatTypeID"] for p in st.get("seatPrices", [])
                     if p["seatTypeTitle"] == cfg["seat_type_title"]),
                    None,
                )
                if price is None:
                    continue
                return {
                    "movie_id": screen["movieId"],
                    "movie_title": screen.get("movieTitle", ""),
                    "hall_id": screen["screenID"],
                    "hall_name": screen.get("screenTitle", ""),
                    "program_id": st["programId"],
                    "show_time": st["showTime"],
                    "seat_type_id": type_id,
                    "unit_price": price,
                }
    return None


def get_seat_block(api, cfg, show):
    j = api.call("get-seat", {"location": cfg["location_id"], "programId": show["program_id"]})
    if j.get("code") != 200:
        log(f"get-seat: {j.get('message')}")
        return None
    for st in (j.get("data") or {}).get("seatTypes", []):
        if st.get("seatTypeId") == show["seat_type_id"]:
            return st
    return None


def book_seats(api, cfg, show, seats):
    """One booking call for the given seats. Returns booking_id or None."""
    amount = show["unit_price"] * len(seats)
    payload = {
        "req_id": random.randint(10_000_000, 99_999_999),
        "movie_id": show["movie_id"],
        "hall_id": show["hall_id"],
        "loc_id": cfg["location_id"],
        "schedule_id": show["program_id"],
        "total_ticket": len(seats),
        "seatTypeId": show["seat_type_id"],
        "total_amount": amount,
        "ticket_amount": amount,
        "addon_amount": 0,
        "msisdn": cfg["msisdn"],
        "customer_name": cfg["customer_name"],
        "seat_no": ", ".join(str(s["seatSeqId"]) for s in seats),
        "seat_name": ", ".join(s["seatTitle"] for s in seats),
        "show_date": cfg["show_date"],
        "show_time": fmt_time_12h(show["show_time"]),
        "ticket_for": "others",
        "addons": "[]",
        "payment_source": "ssl",
        "msisdn_confirm": cfg["msisdn"],
        "recaptcha_token": api.browser.mint("booking"),
    }
    names = payload["seat_name"]
    log(f"booking {len(seats)} seats: {names}")
    j = api.call("booking", payload)
    if j.get("code") == 200 and (j.get("data") or {}).get("booking_id"):
        bid = j["data"]["booking_id"]
        log(f"BOOKED {names} -> booking_id {bid}")
        return bid
    log(f"booking failed: {j.get('message')} | {json.dumps(j.get('data'))[:200]}")
    return None


def purchase(api, booking_id):
    j = api.call("purchase", {
        "booking_id": str(booking_id),
        "recaptcha_token": api.browser.mint("purchase"),
    })
    if j.get("code") == 200 and (j.get("data") or {}).get("url"):
        return j["data"]["url"]
    log(f"purchase failed for {booking_id}: {j.get('message')}")
    return None


def finalize(api, cfg, show, bookings):
    """Get payment links for all booking ids, save results, alert the user."""
    results = []
    for bid, names in bookings:
        url = purchase(api, bid)
        results.append({"booking_id": bid, "seats": names, "payment_url": url})
    out = {
        "when": datetime.now().isoformat(timespec="seconds"),
        "movie": show["movie_title"],
        "hall": show["hall_name"],
        "date": cfg["show_date"],
        "time": fmt_time_12h(show["show_time"]),
        "bookings": results,
    }
    with open(BASE_DIR / "booking_result.json", "w") as f:
        json.dump(out, f, indent=2)

    print("\n" + "=" * 64)
    print(f"  {show['movie_title']}  |  {show['hall_name']}  |  "
          f"{cfg['show_date']} {fmt_time_12h(show['show_time'])}")
    for r in results:
        print(f"\n  Seats:      {r['seats']}")
        print(f"  Booking ID: {r['booking_id']}")
        print(f"  PAY HERE:   {r['payment_url'] or 'PURCHASE CALL FAILED — pay via site with booking id'}")
    print("\n  Pay QUICKLY — unpaid bookings expire after a few minutes!")
    print("=" * 64 + "\n")

    first_url = next((r["payment_url"] for r in results if r["payment_url"]), None)
    seats_txt = "; ".join(r["seats"] for r in results)
    alarm("TICKETS BOOKED — PAY NOW!", f"{seats_txt}", url=first_url, sound_times=20)
    return results


def snipe(api, cfg, show, rows_avail):
    """Try to lock the seats. Returns list of (booking_id, seat_names) or []."""
    seats = None
    strategy = "12-window pattern"
    if cfg["tickets"] == 10 and cfg.get("use_gap_pattern", True):
        seats = pick_pattern(rows_avail, cfg)
    if not seats:
        seats = pick_contiguous(rows_avail, cfg, cfg["tickets"])
        strategy = f"{cfg['tickets']} contiguous"
    if not seats:
        return []
    log(f"selected via {strategy}: {', '.join(s['seatTitle'] for s in seats)}")

    bid = book_seats(api, cfg, show, seats)
    if bid:
        return [(bid, ", ".join(s["seatTitle"] for s in seats))]

    # Booking of 10 refused (per-booking ticket limit?) — try two halves.
    log("retrying as two bookings of 5")
    half = len(seats) // 2
    bookings = []
    for chunk in (seats[:half], seats[half:]):
        bid = book_seats(api, cfg, show, chunk)
        if bid:
            bookings.append((bid, ", ".join(s["seatTitle"] for s in chunk)))
    return bookings


# ---------------------------------------------------------------------- modes

def watch(cfg):
    browser = CaptchaBrowser(cfg["headless_browser"], cfg.get("chromium_path", "/usr/bin/chromium"))
    try:
        api = Api(browser, cfg)
        while True:
            try:
                api.guest_login()
                break
            except Exception as e:
                log(f"login failed ({e}) — retrying in 30s")
                time.sleep(30)

        show = None
        announced_open = False
        attempts = 0
        seat_errors = 0
        while True:
            if show is None:
                try:
                    show = resolve_show(api, cfg)
                except Exception as e:
                    log(f"get-shows error: {e}")
                    show = None
                if show is None:
                    log(f"show not listed yet ({cfg['hall_name']} {cfg['show_time_24h']} "
                        f"on {cfg['show_date']}) — waiting")
                    time.sleep(cfg["poll_interval_sec"])
                    continue
                log(f"target: {show['movie_title']} | {show['hall_name']} | "
                    f"{cfg['show_date']} {fmt_time_12h(show['show_time'])} | "
                    f"programId {show['program_id']} | {cfg['seat_type_title']} "
                    f"{show['unit_price']}tk")

            try:
                block = get_seat_block(api, cfg, show)
            except Exception as e:
                log(f"get-seat error: {e}")
                block = None
            if block is None:
                seat_errors += 1
                if seat_errors >= 3:
                    log("seat polling keeps failing — re-resolving show")
                    show, seat_errors = None, 0
                time.sleep(cfg["poll_interval_sec"])
                continue
            seat_errors = 0

            rows_avail = available_by_row(block)
            n_avail = sum(len(v) for v in rows_avail.values())
            if n_avail == 0:
                log("seats not on sale yet (0 available)")
                time.sleep(cfg["poll_interval_sec"])
                continue

            if not announced_open:
                announced_open = True
                alarm("Ticket sales are OPEN!", f"{n_avail} seats available — sniping now",
                      sound_times=3)

            log(f"{n_avail} seats available — attempting booking")
            try:
                bookings = snipe(api, cfg, show, rows_avail)
            except Exception as e:
                log(f"booking attempt errored: {e}")
                bookings = []
            if bookings:
                finalize(api, cfg, show, bookings)
                return

            attempts += 1
            if attempts >= 8:
                alarm("Could not auto-book!",
                      f"{n_avail} seats free but no good block — book manually NOW",
                      url=SITE, sound_times=20)
                log("giving up on auto-book; site opened for manual booking")
                return
            time.sleep(cfg["fast_poll_interval_sec"])
    finally:
        browser.close()


def test_booking(cfg):
    """Book 1 seat of an already-on-sale movie to prove the chain end to end."""
    cfg = dict(cfg, tickets=1)
    browser = CaptchaBrowser(cfg["headless_browser"], cfg.get("chromium_path", "/usr/bin/chromium"))
    try:
        api = Api(browser, cfg)
        api.guest_login()
        show = resolve_show(api, cfg, movie_id=cfg["test_movie_id"], any_showtime=True)
        if not show:
            log("test: no show found for test_movie_id on show_date")
            return
        log(f"test target: {show['movie_title']} {show['hall_name']} "
            f"{fmt_time_12h(show['show_time'])}")
        block = get_seat_block(api, cfg, show)
        rows = available_by_row(block) if block else {}
        seat = None
        for nums in rows.values():
            if nums:
                seat = nums[sorted(nums)[0]]
                break
        if not seat:
            log("test: no available seat found")
            return
        bid = book_seats(api, cfg, show, [seat])
        if bid:
            finalize(api, cfg, show, [(bid, seat["seatTitle"])])
            print("This was a TEST booking — simply don't pay and it will expire.")
    finally:
        browser.close()


def list_catalog(cfg, movie_id=None):
    """Print locations, dates and movies (and showtimes for one movie) with
    the IDs needed in config.json."""
    browser = CaptchaBrowser(cfg["headless_browser"], cfg.get("chromium_path", "/usr/bin/chromium"))
    try:
        api = Api(browser, cfg)
        api.guest_login()

        j = api.call("get-location")
        print("\nLOCATIONS (location_id for config.json):")
        for loc in j.get("data") or []:
            ident = loc.get("id") or loc.get("locID") or loc.get("locId") or "?"
            name = (loc.get("locationTitle") or loc.get("name") or loc.get("title")
                    or json.dumps(loc, ensure_ascii=False)[:80])
            print(f"  {ident:>4}  {name}")

        j = api.call("get-showdate", {"location": cfg["location_id"]})
        print(f"\nMOVIES at location {cfg['location_id']} (movie_id / show_date):")
        dates = []
        for day in j.get("data") or []:
            date = day.get("showDate")
            dates.append(date)
            print(f"  {date}:")
            for m in day.get("availableMovies") or []:
                print(f"    movie_id {m.get('movie_id'):>6}  {m.get('movie_title')}")

        if movie_id:
            print(f"\nSHOWTIMES for movie_id {movie_id} (hall_name / show_time_24h / seat types):")
            for date in dates:
                j = api.call("get-shows", {"location": cfg["location_id"],
                                           "movieId": movie_id, "showDate": date})
                for screen in j.get("data") or []:
                    for st in screen.get("showTimes", []):
                        prices = ", ".join(f"{p['seatTypeTitle']} {p['unitPrice']}tk"
                                           for p in st.get("seatPrices", []))
                        print(f"  {date}  {screen.get('screenTitle'):<10} "
                              f"{st.get('showTime')}  [{prices}]")
        print()
    finally:
        browser.close()


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--test-booking", action="store_true",
                    help="book 1 seat of test_movie_id right now to verify the flow")
    ap.add_argument("--list", action="store_true",
                    help="print locations, dates and movie ids, then exit")
    ap.add_argument("--shows", type=int, metavar="MOVIE_ID",
                    help="print halls/showtimes for a movie id, then exit")
    ap.add_argument("--headless", action="store_true", help="run captcha browser headless")
    args = ap.parse_args()

    cfg = load_config()
    if args.headless:
        cfg["headless_browser"] = True

    try:
        if args.list or args.shows:
            list_catalog(cfg, movie_id=args.shows)
        elif args.test_booking:
            test_booking(cfg)
        else:
            watch(cfg)
    except KeyboardInterrupt:
        print("\nstopped")


if __name__ == "__main__":
    main()
