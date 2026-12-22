#!/usr/bin/env python3
"""Checks out an app's newest storytold release and applies its patches from overrides.json.

    tools/prepare.py <app> --src <checkout dir> --out <result dir> [--manifest manifest.json]
                     [--original dir] [--force]

Writes <result dir>/result.json and prints `build=true|false` for $GITHUB_OUTPUT:
- each fix is a rules file (`rules`: tools/rules.py looks the places up in the code), an upstream PR (`pr`) or a patch
  file in this repository (`patch`: one squashed diff against the release it was made for). A PR is cherry-picked from
  storytold's main; a patch file is applied with `git apply --3way`;
- a patch whose PR merged before the release, or whose file's change is already in the release (it applies in
  reverse, or a rules file's `already` finds it), is dropped. So is one whose `checks` all passed on storytold's own
  release (--original, written by tools/change_check.py): it is not needed. Without that report every fix is taken as
  needed. When every patch is dropped the app needs no override (`status: upstream`);
- a library override (`libs`) is a patch file on top of one storytold commit of the library. The result is a local
  git repository `<result dir>/libs/<repo>` with one branch per override and fixed commit dates, so a commit id
  only depends on the inputs. Builds reach it through a git `insteadOf` for `https://github.com/<branch's owner>/<repo>`
  (tools/build.sh). An app that depends on a library branch (its Cargo.lock has
  `git+https://github.com/<owner>/<repo>?branch=<branch>#<commit>`) has its lock entries moved to that commit
  (the web build isn't `--locked`, so cargo itself adds a dependency the library gained);
- `id` hashes the release tag, the patch files, the files the rules changed and the library commits, so the same inputs never build twice:
  `build=false` when the manifest already has that id (unless --force).
- a patch file that conflicts only in Cargo.toml or Cargo.lock is resolved here: Cargo.toml keeps both sides (it must
  still be valid TOML), and Cargo.lock stays the release's, to which cargo adds what the patch needs.
A fix that otherwise doesn't apply fails the run; the mirror then goes on serving the last version that passed
(tools/publish.py).
Everything comes from storytold on GitHub plus the files in this repository.
Needs git. GH_TOKEN is optional, for a higher GitHub API limit (only public data is read).
"""
import argparse, hashlib, json, os, re, shutil, subprocess, sys, tempfile, urllib.parse, urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import rules  # noqa: E402

UPSTREAM = "storytold"
OLD_LIBS = "zuujis-craft/craft-libs"
# A release version becomes a git ref, a release name here and a directory name on the mirror.
VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+(?:[-+][0-9A-Za-z.-]+)?")
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)


def api(path):
    req = urllib.request.Request(f"https://api.github.com/{path}", headers={"Accept": "application/vnd.github+json"})
    if os.environ.get("GH_TOKEN"):
        req.add_header("Authorization", f"Bearer {os.environ['GH_TOKEN']}")
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.load(r)


def latest_release(app):
    """The latest release's tag, read from where github.com/<owner>/<app>/releases/latest redirects to.
    That page is not GitHub's API, so it doesn't count against the anonymous rate limit."""
    req = urllib.request.Request(f"https://github.com/{UPSTREAM}/{app}/releases/latest", method="HEAD")
    with urllib.request.urlopen(req, timeout=60) as r:
        url = r.geturl()
    prefix = f"https://github.com/{UPSTREAM}/{app}/releases/tag/"
    if not url.startswith(prefix):
        sys.exit(f"{app}: no latest release ({url})")
    return urllib.parse.unquote(url[len(prefix):])


def git(src, *args, check=True):
    r = subprocess.run(["git", "-C", src, *args], capture_output=True, text=True)
    if check and r.returncode != 0:
        sys.exit(f"git {' '.join(args)} failed:\n{r.stdout}{r.stderr}")
    return r


def is_ancestor(src, commit, tag):
    return git(src, "merge-base", "--is-ancestor", commit, tag, check=False).returncode == 0


def pr_commits(src, app, patch):
    """A PR's commits (oldest first), and a label for it."""
    git(src, "fetch", "-q", "origin", f"pull/{patch['pr']}/head")
    head = git(src, "rev-parse", "FETCH_HEAD").stdout.strip()
    base = git(src, "merge-base", head, "origin/main").stdout.strip()
    commits = git(src, "rev-list", "--reverse", "--no-merges", f"{base}..{head}").stdout.split()
    return f"{UPSTREAM}/{app}#{patch['pr']}", commits


