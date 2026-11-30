"""
Turn a finished plan into a calendar file (.ics).

An .ics file is the plain-text format every calendar app understands: Google
Calendar, Apple Calendar, Outlook. Opening it adds the trip to your calendar.

What goes in:
  * one all-day event per day ("Day 2 in Jaipur: Amer Fort, Jal Mahal ...")
  * one timed event per stop, at the time the day plan expects you there

Times are worked out the same way the plan reads: the day starts at its
start_hour, each stop takes its visit_hours, and the hop between stops takes
the drive time we measured (or ~20 km/h through town when we only have the
straight-line distance). Indian Standard Time is converted to UTC, so the
events land at the right hour in any calendar, wherever the phone is.

Pure Python, no library: the format is simple enough, and this keeps the
dependency list short.
"""

from datetime import date, datetime, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30))
LATEST_HOUR = 22.0       # nothing in the calendar after 10 pm
CITY_KMH = 20.0          # same rough town speed the day planner uses


def _escape(text: str) -> str:
    """Commas, semicolons, backslashes and newlines are special in .ics."""
    return (str(text or "").replace("\\", "\\\\").replace(";", "\\;")
            .replace(",", "\\,").replace("\r\n", "\\n").replace("\n", "\\n"))


def _fold(line: str) -> list[str]:
    """Lines longer than 75 bytes must be split, continuation lines start with a space."""
    out, current = [], ""
    for ch in line:
        if len((current + ch).encode("utf-8")) > (75 if not out else 74):
            out.append(current)
            current = ch
        else:
            current += ch
    out.append(current)
    return [out[0]] + [" " + part for part in out[1:]]


def _utc_stamp(day: date, hour: float) -> str:
    minutes = int(round(hour * 60))
    local = datetime(day.year, day.month, day.day, tzinfo=IST) + timedelta(minutes=minutes)
    return local.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _leg_hours(stop: dict) -> float:
    if stop.get("drive_min") is not None:
        return float(stop["drive_min"]) / 60.0
    return float(stop.get("leg_km") or 0) / CITY_KMH


def stop_times(day: dict) -> list[tuple[dict, float, float]]:
    """[(stop, start_hour, end_hour)] for one day, in visiting order."""
    clock = float(day.get("start_hour") or 9.0)
    timeline = []
    for stop in day.get("stops") or []:
        clock += _leg_hours(stop)
        start = clock
        end = start + float(stop.get("visit_hours") or 1.5)
        if start >= LATEST_HOUR:
            break
        end = min(end, LATEST_HOUR)
        timeline.append((stop, round(start, 2), round(end, 2)))
        clock = end
    return timeline


def build_ics(plan: dict, city: str, uid_prefix: str, url: str = "") -> str:
    """The whole calendar file as a string."""
    now = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    city = (city or "your trip").split(",")[0].strip()
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Ghumi Ghumi//Trip planner//EN",
             "CALSCALE:GREGORIAN", "METHOD:PUBLISH", f"X-WR-CALNAME:{_escape('Trip to ' + city)}"]

    def event(uid: str, summary: str, description: str, start: str, end: str,
              all_day: bool = False, location: str = "", geo: tuple | None = None):
        lines.append("BEGIN:VEVENT")
        lines.append(f"UID:{uid}")
        lines.append(f"DTSTAMP:{now}")
        if all_day:
            lines.append(f"DTSTART;VALUE=DATE:{start}")
            lines.append(f"DTEND;VALUE=DATE:{end}")
            lines.append("TRANSP:TRANSPARENT")      # an all-day note, not "busy"
        else:
            lines.append(f"DTSTART:{start}")
            lines.append(f"DTEND:{end}")
        lines.append(f"SUMMARY:{_escape(summary)}")
        if description:
            lines.append(f"DESCRIPTION:{_escape(description)}")
        if location:
            lines.append(f"LOCATION:{_escape(location)}")
        if geo:
            lines.append(f"GEO:{geo[0]:.5f};{geo[1]:.5f}")
        if url:
            lines.append(f"URL:{url}")
        lines.append("END:VEVENT")

    for day in plan.get("days") or []:
        try:
            when = date.fromisoformat(str(day.get("date")))
        except ValueError:
            continue
        number = day.get("day_number", "")
        day_city = (day.get("city") or city).split(",")[0].strip()      # multi-city days say where
        names = [s.get("name", "") for s in day.get("stops") or []]
        headline = f"Day {number} in {day_city}" + (f": {', '.join(names[:4])}" if names else "")
        notes = [day.get("description") or "", day.get("travel_note") or ""]
        if day.get("lunch"):
            notes.append(f"Lunch: {day['lunch'].get('name', '')}")
        event(f"{uid_prefix}-day{number}@ghumi-ghumi", headline,
              "\n".join(n for n in notes if n), when.strftime("%Y%m%d"),
              (when + timedelta(days=1)).strftime("%Y%m%d"), all_day=True)

        for i, (stop, start, end) in enumerate(stop_times(day)):
            bits = [stop.get("why") or ""]
            if stop.get("ticket_inr"):
                bits.append(f"Entry about Rs {stop['ticket_inr']:,} per person")
            event(f"{uid_prefix}-day{number}-stop{i}@ghumi-ghumi", stop.get("name", "Stop"),
                  "\n".join(b for b in bits if b), _utc_stamp(when, start), _utc_stamp(when, end),
                  location=f"{stop.get('name', '')}, {day_city}",
                  geo=(stop["lat"], stop["lon"]) if "lat" in stop and "lon" in stop else None)

    lines.append("END:VCALENDAR")
    folded = []
    for line in lines:
        folded.extend(_fold(line))
    return "\r\n".join(folded) + "\r\n"
