#!/usr/bin/env python3
"""Fill a BambooHR timesheet for a 9/80 schedule.

Dry run by default; pass --submit to write entries.
Config: config.yaml next to this script (copy config.example.yaml).

Each workday starts from the configured schedule. Approved time off is removed
from the START of the day; holidays are removed from the END (a full holiday
cancels the day, a half holiday removes the last half of the scheduled hours).
Days that already have entries are left alone, except entries on a project
other than the configured one, which are moved to it.
"""
import argparse
import calendar
import datetime as dt
import json
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
import yaml

SCRIPT_DIR = Path(__file__).resolve().parent


# ---------- time helpers ----------

def parse_hhmm(s):
    """'08:30' -> 510 (minutes after midnight)."""
    h, m = s.split(":")
    return int(h) * 60 + int(m)


def format_hhmm(minutes):
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def span_hours(spans):
    return sum(end - start for start, end in spans) / 60


def trim(spans, hours, from_end=False):
    """Remove `hours` from the start (or end) of the day's spans, keeping the lunch gap."""
    remaining = round(hours * 60)
    ordered = list(reversed(spans)) if from_end else list(spans)
    out = []
    for start, end in ordered:
        length = end - start
        if remaining >= length:
            remaining -= length
            continue
        out.append((start, end - remaining) if from_end else (start + remaining, end))
        remaining = 0
    return list(reversed(out)) if from_end else out


# ---------- config ----------

@dataclass(frozen=True)
class Holiday:
    amount: str | float  # "full", "half", or a number of hours
    name: str

    def hours(self, scheduled):
        if self.amount == "full":
            return scheduled
        if self.amount == "half":
            return scheduled / 2
        return min(float(self.amount), scheduled)


@dataclass
class Config:
    company_domain: str
    employee_id: int
    api_key: str
    project: str
    flex_anchor: dt.date
    schedule: dict          # 'mon_thu' / 'friday' -> [(start_min, end_min)]
    holidays: dict          # date -> Holiday (overrides / additions to the API feed)
    holiday_ignore: set
    period_split_day: int = 15

    def pay_period(self, day):
        """Semi-monthly: 1st..split and split+1..end of month."""
        split = self.period_split_day
        if day.day <= split:
            return day.replace(day=1), day.replace(day=split)
        last = calendar.monthrange(day.year, day.month)[1]
        return day.replace(day=split + 1), day.replace(day=last)

    def is_flex_friday(self, day):
        return day.weekday() == 4 and (day - self.flex_anchor).days % 14 == 0

    def spans(self, day):
        return self.schedule["friday" if day.weekday() == 4 else "mon_thu"]


def parse_holiday(day, value):
    """'full|half|<hours> - Name' (name optional) -> Holiday."""
    amount, _, name = str(value).partition(" - ")
    amount = amount.strip().lower()
    if amount not in ("full", "half"):
        try:
            amount = float(amount)
        except ValueError:
            sys.exit(f"config holidays: {day}: expected 'full', 'half' or hours, got {value!r}")
    return Holiday(amount, name.strip() or "holiday")


def load_config(path):
    if not path.exists():
        sys.exit(f"{path} not found. Copy config.example.yaml to config.yaml and fill it in.")
    with open(path) as f:
        raw = yaml.safe_load(f) or {}

    required = ["company_domain", "employee_id", "project", "flex_friday_anchor", "schedule"]
    missing = [k for k in required if not raw.get(k)]
    if missing:
        sys.exit(f"{path}: missing {', '.join(missing)}")
    api_key = raw.get("api_key") or os.environ.get("BAMBOOHR_API_KEY")
    if not api_key:
        sys.exit(f"{path}: set api_key (or env BAMBOOHR_API_KEY)")

    return Config(
        company_domain=raw["company_domain"],
        employee_id=raw["employee_id"],
        api_key=api_key,
        project=raw["project"],
        flex_anchor=dt.date.fromisoformat(str(raw["flex_friday_anchor"])),
        schedule={k: [(parse_hhmm(a), parse_hhmm(b)) for a, b in raw["schedule"][k]]
                  for k in ("mon_thu", "friday")},
        holidays={dt.date.fromisoformat(str(d)): parse_holiday(d, v)
                  for d, v in (raw.get("holidays") or {}).items()},
        holiday_ignore=set(raw.get("holiday_ignore") or []),
        period_split_day=raw.get("period_split_day", 15),
    )


