"""MCP tool wrapping the calendar-availability skill."""

import sys
import os
import json
from datetime import datetime, timedelta, date, time
from urllib.request import urlopen, Request
from urllib.error import URLError

import pytz
from mcp.server import Server
from mcp.types import Tool, TextContent

try:
    from icalendar import Calendar
except ImportError:
    raise ImportError("icalendar package required: pip install icalendar")


DEFAULT_ICS_URL = "https://manageapi.calendarbridge.com/public/feed/001b30c1-b8aa-4ad4-adfa-fb9ba859a8e8/ics"


# ── Calendar helpers (bundled from check_availability.py) ──


def fetch_ics(url: str) -> str:
    req = Request(url, headers={"User-Agent": "CalendarAvailability/1.0"})
    try:
        with urlopen(req, timeout=15) as resp:
            return resp.read().decode("utf-8", errors="replace")
    except URLError as e:
        raise RuntimeError(f"Could not fetch ICS feed: {e}")


def parse_events(ics_text: str, tz, range_start: datetime, range_end: datetime):
    cal = Calendar.from_ical(ics_text)
    events = []

    for component in cal.walk():
        if component.name != "VEVENT":
            continue

        dtstart = component.get("dtstart")
        dtend = component.get("dtend")
        if not dtstart:
            continue

        start = dtstart.dt
        end = dtend.dt if dtend else None

        if isinstance(start, date) and not isinstance(start, datetime):
            start = tz.localize(datetime.combine(start, time.min))
            if end and isinstance(end, date) and not isinstance(end, datetime):
                end = tz.localize(datetime.combine(end, time.min))
            elif not end:
                end = start + timedelta(days=1)
            is_all_day = True
        else:
            if start.tzinfo is None:
                start = tz.localize(start)
            else:
                start = start.astimezone(tz)
            if end:
                if end.tzinfo is None:
                    end = tz.localize(end)
                else:
                    end = end.astimezone(tz)
            else:
                end = start + timedelta(hours=1)
            is_all_day = False

        rrule = component.get("rrule")
        if rrule:
            try:
                from dateutil.rrule import rrulestr
                duration = end - start
                rule_str = rrule.to_ical().decode("utf-8")
                rule = rrulestr(f"RRULE:{rule_str}", dtstart=start)
                for occurrence in rule.between(range_start - duration, range_end, inc=True):
                    if occurrence.tzinfo is None:
                        occurrence = occurrence.replace(tzinfo=tz)
                    occ_end = occurrence + duration
                    if occurrence < range_end and occ_end > range_start:
                        events.append({
                            "summary": str(component.get("summary", "No Title")),
                            "start": occurrence,
                            "end": occ_end,
                            "location": str(component.get("location", "")) or None,
                            "description": str(component.get("description", ""))[:200] or None,
                            "all_day": is_all_day,
                            "status": str(component.get("status", "CONFIRMED")),
                        })
                continue
            except Exception:
                pass

        if start < range_end and end > range_start:
            events.append({
                "summary": str(component.get("summary", "No Title")),
                "start": start,
                "end": end,
                "location": str(component.get("location", "")) or None,
                "description": str(component.get("description", ""))[:200] or None,
                "all_day": is_all_day,
                "status": str(component.get("status", "CONFIRMED")),
            })

    events.sort(key=lambda e: e["start"])
    return events


def compute_free_slots(events, range_start, range_end, work_start_hour, work_start_min, work_end_hour, work_end_min, tz):
    free_slots = []
    current = range_start.date()
    end_date = range_end.date()

    while current <= end_date:
        day_work_start = tz.localize(datetime.combine(current, time(work_start_hour, work_start_min)))
        day_work_end = tz.localize(datetime.combine(current, time(work_end_hour, work_end_min)))

        if current.weekday() >= 5:
            current += timedelta(days=1)
            continue

        slot_start = max(day_work_start, range_start)
        slot_end = min(day_work_end, range_end)

        if slot_start >= slot_end:
            current += timedelta(days=1)
            continue

        day_events = [
            e for e in events
            if not e["all_day"] and e["start"] < slot_end and e["end"] > slot_start
        ]
        day_events.sort(key=lambda e: e["start"])

        cursor = slot_start
        for event in day_events:
            event_start = max(event["start"], slot_start)
            event_end = min(event["end"], slot_end)
            if cursor < event_start:
                free_slots.append({"start": cursor, "end": event_start})
            cursor = max(cursor, event_end)

        if cursor < slot_end:
            free_slots.append({"start": cursor, "end": slot_end})

        current += timedelta(days=1)

    return free_slots


