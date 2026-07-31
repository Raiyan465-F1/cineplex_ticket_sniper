# Star Cineplex Ticket Sniper

Watches [ticket.cineplexbd.com](https://ticket.cineplexbd.com) until seats for a
specific show go on sale, then instantly books your seats and hands you the
SSLCommerz payment link — with a loud alarm, a desktop notification, and the
payment page auto-opened in your browser. You complete the payment yourself;
the bot never touches your money.

It works for **any movie, any branch, any showtime** — everything is set in
`config.json`.

## How it works

1. A small Chromium window stays open on the ticket site. Its only job is
   generating the reCAPTCHA tokens the API requires — don't close it.
2. The bot logs in as a **guest** (no account or password needed) and polls the
   seat map for your show every `poll_interval_sec` seconds.
3. The moment seats flip to "on sale", it books your configured seat block,
   calls the purchase endpoint, and alarms you with the payment link.
4. You click the link and pay. **Unpaid bookings expire after a few minutes**,
   so pay immediately.

## Requirements

- Linux with a desktop session (uses `notify-send`, `paplay`, `xdg-open`)
- Python 3.10+
- Chromium installed (default path `/usr/bin/chromium`; change `chromium_path`
  in `config.json` if yours lives elsewhere, e.g. Google Chrome at
  `/usr/bin/google-chrome-stable`)

## Setup

```bash
python3 -m venv .venv
.venv/bin/pip install playwright requests
```

## Configuring it for your movie

First find the IDs for what you want to book:

```bash
# list branches (location_id) and which movies show on which dates
.venv/bin/python cineplex_bot.py --list

# list halls + showtimes + prices for one movie
.venv/bin/python cineplex_bot.py --shows 1716
```

Example output:

```
LOCATIONS (location_id for config.json):
   2   Star Cineplex, Bashundhara City
   4   Sony Square, Mirpur
   ...
SHOWTIMES for movie_id 1716 (hall_name / show_time_24h / seat types):
  2026-08-02  Hall 2     13:50:00  [Premium 650tk]
```

Then edit `config.json` — every key has an inline `//` comment explaining it
(the bot strips comments before parsing, so they're fine to keep). At minimum
change `customer_name`, `msisdn`, and the show block (`location_id`,
`movie_id`, `show_date`, `hall_name`, `show_time_24h`, `seat_type_title`) to
the values from `--list` / `--shows`.

| Key | Meaning |
|---|---|
| `customer_name`, `msisdn` | Your name and phone number — go on the booking |
| `location_id` | Branch, from `--list` |
| `movie_id` | Movie, from `--list` |
| `show_date` | `YYYY-MM-DD`. The bot waits patiently if this date isn't listed yet |
| `hall_name` | Exactly as shown by `--shows`, e.g. `"Hall 2"` |
| `show_time_24h` | Exactly as shown by `--shows`, e.g. `"13:50:00"` |
| `seat_type_title` | `"Premium"` or `"Regular"` — must exist for that hall |
| `tickets` | How many seats to book |
| `use_gap_pattern` | `true` = 10-over-12 gap pattern, `false` = plain contiguous seats |
| `preferred_rows` | Rows to try, in order of preference |
| `seat_num_min/max` | Only seats numbered in this range are considered (middle of the row) |
| `poll_interval_sec` | Seconds between checks while waiting (10–15 is polite and plenty) |
| `device_key` | Any 64-char hex string; just leave it |

### Seat picking logic

`seat_num_min` and `seat_num_max` define the slice of the row the bot is
allowed to use — with `5` and `18` only seats `05..18` count, so the group
always sits in the middle and never gets pushed to the aisle ends.

For 10 tickets the bot books 10 seats spread over a **12-seat window** shaped:

```
X X X X X X · X · X X X        (X = booked seat, · = left empty)
```

6 together, one empty seat, 1, one empty seat, 3 — the idea being that the two
unsold seats are isolated singles nobody wants to buy, so the group stays
together in one row. The mirrored shape (`X X X · X · X X X X X X`) is also
tried.

The whole 12-seat window must fit inside `seat_num_min..seat_num_max`. With
the default `5..18` range (14 seats wide) there are three possible placements,
each tried in both orientations:

```
seat number:   05 06 07 08 09 10 11 12 13 14 15 16 17 18
placement 1:    X  X  X  X  X  X  ·  X  ·  X  X  X  -  -
placement 2:    -  X  X  X  X  X  X  ·  X  ·  X  X  X  -
placement 3:    -  -  X  X  X  X  X  X  ·  X  ·  X  X  X
```

(`-` = unused, left for other buyers.) The bot walks your `preferred_rows` in
order and takes the first row where any placement has all 10 required seats
still free — the two `·` gap seats don't need to be free, only the `X` ones.

If you widen the range (e.g. `seat_num_min: 3`), more placements become
possible; if you narrow it below 12 seats, the pattern can never fit and the
bot goes straight to the fallback.

**Fallbacks, in order:**

1. No pattern placement free → book `tickets` *contiguous* seats, still only
   within `seat_num_min..seat_num_max` of a preferred row.
2. That also fails → loud alarm + the site opens so you can grab seats by hand.

If the API refuses one big booking, the bot automatically splits it into two
smaller ones (you'll get two payment links — pay both).

### Booking without the gaps

If you just want your seats side by side with no empty seats in between, set:

```json
"use_gap_pattern": false
```

The bot then skips the pattern entirely and books `tickets` **contiguous**
seats — the first unbroken run it finds, still walking `preferred_rows` in
order and still staying inside `seat_num_min..seat_num_max`:

```
seat number:   05 06 07 08 09 10 11 12 13 14 15 16 17 18
tickets: 10     X  X  X  X  X  X  X  X  X  X  -  -  -  -   (first fit wins)
tickets: 6      X  X  X  X  X  X  -  -  -  -  -  -  -  -
```

Note that the gap pattern only ever applies when `tickets` is exactly 10 —
any other group size always books contiguous seats like this, regardless of
`use_gap_pattern`. And since a contiguous block needs fewer free seats in a
row than the 12-wide pattern, it's a little more likely to succeed on a
busy seat map.

## Running it

```bash
.venv/bin/python cineplex_bot.py
```

Leave the terminal and the small browser window open. You'll see a heartbeat
line every poll:

```
[23:19:09] guest login ok
[23:19:17] show not listed yet (Hall 2 13:50:00 on 2026-08-02) — waiting
...                       # cineplex hasn't published that date's schedule yet
[09:00:12] target: Spider-Man ... programId 29954 | Premium 650tk
[09:00:14] seats not on sale yet (0 available)
...
[11:32:08] 253 seats available — attempting booking
[11:32:09] BOOKED E05, E06, ... -> booking_id 11073199...
```

On success: repeated loud chimes, a notification that stays on screen, the
payment link printed in the terminal, saved to `booking_result.json`, and
opened in your browser. **Pay it fast.**

Everything is also appended to `bot.log`.

### Verify the pipeline before the big day

```bash
.venv/bin/python cineplex_bot.py --test-booking
```

Books **one** seat for `test_movie_id` (config) on `show_date` — any showtime
with seats currently on sale — and fetches the payment link. Don't pay; the
hold expires on its own in a few minutes. If you get a payment link, the whole
chain works on your machine.

## Troubleshooting

- **`captcha mint failed (try 1)` at startup** — harmless; the page was still
  loading. It retries automatically.
- **`Suspicious activity detected`** — reCAPTCHA rejected a token. Make sure
  the browser window is not closed and you're not running `--headless`
  (headless browsers get bad captcha scores).
- **`attempt N failed` / nginx errors** — Cineplex server hiccup; the bot
  retries by itself.
- **Show never appears** — check `hall_name` / `show_time_24h` match `--shows`
  output *exactly*. Schedules occasionally shift by a few minutes.
- Delete the `.browser_profile/` folder to reset the captcha browser if it
  misbehaves.

## Notes & fair use

- Poll intervals of 10s+ are gentler than a human refreshing the page. Don't
  crank it down; that's how sessions get flagged.
- Automated purchasing is against the site's terms of service — use at your own
  risk for personal bookings, not scalping.
- The bot books under a guest session with your name/phone; the payment step is
  always manual, done by you, on the official SSLCommerz gateway.