# ---------- BambooHR API ----------
# Shapes below were confirmed against a live account on 2026-11-30.
# Spec: https://openapi.bamboohr.io/main/latest/docs/openapi/public-openapi.yaml

@dataclass
class TimeOff:
    amount: float
    unit: str       # 'hours' or 'days'
    type: str       # e.g. 'Sick Leave'

    def hours(self, scheduled):
        return self.amount * scheduled if self.unit == "days" else self.amount


@dataclass
class Entry:
    """A clock entry already on the timesheet (times in the employee's local zone)."""
    id: int
    start: int      # minutes after midnight
    end: int
    hours: float
    project_id: int | None
    project: str
    note: str | None = None


class ApiError(Exception):
    pass


HTTP_HINTS = {
    400: "bad request: invalid dates, times or project",
    401: "invalid API key",
    403: "API access off, or your account can't edit this timesheet",
    404: "employee or entry not found",
    406: "entry is beyond the end of the current pay period",
    409: "conflicting/overlapping entry, or timesheet type mismatch",
    412: "company timezone/config problem",
}


def local_minutes(timestamp, tz):
    t = dt.datetime.fromisoformat(timestamp)
    if tz:
        t = t.astimezone(ZoneInfo(tz))
    return t.hour * 60 + t.minute


class Bamboo:
    def __init__(self, domain, key):
        self.base = f"https://{domain}.bamboohr.com/api/v1"
        self.session = requests.Session()
        self.session.auth = (key, "x")  # API key as username, any password
        self.session.headers["Accept"] = "application/json"

    def get(self, path, **params):
        r = self.session.get(self.base + path, params=params, timeout=30)
        self._check(r)
        return r.json()

    def post(self, path, body):
        r = self.session.post(self.base + path, json=body, timeout=30)
        self._check(r)
        return r.json() if r.content else {}

    @staticmethod
    def _check(r):
        if not r.ok:
            hint = HTTP_HINTS.get(r.status_code, "")
            raise ApiError(f"HTTP {r.status_code} {r.url}\n  hint: {hint}\n  {r.text[:500]}")

    def time_off(self, employee_id, start, end):
        """{date: [TimeOff]} from approved requests. `dates` maps day -> amount."""
        data = self.get("/time_off/requests", start=start.isoformat(), end=end.isoformat(),
                        employeeId=employee_id, status="approved")
        out = {}
        for req in data:
            unit = req["amount"]["unit"]
            name = req["type"]["name"]
            for day, amount in (req.get("dates") or {}).items():
                if float(amount):
                    out.setdefault(dt.date.fromisoformat(day), []).append(
                        TimeOff(float(amount), unit, name))
        return out

    def holidays(self, start, end):
        """{date: name} from the who's-out feed (no hours in the feed)."""
        data = self.get("/time_off/whos_out", start=start.isoformat(), end=end.isoformat())
        out = {}
        for item in data:
            if item["type"] != "holiday":
                continue
            day = dt.date.fromisoformat(item["start"])
            while day <= dt.date.fromisoformat(item["end"]):
                out[day] = item["name"]
                day += dt.timedelta(days=1)
        return out

    def entries(self, employee_id, start, end):
        """{date: [Entry]} already on the timesheet, sorted by start time."""
        data = self.get("/time_tracking/timesheet_entries", start=start.isoformat(),
                        end=end.isoformat(), employeeIds=str(employee_id))
        out = {}
        for e in data:
            if str(e["employeeId"]) != str(employee_id):
                continue
            project = (e.get("projectInfo") or {}).get("project") or {}
            out.setdefault(dt.date.fromisoformat(e["date"]), []).append(Entry(
                id=e["id"],
                start=local_minutes(e["start"], e.get("timezone")),
                end=local_minutes(e["end"], e.get("timezone")),
                hours=float(e["hours"]),
                project_id=project.get("id"),
                project=project.get("name") or "(no project)",
                note=e.get("note"),
            ))
        for day_entries in out.values():
            day_entries.sort(key=lambda x: x.start)
        return out

    def projects(self, employee_id):
        """[{id, name, tasks}]. Not in the public spec, but works."""
        return self.get(f"/time_tracking/employees/{employee_id}/projects")

    def store_entries(self, employee_id, entries):
        """Create clock entries; an entry with an 'id' updates that entry instead."""
        body = {"entries": [{"employeeId": employee_id, **e} for e in entries]}
        return self.post("/time_tracking/clock_entries/store", body)


