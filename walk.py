#!/usr/bin/env python3
"""
walk: one ntfy push at 7am saying when to walk the dogs today.

Runs inside the bin-nag workflow. On the first run from 07:00 (before noon) it
pulls today's hourly rain forecast for Ferndown from Open-Meteo (Met Office,
ECMWF and DWD ICON models, blended, Met Office weighted highest), then finds
the driest 1-hour walk that starts after sunrise (and after a 07:00 departure)
and ends by sunset. Allows 10 min drive each way.

Env: NTFY_TOPIC (pushes go to NTFY_TOPIC-walk), MODE = normal | walktest | dry,
NOW (ISO, testing only)
"""
import json
import os
import sys
import urllib.request
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

UK = ZoneInfo("Europe/London")
NTFY = os.environ.get("NTFY_SERVER", "https://ntfy.sh")
TOPIC = os.environ.get("NTFY_TOPIC", "")
WALK_TOPIC = TOPIC + "-walk"
MODE = os.environ.get("MODE", "normal").strip() or "normal"
STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "state.json")
UA = "bin-nag walk (personal dog-walk planner)"

LAT, LON = 50.807, -1.899  # Ferndown
MODELS = {"ukmo_seamless": 0.5, "ecmwf_ifs025": 0.3, "icon_seamless": 0.2}
LEAVE_FROM = time(7, 0)
SEND_WINDOW = (time(7, 0), time(12, 0))
DRIVE = timedelta(minutes=10)
WALK = timedelta(minutes=60)
STEP = timedelta(minutes=15)
LOW, HIGH = 25, 55  # % rain chance: below LOW = low, LOW..HIGH = moderate, above = high


def log(msg):
    print(msg, flush=True)


def http(url, data=None, headers=None, timeout=20):
    req = urllib.request.Request(url, data=data, headers={"User-Agent": UA, **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8")


def forecast():
    url = (
        "https://api.open-meteo.com/v1/forecast"
        f"?latitude={LAT}&longitude={LON}"
        "&hourly=precipitation_probability,precipitation"
        f"&models={','.join(MODELS)}"
        "&daily=sunrise,sunset&timezone=Europe%2FLondon&forecast_days=1"
    )
    d = json.loads(http(url))
    h = d["hourly"]
    hours = []
    for i, ts in enumerate(h["time"]):
        prob = mm = wsum = 0.0
        for m, w in MODELS.items():
            p, r = h.get(f"precipitation_probability_{m}", [None])[i], h.get(f"precipitation_{m}", [None])[i]
            if p is None and r is None:
                continue
            if p is None:  # model gives amount only: treat any real rain as likely
                p = 70 if r >= 0.2 else 0
            prob += w * p
            mm += w * (r or 0)
            wsum += w
        if wsum:
            hours.append((datetime.fromisoformat(ts).replace(tzinfo=UK), prob / wsum, mm / wsum))
    dl = d["daily"]
    sun = lambda k: datetime.fromisoformat(next(v[0] for key, v in dl.items() if key.startswith(k))).replace(tzinfo=UK)
    return hours, sun("sunrise"), sun("sunset")


def window_rain(hours, start, end):
    """Overlap-weighted average and worst rain chance, and total mm, for [start, end)."""
    tot = worst = mm = mins = 0.0
    for t, p, r in hours:
        ov = (min(end, t + timedelta(hours=1)) - max(start, t)).total_seconds() / 60
        if ov > 0:
            tot += p * ov
            mm += r * ov / 60
            mins += ov
            worst = max(worst, p)
    return (tot / mins if mins else 0), worst, mm


def level(p):
    return "low" if p < LOW else "moderate" if p < HIGH else "high"


def hm(t):
    return t.strftime("%H:%M")


def plan(now):
    hours, sunrise, sunset = forecast()
    day = now.date()
    earliest = max(sunrise, datetime.combine(day, LEAVE_FROM, UK) + DRIVE)
    # round up to the next quarter hour
    earliest += timedelta(minutes=(-earliest.minute) % 15, seconds=-earliest.second)
    latest = sunset - WALK
    cands = []
    s = earliest
    while s <= latest:
        avg, worst, mm = window_rain(hours, s, s + WALK)
        cands.append((avg * 0.6 + worst * 0.4 + mm * 20, s, avg, worst, mm))
        s += STEP
    if not cands:
        return "Dog walk", f"Not enough daylight for a full walk today (light {hm(sunrise)}-{hm(sunset)})."

    leave_by = latest - DRIVE
    light = f"Light {hm(sunrise)}-{hm(sunset)}, leave by {hm(leave_by)} at the latest."
    if all(c[3] < LOW and c[4] < 0.2 for c in cands):
        return "Dog walk: dry all day", f"Go whenever. {light}"

    ranked = sorted(cands, key=lambda c: (round(c[0]), c[1]))
    best = ranked[0]
    backup = next((c for c in ranked[1:] if abs(c[1] - best[1]) >= timedelta(minutes=90)), None)

    def line(tag, c):
        _, st, avg, worst, mm = c
        return (f"{tag}: leave {hm(st - DRIVE)}, walk {hm(st)}-{hm(st + WALK)} "
                f"- {level(worst)} rain chance ({worst:.0f}%)")

    lines = [line("Best", best)]
    if backup and backup[3] < HIGH:
        lines.append(line("Backup", backup))
    blocks = []  # contiguous hours with a high rain chance, within daylight
    for t, p, _ in hours:
        if p >= HIGH and earliest - timedelta(hours=1) < t < sunset:
            if blocks and blocks[-1][1] == t:
                blocks[-1][1] = t + timedelta(hours=1)
            else:
                blocks.append([t, t + timedelta(hours=1)])
    if blocks:
        lines.append("Avoid " + ", ".join(f"{hm(a)}-{hm(b)}" for a, b in blocks) + " (high chance of rain)")
    lines.append(light)
    title = "Dog walk: wet all day" if best[3] >= HIGH else f"Dog walk: go at {hm(best[1] - DRIVE)}"
    return title, "\n".join(lines)


def push(title, body):
    if MODE == "dry":
        log(f"[dry run] would push to walk topic: {title}\n{body}")
        return
    http(f"{NTFY}/{WALK_TOPIC}", data=body.encode("utf-8"),
         headers={"Title": title, "Priority": "3", "Tags": "dog"})
    log(f"pushed: {title} | {body}")


def main():
    if not TOPIC:
        sys.exit("NTFY_TOPIC must be set")
    now = datetime.fromisoformat(os.environ["NOW"]).replace(tzinfo=UK) if os.environ.get("NOW") else datetime.now(UK)
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            state = json.load(f)
    except (OSError, ValueError):
        state = {}
    today = now.date().isoformat()
    if MODE == "normal":
        if not (SEND_WINDOW[0] <= now.time() < SEND_WINDOW[1]) or state.get("walk") == today:
            return
    elif MODE == "test":
        return  # bin test runs don't send a walk push (use MODE=walktest)
    try:
        title, body = plan(now)
    except Exception as e:
        log(f"forecast failed: {e}")
        title, body = "Dog walk", "Couldn't get today's forecast - check the weather app before you go."
    push(title, body)
    if MODE == "normal":
        state["walk"] = today
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2)
            f.write("\n")


if __name__ == "__main__":
    main()
