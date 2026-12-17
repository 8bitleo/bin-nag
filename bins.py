#!/usr/bin/env python3
"""
bin-nag: quiet ntfy pushes that keep coming until you tap Done.

Runs on GitHub Actions every 20 minutes in the morning and evening (see
.github/workflows/bins.yml). Each run:
  - asks Dorset Council's API for the next date of each bin at the address
    (falls back to the usual fortnightly pattern if the council is down)
  - checks the "-done" ntfy topic for Done taps
  - on the evening before a collection (18:00-23:00 UK) sends a push with a
    Done button, every run, until Done is tapped
  - that morning (07:00) sends one heads-up push
  - on collection morning (06:00-07:40) nags again if Done never came

Env: NTFY_TOPIC (required), MODE = normal | test | dry, NOW (ISO, testing only)
"""
import json
import os
import sys
import urllib.request
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

UK = ZoneInfo("Europe/London")
UPRN = os.environ.get("UPRN", "")
NTFY = os.environ.get("NTFY_SERVER", "https://ntfy.sh")
TOPIC = os.environ.get("NTFY_TOPIC", "")
DONE_TOPIC = TOPIC + "-done"
MODE = os.environ.get("MODE", "normal").strip() or "normal"
STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "state.json")
UA = "bin-nag (personal bin-day reminder)"

# council API code -> (label, fallback anchor date, repeat every N days)
SERVICES = {
    "refuseday": ("Rubbish (black bin)", date(2026, 12, 4), 14),
    "recyclingday": ("Recycling", date(2026, 12, 11), 14),
    "foodwasteday": ("Food caddy", date(2026, 12, 4), 7),
    "gardenwasteday": ("Garden waste", date(2026, 12, 3), 14),
}

# Bank-holiday changes (Dorset Council's Christmas 2026/27 table). Usual date ->
# revised date, for every bin. Add next year's here when the council publishes them.
SHIFTS = {
    date(2026, 12, 25): date(2026, 12, 28),
    date(2027, 1, 1): date(2027, 1, 4),
    date(2027, 1, 8): date(2027, 1, 9),
}
# No collections for a bin between these dates (inclusive).
PAUSED = {
    "gardenwasteday": (date(2026, 12, 25), date(2027, 1, 8)),
}

HEADSUP_FROM = time(7, 0)
EVENING = (time(18, 0), time(23, 0))
MORNING = (time(6, 0), time(7, 40))


def log(msg):
    print(msg, flush=True)