def resolve_project(name, projects):
    """Project name (case/whitespace-insensitive) -> project id."""
    def norm(s):
        return " ".join(str(s).split()).lower()
    for p in projects:
        if norm(p["name"]) == norm(name):
            return p["id"]
    names = "\n  ".join(p["name"] for p in projects)
    sys.exit(f"Project {name!r} not found. Your projects:\n  {names}")


def merge_holidays(feed, overrides, ignore):
    """Feed {date: name} + config {date: Holiday} -> {date: Holiday}.
    Config sets the amount; the feed's name wins when both have the day."""
    merged = {day: Holiday("full", name) for day, name in feed.items() if name not in ignore}
    for day, h in overrides.items():
        merged[day] = Holiday(h.amount, feed.get(day, h.name))
    return merged


# ---------- planning ----------

@dataclass
class DayPlan:
    date: dt.date
    flex: bool = False
    time_off: list = field(default_factory=list)    # [(hours, type)]
    holiday: tuple | None = None                          # (hours, name)
    new: list = field(default_factory=list)         # [(start_min, end_min)] to create
    existing: list = field(default_factory=list)    # [Entry] already entered
    to_move: list = field(default_factory=list)     # [Entry] on the wrong project

    @property
    def worked(self):
        if self.existing:
            return sum(e.hours for e in self.existing)
        return span_hours(self.new)


def plan_period(cfg, start, end, time_off, holidays, existing, project_id):
    """One DayPlan per weekday in [start, end]."""
    days = []
    day = start
    while day <= end:
        if day.weekday() < 5:
            days.append(plan_day(cfg, day, time_off.get(day, []), holidays.get(day),
                                 existing.get(day, []), project_id))
        day += dt.timedelta(days=1)
    return days


def plan_day(cfg, day, time_off, holiday, existing, project_id):
    plan = DayPlan(day)
    if cfg.is_flex_friday(day):
        plan.flex = True
        return plan

    spans = cfg.spans(day)
    scheduled = span_hours(spans)
    plan.time_off = [(t.hours(scheduled), t.type) for t in time_off]
    if holiday:
        plan.holiday = (holiday.hours(scheduled), holiday.name)

    if existing:
        plan.existing = existing
        plan.to_move = [e for e in existing if e.project_id != project_id]
    else:
        off = sum(h for h, _ in plan.time_off)
        hol = plan.holiday[0] if plan.holiday else 0
        plan.new = trim(trim(spans, off), hol, from_end=True)
    return plan


def tally(days):
    """{time off type: hours}, with holidays under 'Holiday'."""
    out = {}
    for d in days:
        if d.holiday:
            out["Holiday"] = out.get("Holiday", 0) + d.holiday[0]
        for hours, kind in d.time_off:
            out[kind] = out.get(kind, 0) + hours
    return out


# ---------- output ----------

def describe(d, project):
    if d.flex:
        return "Flex Friday"
    parts = [f"{h:g}h {kind}" for h, kind in d.time_off]
    if d.holiday:
        parts.append(f"{d.holiday[0]:g}h holiday - {d.holiday[1]}")
    note = ", ".join(parts)
    if d.existing:
        note = "already entered" + (f" [{note}]" if note else "")
    if d.to_move:
        wrong = ", ".join(sorted({e.project for e in d.to_move}))
        note += f"; project {wrong} -> {project}"
    return note


def print_days(days, project):
    for d in days:
        spans = [(e.start, e.end) for e in d.existing] or d.new
        shown = ", ".join(f"{format_hhmm(a)}-{format_hhmm(b)}" for a, b in spans) or "-"
        print(f"  {d.date} {d.date:%a}  {d.worked:>4.1f}h  {shown:<26} {describe(d, project)}")


