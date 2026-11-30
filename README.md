# bamboohr-timesheet

Fills in a BambooHR timesheet for a 9/80 schedule: 9-hour days Monday to Thursday, 8-hour Fridays, and every other Friday off. All hours are charged to one project.

It reads your time off, company holidays, and existing entries from BambooHR, works out each day's clock entries, and shows a summary. Nothing is written until you pass `--submit`.

## Setup

```sh
pip install -r requirements.txt
cp config.example.yaml config.yaml
chmod 600 config.yaml
```

Edit `config.yaml`:

- `company_domain`: the `yourcompany` part of `yourcompany.bamboohr.com`
- `employee_id`: the number in your BambooHR profile URL
- `api_key`: in BambooHR, click your avatar, then **API Keys**, then **Add New Key**
- `flex_friday_anchor`: any Friday you have off
- `project`: run `python fill_timesheet.py --list-projects` and copy the name

`config.yaml` is gitignored because it holds your API key.

## Usage

```sh
python fill_timesheet.py                      # dry run for the current pay period
python fill_timesheet.py --date 2026-12-20    # dry run for the period containing that date
python fill_timesheet.py --submit             # write the entries to BambooHR
python fill_timesheet.py --start 2026-12-01 --end 2026-12-05   # custom range
python fill_timesheet.py --list-projects      # project names and IDs
python fill_timesheet.py --shell              # Python REPL with `api`, `cfg`, `emp` loaded
```

Example output:

```
Period 2026-12-16 -> 2026-12-31   (dry run)
  2026-12-16 Wed   9.0h  08:30-12:00, 12:30-18:00
  2026-12-18 Fri   0.0h  -                          Flex Friday
  2026-12-24 Thu   0.0h  -                          9h holiday - Christmas Eve (US)
  2026-12-31 Thu   4.5h  08:30-12:00, 12:30-13:30   4.5h holiday - New Year's Eve (US)
  ...

Tally
  Holiday                21.5h
  Time off total         21.5h
  Worked                 76.5h  (9 new days)
  TOTAL                  98.0h  <- compare with HR's expected hours
```

Check that TOTAL matches the hours HR expects for the period before you submit.

## How hours are worked out

- **Pay periods** run from the 1st to the 15th and from the 16th to the end of the month.
- **Flex Fridays** are every 14 days from `flex_friday_anchor`. They're skipped.
- **Time off** comes from your approved time-off requests and is removed from the start of the day. For example, 2h of sick leave means you start at 10:30.
- **Holidays** come from BambooHR's who's-out feed. Each one counts as that day's scheduled hours and is removed from the end of the day. The feed doesn't include hours, so half days have to be marked as `half` under `holidays:` in the config. That list can also add holidays the feed misses.
- **Days that already have entries** are skipped, but their hours still count toward the totals. Running the script again won't create duplicates.
- **Existing entries on a different project** are moved to the configured project. Their times are kept.

## BambooHR API

- API docs: https://documentation.bamboohr.com/
- OpenAPI spec: https://openapi.bamboohr.io/main/latest/docs/openapi/public-openapi.yaml

Endpoints used:

| Purpose | Endpoint |
|---|---|
| Time off | `GET /api/v1/time_off/requests` |
| Holidays | `GET /api/v1/time_off/whos_out` |
| Existing entries | `GET /api/v1/time_tracking/timesheet_entries` |
| Projects | `GET /api/v1/time_tracking/employees/{id}/projects` (not in the spec, but it works) |
| Create or update entries | `POST /api/v1/time_tracking/clock_entries/store` |
