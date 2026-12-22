#!/usr/bin/env python3
"""Publishes the builds of one workflow run and rewrites manifest.json, STATUS.md and failing.json.

    tools/publish.py <results dir> [app...]     (each app's prepare result.json and zip in <results dir>/result-<app>/;
                                                 with app names, only those are touched)

When TESTS_DIR is set, a built app is published only if <TESTS_DIR>/tests-<part>.json (tools/test_patch.py) says
of every part that its tests passed. When START_DIR is set, it is published only if <START_DIR>/start-<app>/start.json
(tools/start_check.py) says that this very zip starts and runs in a browser. When CHANGES_DIR is set, it is published only
if <CHANGES_DIR>/changes-<app>/changes.json (tools/change_check.py) says that this very zip passed every check that
overrides.json names for the app's fixes.

For an app built in this run: a release `<app>-<version>-z<id>` with the zip, and its manifest entry.
An app whose patches are all dropped (`status: upstream`) or that left overrides.json leaves the manifest, so
the mirror goes back to storytold's own zip.
An app whose prepare, build or tests failed keeps its manifest entry, so the mirror goes on serving the last version
that passed. After KEEP_DAYS of failing it leaves the manifest too: an old build misses storytold's own fixes.
A manifest entry still pointing at a GitHub release is copied to a release here (checked against its sha256).
Runs on GitHub (GITHUB_TOKEN with contents: write, GITHUB_REPOSITORY) or on Gitea (GITEA_TOKEN, GITHUB_SERVER_URL).
GitHub is used when GITHUB_SERVER_URL is https://github.com.
"""
import datetime, glob, hashlib, json, os, re, sys, tempfile, urllib.error, urllib.parse, urllib.request, uuid

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
REPO = os.environ.get("GITHUB_REPOSITORY", "Zuujis/craft-web-overrides")
ON_GITHUB = os.environ.get("GITHUB_SERVER_URL", "").rstrip("/") == "https://github.com"
# The address the mirror and readers use. On Gitea the job talks to GITHUB_SERVER_URL.
PUBLIC = "https://github.com" if ON_GITHUB else "https://gitea.zuujis.com"
# Releases made before the move; copied here the next time they are published.
OLD = "https://github.com/zuujis-craft/craft-web-overrides/releases/"
# Same as prepare.py's; the version and id end up in a release name and a directory name on the mirror.
VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+(?:[-+][0-9A-Za-z.-]+)?")
ID = re.compile(r"[0-9a-f]{8}")
# How long an app that fails goes on being served in its last good version.
KEEP_DAYS = 30
# How many days in a row a failed app is tried: a stopped runner or a network error looks like a failure too.
TRY_DAYS = 3


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def gitea(method, path, body=None, content_type="application/json"):
    """One API call on this repository (GitHub's or Gitea's); None for a 404."""
    if ON_GITHUB:
        base = "https://uploads.github.com" if path.startswith("/UPLOAD") else "https://api.github.com"
        url = f"{base}/repos/{REPO}{path.removeprefix('/UPLOAD')}"
    else:
        url = f"{os.environ['GITHUB_SERVER_URL'].rstrip('/')}/api/v1/repos/{REPO}{path}"
    req = urllib.request.Request(url, data=body, method=method)
    if ON_GITHUB:
        req.add_header("Authorization", f"Bearer {os.environ['GITHUB_TOKEN']}")
        req.add_header("Accept", "application/vnd.github+json")
    else:
        req.add_header("Authorization", f"token {os.environ['GITEA_TOKEN']}")
    if body is not None:
        req.add_header("Content-Type", content_type)
    try:
        with urllib.request.urlopen(req, timeout=300) as r:
            data = r.read()
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        sys.exit(f"{method} {path}: {e.code} {e.read()[:300]!r}")
    return json.loads(data) if data else {}