def print_tally(days, project):
    off = tally(days)
    worked = sum(d.worked for d in days)
    new_days = sum(1 for d in days if d.new)
    entered = sum(1 for d in days if d.existing)

    print("\nTally")
    for kind, hours in sorted(off.items()):
        print(f"  {kind:<20} {hours:>6.1f}h")
    print(f"  {'Time off total':<20} {sum(off.values()):>6.1f}h")
    print(f"  {'Worked':<20} {worked:>6.1f}h  ({new_days} new days"
          + (f", {entered} already entered)" if entered else ")"))
    print(f"  {'TOTAL':<20} {worked + sum(off.values()):>6.1f}h  "
          "<- compare with HR's expected hours")

    moves = sum(len(d.to_move) for d in days)
    if moves:
        print(f"  {moves} existing entr(ies) on {sum(1 for d in days if d.to_move)} "
              f"day(s) will be moved to {project}")


def submit(api, cfg, days, project_id):
    print("\nSubmitting...")
    for d in days:
        if d.new:
            api.store_entries(cfg.employee_id, [
                {"date": d.date.isoformat(), "start": format_hhmm(a),
                 "end": format_hhmm(b), "projectId": project_id} for a, b in d.new])
            print(f"  posted {d.date}")
    for d in days:
        if d.to_move:
            moved = []
            for e in d.to_move:
                payload = {"id": e.id, "date": d.date.isoformat(), "start": format_hhmm(e.start),
                           "end": format_hhmm(e.end), "projectId": project_id}
                if e.note:
                    payload["note"] = e.note
                moved.append(payload)
            api.store_entries(cfg.employee_id, moved)
            print(f"  updated {d.date} -> {cfg.project}")


# ---------- CLI ----------

def parse_args():
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--config", type=Path, default=SCRIPT_DIR / "config.yaml")
    p.add_argument("--date", type=dt.date.fromisoformat,
                   help="any date in the target pay period (default: today)")
    p.add_argument("--start", type=dt.date.fromisoformat, help="custom range start (needs --end)")
    p.add_argument("--end", type=dt.date.fromisoformat, help="custom range end (needs --start)")
    p.add_argument("--submit", action="store_true", help="write entries to BambooHR")
    p.add_argument("--list-projects", action="store_true", help="print project IDs and names")
    p.add_argument("--shell", action="store_true",
                   help="open a Python shell with `api`, `cfg`, `emp` ready")
    args = p.parse_args()

    if args.date and (args.start or args.end):
        p.error("use either --date or --start/--end, not both")
    if bool(args.start) != bool(args.end):
        p.error("--start and --end must be given together")
    if args.start and args.start > args.end:
        p.error("--start must be on or before --end")
    return args


def open_shell(api, cfg):
    ns = {"api": api, "cfg": cfg, "emp": cfg.employee_id, "dt": dt, "json": json}
    banner = ("api = Bamboo client: api.get(path, **params), api.post(path, body)\n"
              "cfg, emp, dt, json\n"
              "e.g. api.get('/time_off/whos_out', start='2026-12-01', end='2026-12-31')")
    try:
        from IPython import start_ipython
    except ImportError:
        import code
        code.interact(banner=banner, local=ns)
    else:
        print(banner)
        start_ipython(argv=[], user_ns=ns)


def main():
    args = parse_args()
    cfg = load_config(args.config)
    api = Bamboo(cfg.company_domain, cfg.api_key)

    if args.shell:
        return open_shell(api, cfg)
    projects = api.projects(cfg.employee_id)
    if args.list_projects:
        for p in projects:
            print(f"  {p['id']:>4}  {p['name']}")
        return
    project_id = resolve_project(cfg.project, projects)

    if args.start:
        start, end = args.start, args.end
    else:
        start, end = cfg.pay_period(args.date or dt.date.today())

    holidays = merge_holidays(api.holidays(start, end), cfg.holidays, cfg.holiday_ignore)
    days = plan_period(cfg, start, end,
                       time_off=api.time_off(cfg.employee_id, start, end),
                       holidays=holidays,
                       existing=api.entries(cfg.employee_id, start, end),
                       project_id=project_id)

    print(f"Period {start} -> {end}   ({'SUBMIT' if args.submit else 'dry run'})")
    print_days(days, cfg.project)
    print_tally(days, cfg.project)

    if args.submit:
        submit(api, cfg, days, project_id)
    elif any(d.new or d.to_move for d in days):
        print("Dry run only. Re-run with --submit to write.")


if __name__ == "__main__":
    try:
        main()
    except (ApiError, requests.RequestException) as e:
        sys.exit(str(e))