# ── MCP tool registration ──


def _parse_time_arg(s: str) -> tuple[int, int]:
    if ":" in s:
        h, m = s.split(":")
        return int(h), int(m)
    return int(s), 0


def register_tools(app: Server):

    @app.list_tools()
    async def list_tools() -> list[Tool]:
        return [
            Tool(
                name="check_calendar_availability",
                description=(
                    "Check calendar availability by fetching the user's CalendarBridge ICS feed. "
                    "Returns scheduled events and free time slots during work hours. "
                    "Use when the user asks about their availability, free time, schedule, "
                    "upcoming meetings, or anything related to their calendar."
                ),
                inputSchema={
                    "type": "object",
                    "properties": {
                        "start_date": {
                            "type": "string",
                            "description": "Start date in YYYY-MM-DD format. Defaults to today.",
                        },
                        "end_date": {
                            "type": "string",
                            "description": "End date in YYYY-MM-DD format. Defaults to start_date + 7 days.",
                        },
                        "work_hours": {
                            "type": "string",
                            "description": "Work hours range, e.g. '7:30-18'. Defaults to '7:30-18'.",
                        },
                        "timezone": {
                            "type": "string",
                            "description": "Timezone name. Defaults to 'America/Chicago'.",
                        },
                    },
                    "required": [],
                },
            )
        ]

    @app.call_tool()
    async def call_tool(name: str, arguments: dict) -> list[TextContent]:
        if name == "check_calendar_availability":
            return await _check_availability(arguments)
        raise ValueError(f"Unknown tool: {name}")


async def _check_availability(args: dict) -> list[TextContent]:
    tz = pytz.timezone(args.get("timezone", "America/Chicago"))
    today = datetime.now(tz).date()

    start_date = (
        datetime.strptime(args["start_date"], "%Y-%m-%d").date()
        if args.get("start_date")
        else today
    )
    end_date = (
        datetime.strptime(args["end_date"], "%Y-%m-%d").date()
        if args.get("end_date")
        else start_date + timedelta(days=7)
    )

    work_hours = args.get("work_hours", "7:30-18")
    work_start_h, work_start_m = _parse_time_arg(work_hours.split("-")[0])
    work_end_h, work_end_m = _parse_time_arg(work_hours.split("-")[1])

    range_start = tz.localize(datetime.combine(start_date, time(0, 0)))
    range_end = tz.localize(datetime.combine(end_date, time(23, 59, 59)))

    try:
        ics_text = fetch_ics(DEFAULT_ICS_URL)
    except RuntimeError as e:
        return [TextContent(type="text", text=json.dumps({"error": str(e)}))]

    events = parse_events(ics_text, tz, range_start, range_end)
    free_slots = compute_free_slots(
        events, range_start, range_end,
        work_start_h, work_start_m, work_end_h, work_end_m, tz,
    )

    work_start_str = f"{work_start_h}:{work_start_m:02d}"
    work_end_str = f"{work_end_h}:{work_end_m:02d}"

    output = {
        "range": {"start": str(start_date), "end": str(end_date)},
        "timezone": args.get("timezone", "America/Chicago"),
        "work_hours": f"{work_start_str}-{work_end_str}",
        "events": [
            {
                "summary": e["summary"],
                "start": e["start"].isoformat(),
                "end": e["end"].isoformat(),
                "all_day": e["all_day"],
                "location": e["location"],
            }
            for e in events
        ],
        "free_slots": [
            {
                "start": s["start"].isoformat(),
                "end": s["end"].isoformat(),
                "duration_minutes": int((s["end"] - s["start"]).total_seconds() / 60),
            }
            for s in free_slots
        ],
    }

    return [TextContent(type="text", text=json.dumps(output, indent=2))]