def release(tag, zip_path, title, body):
    """Puts the zip in the release `tag`, which stays a draft until it is there; (download URL, release page URL)."""
    name = os.path.basename(zip_path)
    found = gitea("GET", f"/releases/tags/{urllib.parse.quote(tag)}") or \
        next((x for x in gitea("GET", "/releases?per_page=50" if ON_GITHUB else "/releases?draft=true&limit=50") if x["tag_name"] == tag), None)
    if not found:
        found = gitea("POST", "/releases", json.dumps({"tag_name": tag, "target_commitish": os.environ.get("GITHUB_SHA", "main"),
                                                        "name": title, "body": body, "draft": True}).encode())
    assets = gitea("GET", f"/releases/{found['id']}/assets")
    if ON_GITHUB and not found.get("draft") and any(a["name"] == name and a.get("digest") == f"sha256:{sha256(zip_path)}" for a in assets):
        # tools/publish.sh runs this again when another app's publish came first; the zip is there already.
        return f"{PUBLIC}/{REPO}/releases/download/{tag}/{name}", f"{PUBLIC}/{REPO}/releases/tag/{tag}"
    for old in assets:
        if old["name"] == name:
            gitea("DELETE", f"/releases/assets/{old['id']}" if ON_GITHUB else f"/releases/{found['id']}/assets/{old['id']}")
    if ON_GITHUB:
        with open(zip_path, "rb") as f:
            asset = gitea("POST", f"/UPLOAD/releases/{found['id']}/assets?name={urllib.parse.quote(name)}", f.read(), "application/zip")
        if asset["size"] != os.path.getsize(zip_path):
            sys.exit(f"{tag}: uploaded {asset['size']} bytes of {os.path.getsize(zip_path)}")
        gitea("PATCH", f"/releases/{found['id']}", json.dumps({"draft": False}).encode())
        return f"{PUBLIC}/{REPO}/releases/download/{tag}/{name}", f"{PUBLIC}/{REPO}/releases/tag/{tag}"
    edge = uuid.uuid4().hex
    head = f'--{edge}\r\nContent-Disposition: form-data; name="attachment"; filename="{name}"\r\nContent-Type: application/zip\r\n\r\n'
    with open(zip_path, "rb") as f:
        data = head.encode() + f.read() + f"\r\n--{edge}--\r\n".encode()
    asset = gitea("POST", f"/releases/{found['id']}/assets?name={urllib.parse.quote(name)}", data, f"multipart/form-data; boundary={edge}")
    if asset["size"] != os.path.getsize(zip_path):
        sys.exit(f"{tag}: uploaded {asset['size']} bytes of {os.path.getsize(zip_path)}")
    gitea("PATCH", f"/releases/{found['id']}", json.dumps({"draft": False}).encode())
    return f"{PUBLIC}/{REPO}/releases/download/{tag}/{name}", f"{PUBLIC}/{REPO}/releases/tag/{tag}"


def copy_old(app, entry):
    """Moves a manifest entry's zip from its GitHub release to a release here. A failure leaves it for the next run."""
    if not entry["url"].startswith(OLD):
        return
    tag, name = entry["url"].rsplit("/", 2)[1:]
    if not (tag.startswith(f"{app}-") and re.fullmatch(r"[0-9A-Za-z.+_-]+", tag) and re.fullmatch(rf"{app}-web-[0-9A-Za-z.+_-]+\.zip", name)):
        print(f"{app}: not copying {entry['url']}: unexpected name")
        return
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, name)
        try:
            with urllib.request.urlopen(entry["url"], timeout=300) as r, open(path, "wb") as f:
                while chunk := r.read(1 << 20):
                    f.write(chunk)
        except OSError as e:
            print(f"{app}: could not download {entry['url']}: {e}")
            return
        if sha256(path) != entry["sha256"]:
            print(f"{app}: {entry['url']} doesn't match its sha256; not copying")
            return
        body = "\n".join([f"{app} {entry['version']} (storytold {entry['upstream_tag']}) with these patches:", ""]
                         + [f"- {p['patch']}: {p['why']}" for p in entry["patches"]])
        entry["url"], entry["release"] = release(tag, path, f"{app} {entry['version']} + patches", body)
        print(f"{app}: copied {tag}")


def notes(r):
    lines = [f"{r['app']} {r['version']} (storytold {r['tag']}) with these patches:", ""]
    for p in r["applied"]:
        ids = [c[:10] for c in p["commits"]] if "commits" in p else [p["sha256"][:10]]
        lines.append(f"- {p['patch']}: {p['why']} ({', '.join(ids)})")
    for u in r.get("libs", []):
        lines.append(f"- library {u['branch']} at {u['commit'][:10]} ({', '.join(u['packages'])}): {u['why']}")
    for d in r["dropped"]:
        lines.append(f"- dropped {d['patch']}: {d['reason']}")
    return "\n".join(lines)


def app_dir(results_dir, app, kind="result"):
    """Where the app's <kind>-<app> artifact landed: download-artifact unpacks a lone matching artifact
    straight into <results dir> instead of <results dir>/<kind>-<app>/. It holds a <kind>.json."""
    own = os.path.join(results_dir, f"{kind}-{app}")
    if os.path.isdir(own):
        return own
    lone = os.path.join(results_dir, f"{kind}.json")
    if os.path.exists(lone) and json.load(open(lone)).get("app") == app:
        return results_dir
    return own