def patch_path(name, folder="patches"):
    path = os.path.realpath(os.path.join(ROOT, name))
    if not path.startswith(os.path.join(os.path.realpath(ROOT), folder) + os.sep) or not os.path.isfile(path):
        sys.exit(f"{name}: not a file under {folder}/")
    return path


def sha256(path):
    return hashlib.sha256(open(path, "rb").read()).hexdigest()


# Fixed so that a library commit id only depends on its inputs.
FIXED = {"GIT_AUTHOR_NAME": "craft-web-overrides", "GIT_AUTHOR_EMAIL": "craft-web-overrides@users.noreply.github.com",
         "GIT_COMMITTER_NAME": "craft-web-overrides", "GIT_COMMITTER_EMAIL": "craft-web-overrides@users.noreply.github.com",
         "GIT_AUTHOR_DATE": "2001-01-01T00:00:00+0000", "GIT_COMMITTER_DATE": "2001-01-01T00:00:00+0000"}


def build_libs(libs, out):
    """Makes <out>/libs/<repo>: storytold's library at each override's base commit plus its patch file, one branch
    per override. Returns {override name: commit}."""
    commits, repos = {}, {}
    for name, lib in sorted(libs.items()):
        branch = lib["branch"].partition(":")[2]
        repo = lib["branch"].partition(":")[0].partition("/")[2]
        path = os.path.join(out, "libs", repo)
        if repo not in repos:
            shutil.rmtree(path, ignore_errors=True)
            os.makedirs(path)
            subprocess.run(["git", "init", "-q", path], check=True)
            repos[repo] = path
        if not re.fullmatch(r"[0-9a-f]{40}", lib["base"]):
            sys.exit(f"library override {name}: base is not a commit")
        # With its whole history: cargo refuses to fetch a branch from a shallow repository.
        git(path, "fetch", "-q", f"https://github.com/{lib['upstream']}.git", lib["base"])
        git(path, "-c", "advice.detachedHead=false", "checkout", "-q", "-f", "-B", branch, "FETCH_HEAD")
        r = subprocess.run(["git", "-C", path, "apply", "--index", patch_path(lib["patch"])], capture_output=True, text=True)
        if r.returncode != 0:
            sys.exit(f"library override {name}: its patch doesn't apply to {lib['base'][:10]}\n{r.stderr}")
        r = subprocess.run(["git", "-C", path, "commit", "-q", "-m", f"{name}: {lib.get('why', '')[:200]}"],
                           capture_output=True, text=True, env={**os.environ, **FIXED})
        if r.returncode != 0:
            sys.exit(f"library override {name}: commit failed\n{r.stderr}")
        commits[name] = git(path, "rev-parse", "HEAD").stdout.strip()
    return commits


def manifest_uses(src, repo, branch):
    """The dependencies that the checkout's Cargo.toml files take from this branch of this library."""
    used = set()
    line = re.compile(rf'^([\w-]+) *= *\{{[^\n]*"https://github\.com/{re.escape(repo)}(?:\.git)?"[^\n]*branch *= *"{re.escape(branch)}"', re.M)
    for name in git(src, "ls-files", "--", "Cargo.toml", "**/Cargo.toml").stdout.splitlines():
        used.update(line.findall(open(os.path.join(src, name)).read()))
    return sorted(used)


def lib_uses(src, libs, commits):
    """Point this checkout's Cargo.lock at each library override's commit; the ones used:
    [{lib, branch, why, commit, packages, patch}]."""
    lock_path = os.path.join(src, "Cargo.lock")
    lock = open(lock_path).read() if os.path.exists(lock_path) else ""
    uses = []
    for name, lib in sorted(libs.items()):
        repo, _, branch = lib["branch"].partition(":")
        # An older patch file may still name the library's earlier address; tools/build.sh serves both.
        address = rf"git\+https://github\.com/(?:{re.escape(repo)}|{re.escape(OLD_LIBS)})\?branch={re.escape(branch)}#"
        source = re.compile(rf'^source = "{address}')
        packages, current = [], None
        for line in lock.splitlines():
            if line.startswith("name = "):
                current = line.split('"')[1]
            elif source.match(line) and current:
                packages.append(current)
        if not packages:
            # The lock is the release's when the patch's own didn't apply; cargo adds the library during the build.
            packages = manifest_uses(src, repo, branch)
        if not packages:
            continue
        lock = re.sub(rf"({address})[0-9a-f]{{40}}", rf"\g<1>{commits[name]}", lock)
        uses.append({"lib": name, "branch": lib["branch"], "why": lib.get("why", ""), "commit": commits[name],
                     "packages": sorted(set(packages)), "patch": sha256(patch_path(lib["patch"]))})
    if uses and lock:
        open(lock_path, "w").write(lock)
    return uses


