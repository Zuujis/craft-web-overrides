#!/usr/bin/env python3
"""Tests the crates an app's patch touches.

    tools/test_patch.py packages <checkout>                 the Linux packages the app's own CI installs
    tools/test_patch.py run <checkout> <result dir>         run the tests (tools/build.sh calls this)

Only library crates (crates/<name>) are tested: the web app itself (apps/<app>-web) is compiled by the build. A test
that fails is run again on storytold's release without the patch. When it fails there too, it says nothing about the
patch (it may need a font or a graphics card this machine lacks), so it is ignored.

`run` writes <result dir>/tests.json, which tools/publish.py requires before it publishes, and prints the output.
"""
import json, os, re, subprocess, sys

MINUTES = 100
# Every passed test prints a line; an app can have over ten thousand.
PASSED = re.compile(r"^test .* \.\.\. (ok|ignored.*)$")


def linux_packages(src):
    """The names under the first `packages:` of the app's CI workflow."""
    path = os.path.join(src, ".github/workflows/ci.yml")
    text = open(path).read() if os.path.exists(path) else ""
    found = re.search(r"^( *)packages: *>-?\n((?:\1 +\S.*\n)+)", text, re.M)
    names = found[2].split() if found else []
    return [name for name in names if re.fullmatch(r"[a-z0-9][a-z0-9.+-]+", name)]


def touched_crates(src, tag):
    """The package names of the library crates whose code differs from the release."""
    changed = subprocess.run(["git", "-C", src, "diff", "--name-only", tag, "HEAD"],
                             capture_output=True, text=True, check=True).stdout.splitlines()
    names = set()
    for file in changed:
        parts = file.split("/")
        if len(parts) < 3 or parts[0] != "crates" or file.endswith(".md"):
            continue
        manifest = os.path.join(src, "crates", parts[1], "Cargo.toml")
        if not os.path.exists(manifest):
            continue
        name = re.search(r'^name *= *"([\w-]+)"', open(manifest).read(), re.M)
        if name:
            names.add(name[1])
    return sorted(names)


def failed_tests(output):
    """The tests cargo listed as failed; empty when something else went wrong, such as a build error."""
    if re.search(r"^error(\[E\d+\])?: (?!test failed|\d+ targets? failed)", output, re.M):
        return set()
    blocks = re.findall(r"^failures:\n((?:    \S.*\n)+)", output, re.M)
    return {line.strip() for block in blocks for line in block.splitlines()}


def cargo_test(src, packages, names=()):
    """Runs the packages' tests, or only the named ones; (passed, output)."""
    args = ["cargo", "test", "--no-fail-fast"]
    for package in packages:
        args += ["-p", package]
    if names:
        args += ["--", "--exact", *sorted(names)]
    print("+", " ".join(args)[:500], flush=True)
    lines = []
    process = subprocess.Popen(["timeout", f"{MINUTES}m", *args], cwd=src, stdin=subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace")
    for line in process.stdout:
        if PASSED.match(line):
            continue
        lines.append(line)
        print(line, end="", flush=True)
    code = process.wait()
    if code == 124:
        print(f"error: the tests did not finish in {MINUTES} minutes", flush=True)
    return code == 0, "".join(lines)


def test(src, tag):
    """The result as {passed, packages, failed, ignored}."""
    packages = touched_crates(src, tag)
    result = {"passed": True, "packages": packages, "failed": [], "ignored": []}
    if not packages:
        print("The patch touches no library crate: nothing to test")
        return result
    result["passed"], output = cargo_test(src, packages)
    if result["passed"]:
        return result
    failed = failed_tests(output)
    if not failed:
        return result
    print(f"\n{len(failed)} failed. Running them on {tag} without the patch.", flush=True)
    subprocess.run(["git", "-C", src, "-c", "advice.detachedHead=false", "checkout", "-q", "-f", "--detach", tag], check=True)
    ignored = failed_tests(cargo_test(src, packages, failed)[1]) & failed
    result["ignored"] = sorted(ignored)
    result["failed"] = sorted(failed - ignored)
    result["passed"] = not result["failed"]
    print("Fail without the patch too, ignored:", ", ".join(result["ignored"]) or "none")
    print("Fail because of the patch:", ", ".join(result["failed"]) or "none")
    return result


def main():
    if len(sys.argv) == 3 and sys.argv[1] == "packages":
        print(" ".join(linux_packages(sys.argv[2])))
        return
    if len(sys.argv) != 4 or sys.argv[1] != "run":
        sys.exit(__doc__)
    src, out = sys.argv[2:]
    prepared = json.load(open(os.path.join(out, "result.json")))
    result = {"app": prepared["app"], "id": prepared["id"], **test(src, prepared["tag"])}
    with open(os.path.join(out, "tests.json"), "w") as f:
        json.dump(result, f, indent=2)
    if not result["passed"]:
        sys.exit("the patch's tests failed")


if __name__ == "__main__":
    main()