# The parts tools/test_patch.py tests an app in, each in its own job.
TEST_PARTS = ("units", "programs", "app")


def test_problem(app, ident):
    """Why the app's tests keep it from being published; None when they passed. The job that wrote tests.json ran
    other people's code, so only names that look like tests are repeated."""
    if "TESTS_DIR" not in os.environ:
        return None
    failed = []
    passed = True
    for part in TEST_PARTS:
        path = os.path.join(os.environ["TESTS_DIR"], f"tests-{part}.json")
        if not os.path.exists(path):
            return "the tests did not finish (see the run log)"
        with open(path) as f:
            tests = json.load(f)
        if tests.get("app") != app or tests.get("id") != ident or tests.get("part") != part:
            return "the tests were of another build"
        if tests.get("passed") is not True:
            passed = False
            failed += tests.get("failed", [])
    if passed:
        return None
    names = [name for name in failed if re.fullmatch(r"[\w:]{1,200}", str(name))]
    more = f" and {len(names) - 3} more" if len(names) > 3 else ""
    return f"tests failed: {', '.join(names[:3])}{more}" if names else "the tests did not build or run (see the run log)"


# What tools/start_check.py found, in words. Its own text comes from the app's page, so it is not repeated.
START_PROBLEMS = {"loading": "it never finished loading", "blank": "it shows an empty window", "stopped": "it crashed",
                  "frozen": "it stopped answering", "browser": "the browser could not run it"}


def start_problem(app, ident, zip_path):
    """Why the start check keeps the app from being published; None when the app started and ran."""
    if "START_DIR" not in os.environ:
        return None
    path = os.path.join(app_dir(os.environ["START_DIR"], app, "start"), "start.json")
    if not os.path.exists(path):
        return "the start check did not finish (see the run log)"
    with open(path) as f:
        start = json.load(f)
    if start.get("app") != app or start.get("id") != ident or start.get("sha256") != sha256(zip_path):
        return "the start check was of another build"
    if start.get("passed") is True:
        return None
    return f"start check: {START_PROBLEMS.get(str(start.get('problem')), 'it does not work')}"


def change_problem(app, ident, zip_path, patches):
    """Why the checks of our fixes keep the app from being published; None when the build passed every one of them. Only
    names from overrides.json are repeated."""
    if "CHANGES_DIR" not in os.environ:
        return None
    path = os.path.join(app_dir(os.environ["CHANGES_DIR"], app, "changes"), "changes.json")
    if not os.path.exists(path):
        return "the checks of our fixes did not finish (see the run log)"
    with open(path) as f:
        changes = json.load(f)
    if changes.get("app") != app or changes.get("id") != ident or changes.get("sha256") != sha256(zip_path):
        return "the checks of our fixes were of another build"
    if not all(patch.get("checks") for patch in patches):
        return "a fix in overrides.json has no checks"
    passed = changes.get("passed")
    names = dict.fromkeys(name for patch in patches for name in patch["checks"])
    missing = [name for name in names if not isinstance(passed, list) or name not in passed]
    return f"our fixes don't work: {', '.join(missing)}" if missing else None


def old_status():
    """The (app, result) rows of the STATUS.md the last run wrote."""
    path = os.path.join(ROOT, "STATUS.md")
    if not os.path.exists(path):
        return []
    table = open(path).read().split("## Served")[0]
    return re.findall(r"^\| ([a-z0-9-]+) \| (.*) \|$", table, re.M)


def read_failing():
    """failing.json: since which day each failed app has been failing."""
    path = os.path.join(ROOT, "failing.json")
    return json.load(open(path)) if os.path.exists(path) else {}


def today():
    return datetime.datetime.now(datetime.timezone.utc).date()


def too_old(app, manifest, failing):
    """Whether the app has been failing for so long that its last good version should no longer be served."""
    since = failing.get(app)
    return app in manifest and since is not None and (today() - datetime.date.fromisoformat(since)).days >= KEEP_DAYS


def try_again(app, failing):
    """Whether the app failed so recently that the same release should be tried again."""
    since = failing.get(app)
    return since is not None and (today() - datetime.date.fromisoformat(since)).days < TRY_DAYS


def failed(app, reason, manifest):
    """The status row of an app that failed. Its last good version stays in the manifest, unless that is too old."""
    if too_old(app, manifest, read_failing()):
        manifest.pop(app)
        return app, f"failed: {reason}; serving storytold's release (failing for {KEEP_DAYS} days)"
    if app in manifest:
        return app, f"failed: {reason}; still serving {manifest[app]['dir']}"
    return app, f"failed: {reason}; serving storytold's release"