def resolve_manifests(src):
    """Resolves what `git apply --3way` left unmerged in Cargo.toml and Cargo.lock files, and stages it. Returns the
    files that still conflict."""
    import tomllib
    left = []
    for name in git(src, "diff", "--name-only", "--diff-filter=U").stdout.splitlines():
        base = os.path.basename(name)
        if base == "Cargo.lock":
            git(src, "checkout", "--ours", "--", name)
            git(src, "add", "--", name)
            continue
        if base != "Cargo.toml":
            left.append(name)
            continue
        with tempfile.TemporaryDirectory() as tmp:
            sides = []
            for stage, side in ((2, "release"), (1, "base"), (3, "patch")):
                r = git(src, "show", f":{stage}:{name}", check=False)
                sides.append(os.path.join(tmp, side))
                with open(sides[-1], "w") as f:
                    f.write(r.stdout if r.returncode == 0 else "")
            merged = subprocess.run(["git", "merge-file", "-p", "--union", *sides], capture_output=True, text=True).stdout
        try:
            # The same key twice (two versions of one line) is an error, so only independent additions pass.
            tomllib.loads(merged)
        except tomllib.TOMLDecodeError:
            left.append(name)
            continue
        with open(os.path.join(src, name), "w") as f:
            f.write(merged)
        git(src, "add", "--", name)
    return left


def apply_patch_file(src, patch, tag):
    """Applies one patch file to the checkout and commits it. Returns the file's sha256, or None when the release
    already has the change."""
    path = patch_path(patch["patch"])
    if git(src, "apply", "--reverse", "--check", path, check=False).returncode == 0:
        return None
    r = git(src, "apply", "--3way", "--index", path, check=False)
    conflicted = r.returncode != 0 and git(src, "diff", "--name-only", "--diff-filter=U").stdout
    if r.returncode != 0 and (not conflicted or resolve_manifests(src)):
        git(src, "reset", "-q", "--hard", "HEAD")
        sys.exit(f"{patch['patch']} doesn't apply to {tag}; update the patch or drop it.\n{r.stdout}{r.stderr}")
    git(src, "commit", "-q", "-m", f"Override: {patch['patch']}")
    return sha256(path)


def apply_rules(src, patch, tag):
    """Adds one rules file's fix to the checkout and commits it. Returns a hash of the changed files, or None when the
    release already has the fix."""
    try:
        if not rules.apply(patch_path(patch["rules"], "rules"), src):
            return None
    except rules.NoPlace as e:
        git(src, "reset", "-q", "--hard", "HEAD")
        git(src, "clean", "-q", "-f", "-d")
        sys.exit(f"{patch['rules']} doesn't fit {tag}; update the rule or drop it.\n{e}")
    git(src, "add", "-A")
    # Each changed file's name and contents, so a change in tools/rules.py that changes nothing here builds nothing.
    changes = git(src, "diff", "--cached", "--raw", "--no-abbrev", "--no-renames").stdout
    git(src, "commit", "-q", "-m", f"Override: {patch['rules']}")
    return hashlib.sha256(changes.encode()).hexdigest()


def passed_without_us(folder, app, tag):
    """The checks that storytold's own release passed (tools/change_check.py). None of them when the report is missing or
    is about another release: then every fix goes in. It is in the folder or, as download-artifact may leave it, in
    <folder>/original-<app>/."""
    own = os.path.join(folder, f"original-{app}")
    path = os.path.join(own if os.path.isdir(own) else folder, "original.json")
    try:
        with open(path) as f:
            report = json.load(f)
    except (OSError, ValueError):
        return set()
    if not isinstance(report, dict) or report.get("app") != app or report.get("tag") != tag:
        return set()
    passed = report.get("passed")
    if not isinstance(passed, list):
        return set()
    return {name for name in passed if isinstance(name, str)}


