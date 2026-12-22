#!/usr/bin/env python3
"""Tests the crates an app's patch touches, and our own changes to the libraries it uses.

    tools/test_patch.py packages <checkout>                 the Linux packages the app's own CI installs
    tools/test_patch.py run <checkout> <result dir> <part>  run one part's tests (tools/build.sh calls this)

Tested are the library crates (crates/<name>) and the app crates (apps/<name>, such as the web app) whose code differs
from storytold's release, and for each library override the app uses, the crates that override changes. Of those, tests
written for a browser run in headless Chrome.

They run in three parts, each on its own machine, because compiling is what takes long: `units` is the tests inside the
app's library crates, `programs` their other tests (tests/*.rs and the examples in their documentation), and `app` the app
crates and the library overrides. The first two are apart because a library's own tests need it compiled another way.

A test that fails is run again with nothing beside it: some of storytold's fail now and then while thousands of others
run. When it still fails, it is run on storytold's release without the patch. When it fails there too, it says nothing about
the patch (it may need a font or a graphics card this machine lacks), so it is ignored. The same goes for an app crate
that doesn't build for this machine at all, with or without the patch: the web build still compiles it.

`run` writes <result dir>/tests-<part>.json, which tools/publish.py requires before it publishes, and prints the output.
"""
import json, os, re, shutil, subprocess, sys, tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MINUTES = 100
PARTS = ("units", "programs", "app")
LIBRARY = {"lib", "rlib", "cdylib", "dylib", "staticlib", "proc-macro"}
# An app crate has few tests, over in seconds, but optimizing all it is made of for them took up to 25 minutes.
QUICK = ("--config", "profile.dev.opt-level=0", "--config", 'profile.dev.package."*".opt-level=0')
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
    """{package name: folder} of the crates whose code differs from the release."""
    changed = subprocess.run(["git", "-C", src, "diff", "--name-only", tag, "HEAD"],
                             capture_output=True, text=True, check=True).stdout.splitlines()
    found = {}
    for file in changed:
        parts = file.split("/")
        if len(parts) < 3 or parts[0] not in ("crates", "apps") or file.endswith(".md"):
            continue
        manifest = os.path.join(src, parts[0], parts[1], "Cargo.toml")
        if not os.path.exists(manifest):
            continue
        name = re.search(r'^name *= *"([\w-]+)"', open(manifest).read(), re.M)
        if name:
            found[name[1]] = f"{parts[0]}/{parts[1]}"
    return dict(sorted(found.items()))


def target_kinds(src, packages):
    """What the packages are made of: lib, bin, test, …"""
    known = json.loads(subprocess.run(["cargo", "metadata", "--no-deps", "--format-version", "1"], cwd=src,
                                      capture_output=True, text=True, check=True).stdout)["packages"]
    return {kind for package in known if package["name"] in packages for target in package["targets"] for kind in target["kind"]}


def library_options(kinds, part):
    """The options of each cargo run that a part of the library crates' tests takes. Together the two parts run what a
    plain `cargo test` does; asking cargo for a kind that is not there is an error."""
    has_library = bool(kinds & LIBRARY)
    if part == "units":
        options = ["--lib"] * has_library + ["--bins"] * ("bin" in kinds)
        return [options] if options else []
    return [["--test", "*"]] * ("test" in kinds) + [["--doc"]] * has_library


def failed_tests(output):
    """The tests cargo listed as failed; empty when something else went wrong, such as a build error."""
    if re.search(r"^error(\[E\d+\])?: (?!test failed|\d+ targets? failed)", output, re.M):
        return set()
    blocks = re.findall(r"^failures:\n((?:    \S.*\n)+)", output, re.M)
    return {line.strip() for block in blocks for line in block.splitlines()}


def cargo_test(src, packages, names=(), options=(), env=None, threads=None):
    """Runs the packages' tests, or only the named ones; (passed, output)."""
    args = ["cargo", "test", "--no-fail-fast", *options]
    for package in packages:
        args += ["-p", package]
    if names:
        args += ["--", "--exact", *sorted(names)]
    if names and threads:
        args.append(f"--test-threads={threads}")
    print("+", " ".join(args)[:500], flush=True)
    lines = []
    process = subprocess.Popen(["timeout", f"{MINUTES}m", *args], cwd=src, stdin=subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace",
                               env={**os.environ, **(env or {})})
    for line in process.stdout:
        if PASSED.match(line):
            continue
        lines.append(line)
        print(line, end="", flush=True)
    code = process.wait()
    if code == 124:
        print(f"error: the tests did not finish in {MINUTES} minutes", flush=True)
    return code == 0, "".join(lines)


def check_out(src, tag):
    """Checks out this commit."""
    subprocess.run(["git", "-C", src, "-c", "advice.detachedHead=false", "checkout", "-q", "-f", "--detach", tag], check=True)


def fail_alone(src, packages, names, options):
    """Those of the failed tests that also fail one at a time, with nothing beside them."""
    print(f"\n{len(names)} failed. Running them again, one at a time.", flush=True)
    passed, output = cargo_test(src, packages, names, options, threads=1)
    ran = sum(int(count) for count in re.findall(r"^test result: ok\. (\d+) passed", output, re.M))
    if passed and ran >= len(names):
        still = set()
    else:
        # Without a list of failures nothing shows that they passed.
        still = failed_tests(output) & names or names
    print("Pass on their own:", ", ".join(sorted(names - still)) or "none")
    return still