def http(url, data=None, headers=None, timeout=20):
    req = urllib.request.Request(url, data=data, headers={"User-Agent": UA, **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8")


def next_from_council(code):
    d = json.loads(http(f"https://geoapi.dorsetcouncil.gov.uk/v1/Services/{code}/{UPRN}"))
    return date.fromisoformat(d["values"][0]["dateNextVisit"][:10])


def adjust(code, d):
    """Apply holiday changes to a usual date. None means that collection is cancelled."""
    lo, hi = PAUSED.get(code, (None, None))
    if lo and lo <= d <= hi:
        return None
    return SHIFTS.get(d, d)


def next_from_pattern(code, anchor, every, today):
    """Next collection on or after today from the usual pattern, holiday changes applied.
    Starts a fortnight back so a usual date that was pushed later isn't skipped."""
    d = anchor
    if today - timedelta(days=14) > anchor:
        d = anchor + timedelta(days=((today - timedelta(days=14) - anchor).days // every) * every)
    while True:
        real = adjust(code, d)
        if real and real >= today:
            return real
        d += timedelta(days=every)


def collections(today):
    """{date: [labels]} for each bin's next collection, plus whether we had to guess."""
    out, guessed = {}, False
    for code, (label, anchor, every) in SERVICES.items():
        try:
            d = next_from_council(code)
            if d < today:
                raise ValueError(f"stale date {d}")
            real = adjust(code, d)
            if real is None:  # cancelled over the holidays: next one after it
                real = next_from_pattern(code, anchor, every, d + timedelta(days=1))
            if real != d:
                log(f"{code}: council says {d}, holiday table says {real}")
            d = real
        except Exception as e:  # council down or stale: use the usual pattern
            log(f"council lookup failed for {code}: {e}")
            d, guessed = next_from_pattern(code, anchor, every, today), True
        out.setdefault(d, []).append(label)
    return out, guessed


def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            s = json.load(f)
    except (OSError, ValueError):
        s = {}
    s.setdefault("done", [])
    s.setdefault("headsup", [])
    return s


def save_state(s, today):
    cutoff = (today - timedelta(days=30)).isoformat()
    for k in ("done", "headsup"):
        s[k] = sorted(x for x in set(s[k]) if x >= cutoff)
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(s, f, indent=2)
        f.write("\n")


def done_taps():
    """Bodies of messages posted to the -done topic in the last 12h (ntfy's cache)."""
    try:
        raw = http(f"{NTFY}/{DONE_TOPIC}/json?poll=1&since=12h")
    except Exception as e:
        log(f"couldn't read Done taps: {e}")
        return set()
    taps = set()
    for line in raw.splitlines():
        try:
            m = json.loads(line)
        except ValueError:
            continue
        if m.get("event") == "message":
            taps.add(str(m.get("message", "")).strip())
    return taps


def push(title, body, key=None, priority=3):
    headers = {"Title": title, "Priority": str(priority), "Tags": "wastebasket"}
    if key:
        headers["Actions"] = (
            f"http, Done - they're out, {NTFY}/{DONE_TOPIC}, method=POST, body={key}, clear=true"
        )
    if MODE == "dry":
        log(f"[dry run] would push: {title} | {body} | {headers.get('Actions', '')}")
        return
    http(f"{NTFY}/{TOPIC}", data=body.encode("utf-8"), headers=headers)
    log(f"pushed: {title} | {body}")


def what(labels):
    return " + ".join(labels)


def nice(d):
    return d.strftime("%a %d %b").replace(" 0", " ")


def main():
    if not TOPIC or not UPRN:
        sys.exit("NTFY_TOPIC and UPRN must be set")
    if MODE == "walktest":
        return  # dog-walk test only
    now = datetime.fromisoformat(os.environ["NOW"]).replace(tzinfo=UK) if os.environ.get("NOW") else datetime.now(UK)
    today, t = now.date(), now.time()
    tomorrow = today + timedelta(days=1)
    log(f"now {now:%Y-%m-%d %H:%M} UK, mode {MODE}")

    state = load_state()
    taps = done_taps()
    for tap in taps:
        if len(tap) == 10 and tap[4] == "-" and tap not in state["done"]:
            state["done"].append(tap)
            log(f"Done tapped for {tap}")

    if MODE == "test":
        if "test" in taps:
            push("Bin nag: test", "Done button works - you're all set.", priority=2)
        else:
            push("Bin nag: test", "This is what a bin reminder looks like. Tap Done to check the button works.", key="test")
        save_state(state, today)
        return

    coll, guessed = collections(today)
    for d in sorted(coll):
        log(f"  next: {d}  {what(coll[d])}")
    caveat = " (council site was down - using the usual schedule, double-check)" if guessed else ""

    # Evening before / heads-up that morning
    if tomorrow in coll:
        key = tomorrow.isoformat()
        if key in state["done"]:
            log(f"{key}: already marked done")
        elif EVENING[0] <= t < EVENING[1]:
            push(
                "Bins out tonight",
                f"{what(coll[tomorrow])} - collected {nice(tomorrow)}. "
                f"This keeps coming every 20 min until you tap Done.{caveat}",
                key=key,
            )
        elif HEADSUP_FROM <= t < EVENING[0] and key not in state["headsup"]:
            push(
                "Bins tonight",
                f"{what(coll[tomorrow])} - collected {nice(tomorrow)}. "
                f"Reminders start at 6pm; tap Done if you do it earlier.{caveat}",
                key=key,
                priority=2,
            )
            state["headsup"].append(key)

    # Collection morning, if Done never came
    if today in coll:
        key = today.isoformat()
        if key not in state["done"] and MORNING[0] <= t < MORNING[1]:
            push(
                "BINS - collection is TODAY",
                f"{what(coll[today])} - still not marked as out. Quick, before the lorry comes.{caveat}",
                key=key,
                priority=4,
            )

    save_state(state, today)


if __name__ == "__main__":
    main()
