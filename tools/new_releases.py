#!/usr/bin/env python3
"""Prints the apps to build as a JSON list.

    tools/new_releases.py scheduled            the apps whose newest storytold release has not been tried yet
    tools/new_releases.py all [app ...]        the named apps, or every app in overrides.json

"Tried" is recorded in tried.json by tools/publish.py, so a release that failed is not retried until the next one.
The exception is an app whose last good version has been kept for too long (tools/publish.py KEEP_DAYS): it is tried
once more, and when it fails again it goes back to storytold's release.
"""
import json, os, sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import prepare  # noqa: E402
import publish  # noqa: E402

apps = sorted(json.load(open(os.path.join(prepare.ROOT, "overrides.json")))["apps"])
mode = sys.argv[1] if len(sys.argv) > 1 else "all"
if mode == "scheduled":
    path = os.path.join(prepare.ROOT, "tried.json")
    tried = json.load(open(path)) if os.path.exists(path) else {}
    failing = publish.read_failing()
    with open(os.path.join(prepare.ROOT, "manifest.json")) as f:
        manifest = json.load(f)
    apps = [a for a in apps if publish.too_old(a, manifest, failing) or prepare.latest_release(a) != tried.get(a)]
elif sys.argv[2:]:
    unknown = [a for a in sys.argv[2:] if a not in apps]
    if unknown:
        sys.exit(f"not in overrides.json: {' '.join(unknown)}")
    apps = sys.argv[2:]
print(json.dumps(apps))