def test_group(src, tag, packages, may_not_build, options=()):
    """The result of some packages' tests as {passed, packages, failed, ignored}. Leaves the checkout as it was."""
    result = {"passed": True, "packages": packages, "failed": [], "ignored": []}
    if not packages:
        return result
    result["passed"], output = cargo_test(src, packages, options=options)
    if result["passed"]:
        return result
    failed = failed_tests(output)
    if not failed and not may_not_build:
        return result
    if failed:
        failed = fail_alone(src, packages, failed, options)
        if not failed:
            result["passed"] = True
            return result
    patched = subprocess.run(["git", "-C", src, "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
    check_out(src, tag)
    try:
        if not failed:
            print(f"\nThe tests did not run. Trying {tag} without the patch.", flush=True)
            passed, output = cargo_test(src, packages, options=[*options, "--no-run"])
            result["passed"] = not passed and "error: could not compile" in output
            if result["passed"]:
                print("They don't build without the patch either, ignored:", ", ".join(packages))
                result["packages"] = []
            return result
        print(f"\n{len(failed)} failed. Running them on {tag} without the patch.", flush=True)
        ignored = failed_tests(cargo_test(src, packages, failed, options)[1]) & failed
    finally:
        check_out(src, patched)
    result["ignored"] = sorted(ignored)
    result["failed"] = sorted(failed - ignored)
    result["passed"] = not result["failed"]
    print("Fail without the patch too, ignored:", ", ".join(result["ignored"]) or "none")
    print("Fail because of the patch:", ", ".join(result["failed"]) or "none")
    return result


def browser_test(src, packages, tools):
    """Runs the packages' browser tests in headless Chrome; whether they passed."""
    lock = open(os.path.join(src, "Cargo.lock")).read()
    # The runner has to be of the same version as the library.
    version = re.search(r'^name = "wasm-bindgen"\nversion = "([0-9.]+)"', lock, re.M)[1]
    subprocess.run(["cargo", "install", "-q", "wasm-bindgen-cli", "--version", version, "--locked", "--root", tools], check=True)
    folder = os.environ.get("CHROMEWEBDRIVER", "")
    driver = os.path.join(folder, "chromedriver") if folder else shutil.which("chromedriver")
    env = {"CARGO_TARGET_WASM32_UNKNOWN_UNKNOWN_RUNNER": os.path.join(tools, "bin", "wasm-bindgen-test-runner"),
           # Stripped files would lack what the runner reads.
           "CARGO_PROFILE_TEST_STRIP": "none", "CHROMEDRIVER": driver or "chromedriver"}
    passed, output = cargo_test(src, packages, options=["--locked", "--target", "wasm32-unknown-unknown"], env=env)
    ran = sum(int(count) for count in re.findall(r"^test result: ok\. (\d+) passed", output, re.M))
    print(f"{ran} browser tests passed", flush=True)
    return passed and ran > 0


def test_library(src, base):
    """The result of the tests of our changes to a library."""
    crates = touched_crates(src, base)
    result = test_group(src, base, list(crates), may_not_build=False)
    in_browser = [name for name, folder in crates.items()
                  if "wasm-bindgen-test" in open(os.path.join(src, folder, "Cargo.toml")).read()]
    if result["passed"] and in_browser:
        with tempfile.TemporaryDirectory() as tools:
            result["passed"] = browser_test(src, in_browser, tools)
    return result


def test(src, out, prepared, part):
    """The results of one part of what our fixes change in the app, together."""
    crates = touched_crates(src, prepared["tag"])
    if part != "app":
        names = [name for name, folder in crates.items() if folder.startswith("crates/")]
        runs = library_options(target_kinds(src, names), part) if names else []
        results = [test_group(src, prepared["tag"], names, False, options) for options in runs]
    else:
        names = [name for name, folder in crates.items() if folder.startswith("apps/")]
        results = [test_group(src, prepared["tag"], names, True, QUICK)]
    if part == "app" and prepared.get("libs"):
        with open(os.path.join(ROOT, "overrides.json")) as f:
            libs = json.load(f)["libs"]
        for used in prepared["libs"]:
            print(f"\nOur changes to {used['branch']}", flush=True)
            repo = used["branch"].partition(":")[0].rpartition("/")[2]
            path = os.path.join(out, "libs", repo)
            check_out(path, used["commit"])
            results.append(test_library(path, libs[used["lib"]]["base"]))
    whole = {key: sorted({name for r in results for name in r[key]}) for key in ("packages", "failed", "ignored")}
    if not whole["packages"]:
        print("Nothing here could be tested")
    return {"passed": all(r["passed"] for r in results), **whole}


def main():
    if len(sys.argv) == 3 and sys.argv[1] == "packages":
        print(" ".join(linux_packages(sys.argv[2])))
        return
    if len(sys.argv) != 5 or sys.argv[1] != "run" or sys.argv[4] not in PARTS:
        sys.exit(__doc__)
    src, out, part = sys.argv[2:]
    prepared = json.load(open(os.path.join(out, "result.json")))
    result = {"app": prepared["app"], "id": prepared["id"], "part": part, **test(src, out, prepared, part)}
    with open(os.path.join(out, f"tests-{part}.json"), "w") as f:
        json.dump(result, f, indent=2)
    if not result["passed"]:
        sys.exit("the patch's tests failed")


if __name__ == "__main__":
    main()