def write_failing(apps):
    """Rewrites failing.json. tools/overdue.py and tools/new_releases.py read it."""
    since = read_failing()
    with open(os.path.join(ROOT, "failing.json"), "w") as f:
        json.dump({app: since.get(app, today().isoformat()) for app in sorted(apps)}, f, indent=2)
        f.write("\n")


def main():
    results_dir = sys.argv[1]
    overrides = json.load(open(os.path.join(ROOT, "overrides.json")))["apps"]
    path = os.path.join(ROOT, "manifest.json")
    manifest = json.load(open(path)) if os.path.exists(path) else {}
    # Only these apps, when the run is split between jobs: the others keep what they have.
    mine = sys.argv[2:] or sorted(overrides)
    tried_path = os.path.join(ROOT, "tried.json")
    tried = json.load(open(tried_path)) if os.path.exists(tried_path) else {}
    status = []
    for app in mine:
        src = app_dir(results_dir, app)
        files = glob.glob(os.path.join(src, "result.json"))
        if not files:
            status.append(failed(app, "no result (see the run log)", manifest))
            continue
        r = json.load(open(files[0]))
        if re.fullmatch(r"v?[0-9][0-9A-Za-z.+-]*", str(r.get("tag"))):
            tried[app] = r["tag"]
        # The build job that uploaded result.json also ran the app's own build scripts, so check
        # what it says before it names a release or a directory.
        if r.get("app") != app or not VERSION.fullmatch(str(r.get("version"))) or ".." in str(r.get("version")) \
                or not ID.fullmatch(str(r.get("id"))):
            status.append(failed(app, "result.json doesn't match what prepare.py writes", manifest))
            continue
        if r["status"] == "upstream":
            manifest.pop(app, None)
            status.append((app, f"storytold {r['tag']} as released: " + "; ".join(f"{d['patch']} {d['reason']}" for d in r["dropped"])))
            continue
        if not r["build"]:
            status.append((app, f"unchanged: {manifest[app]['dir']}" if app in manifest else "waiting for the next run"))
            continue
        zips = glob.glob(os.path.join(src, f"{app}-web-*.zip"))
        if len(zips) != 1:
            status.append(failed(app, f"build gave {len(zips)} zips", manifest))
            continue
        problem = test_problem(app, r["id"]) or start_problem(app, r["id"], zips[0]) \
            or change_problem(app, r["id"], zips[0], overrides[app]["patches"])
        if problem:
            status.append(failed(app, problem, manifest))
            continue
        tag = f"{app}-{r['version']}-z{r['id']}"
        url, page = release(tag, zips[0], f"{app} {r['version']} + {len(r['applied'])} patch(es)", notes(r))
        manifest[app] = {
            "dir": f"{r['version']}-z{r['id']}", "version": r["version"], "id": r["id"], "upstream_tag": r["tag"],
            "url": url, "sha256": sha256(zips[0]),
            "release": page, "source": r["head"],
            "patches": [{"patch": p["patch"], "why": p["why"]} for p in r["applied"]]
            + [{"patch": f"{u['branch']}@{u['commit'][:10]}", "why": u["why"]} for u in r.get("libs", [])],
        }
        status.append((app, f"built {tag}"))
    for app in [a for a in manifest if a not in overrides]:
        manifest.pop(app)
        status.append((app, "removed from overrides.json: back to storytold's release"))
    for app, entry in sorted(manifest.items()):
        if app in mine:
            copy_old(app, entry)
    json.dump(manifest, open(path, "w"), indent=2, sort_keys=True)
    open(path, "a").write("\n")
    json.dump(tried, open(tried_path, "w"), indent=2, sort_keys=True)
    open(tried_path, "a").write("\n")
    now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    status = sorted(status + [row for row in old_status() if row[0] in overrides and row[0] not in mine])
    with open(os.path.join(ROOT, "STATUS.md"), "w") as f:
        f.write(f"# Status\n\nLast run {now}.\n\n| App | Result |\n| --- | --- |\n")
        for app, text in status:
            f.write(f"| {app} | {text} |\n")
        f.write("\n## Served\n\n")
        for app, e in sorted(manifest.items()):
            f.write(f"- **{app}** {e['dir']} ([release]({e['release']})): " + "; ".join(p["patch"] for p in e["patches"]) + "\n")
        if not manifest:
            f.write("Nothing: every app is storytold's own release.\n")
    write_failing({app for app, text in status if text.startswith("failed")})
    print("\n".join(f"{a}: {t}" for a, t in status))


if __name__ == "__main__":
    main()