def needless(patch, passed):
    """Whether storytold's own release already does everything this fix is for."""
    checks = patch.get("checks")
    return bool(checks) and set(checks) <= passed


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("app")
    ap.add_argument("--src", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--manifest", default=os.path.join(ROOT, "manifest.json"))
    ap.add_argument("--original", default="", help="folder with what tools/change_check.py found on storytold's own release")
    ap.add_argument("--force", action="store_true")
    a = ap.parse_args()

    overrides = json.load(open(os.path.join(ROOT, "overrides.json")))
    patches = overrides["apps"][a.app]["patches"]
    manifest = json.load(open(a.manifest)) if os.path.isfile(a.manifest) else {}
    tag = latest_release(a.app)
    if not VERSION.fullmatch(tag.lstrip("v")) or ".." in tag:
        sys.exit(f"{a.app}: release tag {tag!r} doesn't look like a version; not building it")

    if not os.path.isdir(os.path.join(a.src, ".git")):
        subprocess.run(["git", "clone", "-q", "--filter=blob:none", f"https://github.com/{UPSTREAM}/{a.app}.git", a.src], check=True)
    git(a.src, "fetch", "-q", "--tags", "origin", "main")
    git(a.src, "-c", "advice.detachedHead=false", "checkout", "-q", "-f", "--detach", tag)
    git(a.src, "config", "user.name", "craft-web-overrides")
    git(a.src, "config", "user.email", "craft-web-overrides@users.noreply.github.com")

    applied, dropped = [], []
    passed = passed_without_us(a.original, a.app, tag)
    for patch in patches:
        if needless(patch, passed):
            label = patch.get("patch") or patch.get("rules") or f"{UPSTREAM}/{a.app}#{patch['pr']}"
            dropped.append({"patch": label, "reason": f"not needed: storytold's {tag} passes its checks"})
            continue
        if "patch" in patch or "rules" in patch:
            label = patch.get("patch") or patch["rules"]
            digest = apply_patch_file(a.src, patch, tag) if "patch" in patch else apply_rules(a.src, patch, tag)
            if digest is None:
                dropped.append({"patch": label, "reason": f"already in {tag}"})
            else:
                applied.append({"patch": label, "why": patch.get("why", ""), "sha256": digest})
            continue
        pr = api(f"repos/{UPSTREAM}/{a.app}/pulls/{patch['pr']}")
        if pr.get("merged_at") and pr.get("merge_commit_sha") and is_ancestor(a.src, pr["merge_commit_sha"], tag):
            dropped.append({"patch": f"{UPSTREAM}/{a.app}#{patch['pr']}", "reason": f"merged, in {tag}"})
            continue
        label, commits = pr_commits(a.src, a.app, patch)
        # `git cherry` marks a commit whose change is already in the release with "-".
        present = {line[2:] for line in git(a.src, "cherry", "HEAD", commits[-1], f"{commits[0]}~1").stdout.splitlines() if line.startswith("- ")} if commits else set()
        todo = [c for c in commits if c not in present and not is_ancestor(a.src, c, tag)]
        if not todo:
            dropped.append({"patch": label, "reason": f"already in {tag}"})
            continue
        for c in todo:
            r = git(a.src, "cherry-pick", "-x", c, check=False)
            if r.returncode != 0:
                git(a.src, "cherry-pick", "--abort", check=False)
                sys.exit(f"{label}: commit {c[:10]} doesn't apply to {tag}; update the patch or drop it.\n{r.stdout}{r.stderr}")
        applied.append({"patch": label, "why": patch.get("why", ""), "commits": todo})

    libs = []
    if applied and overrides.get("libs"):
        lib_commits = build_libs(overrides["libs"], a.out)
        libs = lib_uses(a.src, overrides["libs"], lib_commits)
        if libs:
            git(a.src, "commit", "-q", "-a", "--allow-empty", "-m", "Override: library commits")
    version = tag.lstrip("v")
    inputs = [tag, [p.get("sha256") or p["commits"] for p in applied]] + ([[[u["commit"], u["patch"]] for u in libs]] if libs else [])
    ident = hashlib.sha256(json.dumps(inputs).encode()).hexdigest()[:8]
    result = {"app": a.app, "tag": tag, "version": version, "id": ident, "applied": applied, "dropped": dropped, "libs": libs,
              "head": git(a.src, "rev-parse", "HEAD").stdout.strip(),
              "status": "patched" if applied else "upstream"}
    build = bool(applied) and (a.force or manifest.get(a.app, {}).get("id") != ident)
    result["build"] = build
    os.makedirs(a.out, exist_ok=True)
    json.dump(result, open(os.path.join(a.out, "result.json"), "w"), indent=2)
    print(json.dumps(result, indent=2), file=sys.stderr)
    print(f"build={'true' if build else 'false'}")
    print(f"version={version}")


if __name__ == "__main__":
    main()
