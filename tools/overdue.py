#!/usr/bin/env python3
"""Fails when an app has been failing for a week, and then once a week, so GitHub sends one email about it.

    tools/overdue.py [failing.json]

Meanwhile the last version that passed its tests stays live (tools/publish.py), and storytold's next release is tried
as soon as it is out. Often that one works.
"""
import datetime, json, os, sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def overdue(since, today):
    """The apps to report today."""
    ages = {app: (today - datetime.date.fromisoformat(day)).days for app, day in since.items()}
    return sorted(app for app, days in ages.items() if days > 0 and days % 7 == 0)


def main():
    path = sys.argv[1] if len(sys.argv) > 1 else os.path.join(ROOT, "failing.json")
    since = json.load(open(path)) if os.path.exists(path) else {}
    apps = overdue(since, datetime.datetime.now(datetime.timezone.utc).date())
    if apps:
        sys.exit("Our fixes have not fitted for a week or more, so an older version is live: " + ", ".join(apps) + ". See STATUS.md.")
    print("Nothing overdue. Failing now:", ", ".join(sorted(since)) or "nothing")


if __name__ == "__main__":
    main()
