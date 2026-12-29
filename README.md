# craft-web-overrides

Patched web builds of the [storytold](https://github.com/storytold) Craft apps, for fixes that aren't in a
storytold release yet. [craft.zuujis.com](https://craft.zuujis.com) serves storytold's own release zip for every
app, except the apps listed in [`manifest.json`](manifest.json), which it serves from this repo's releases.

## How it works

1. [`overrides.json`](overrides.json) lists, under `apps`, the fixes to add per app. `why` says what each one does. A fix is
   one of these:
   - a rules file in [`rules/`](rules) (`"rules": "rules/<app>.toml"`): new files, and small insertions at places that
     [`tools/rules.py`](tools/rules.py) looks up in the code by what they say, not by line number. Changes near those
     places don't matter, so it goes on fitting release after release;
   - a patch file in [`patches/`](patches) (`"patch": "patches/<app>.patch"`): one squashed diff against the storytold
     release it was made for, for a fix that rewrites existing code;
   - an upstream pull request (`"pr": 977`).

   Under `libs` are **library overrides**: a patch file on top of one commit (`base`) of storytold's
   [craft-libs](https://github.com/storytold/craft-libs) that app patches depend on with
   `git = "https://github.com/Zuujis/craft-libs", branch = "…"`. [That repository](https://github.com/Zuujis/craft-libs)
   shows the result; the patch file here is what builds use. Each build creates that library as a local
   git repository (fixed dates, so the same inputs give the same commits) and reaches it through a git `insteadOf`; the
   app's `Cargo.lock` is moved to its commit, and the patch file is part of the build id, so a fix in the library
   rebuilds every app that uses it. Code several apps need (the web builds' crash-recovery autosave,
   `craft-web-recovery`) lives there once; each app's fix only hooks it up.
2. [`.github/workflows/build.yml`](.github/workflows/build.yml) runs on GitHub Actions. Once a day (04:41 UTC) it looks for new
   storytold releases (a small job) and builds only an app whose newest release has not been tried yet; a run by hand
   can name apps or force a rebuild.
   Each app goes through [`app.yml`](.github/workflows/app.yml) on its own (original, build, test, start, changes, publish), so it is live as soon
   as it has passed and never waits for another app.
   Before any of our code goes in, [`tools/change_check.py`](tools/change_check.py) opens storytold's own release in a real
   browser and tries what each fix is for (the fix's `checks` in `overrides.json`): edit, reload, close the browser by
   force, save, open a second tab. A fix whose checks all pass there, twice, is not needed.
   For each app, [`tools/prepare.py`](tools/prepare.py) then checks out the newest storytold release tag and
   adds the fixes to it:
   - a fix that the release already has (its PR was merged, its patch file is already in it, or its rules file's
     `already` finds it) is dropped, and so is one that storytold's own release does not need;
   - when every fix of an app is dropped, the app leaves the manifest and the mirror goes back to
     storytold's own zip;
   - two lines added at the same place in a `Cargo.toml` are both kept, and `Cargo.lock` starts from the release's own;
   - any other fix that no longer fits fails that app's build, and the last good version stays live (step 6);
   - an app whose patched `Cargo.lock` uses a library override gets that library's commit.
3. The app is built the way storytold's release workflow builds it ([`tools/build.sh`](tools/build.sh):
   `packaging/web/package.sh` with the app's pinned Rust, translations and fonts, and the same Trunk), only when its release tag or patch commits changed.
   [`tools/check_imports.py`](tools/check_imports.py) then checks that every script the app loads is in the zip.
   Beside the build, [`tools/test_patch.py`](tools/test_patch.py) runs the tests of everything our fixes change: the
   app's library crates, its web part, and our own code in the libraries it uses (some of those tests run in headless
   Chrome). They run in three parts, each on its own machine; the library crates are linked with a faster linker. A test that fails is run again on its own, and one that also fails on storytold's release without the patch is ignored.
   Then [`tools/start_check.py`](tools/start_check.py) opens the built app in headless Chrome under the live site's content
   security policy. The app must finish loading, draw its window, and still be drawing after some clicks and keys and
   in a new document, and start again when the page is reloaded, with no crash. Pictures of each step are kept with the run.
   Last, [`tools/change_check.py`](tools/change_check.py) runs the same checks as in step 2 on the built app, and all of them must
   pass. Failing without the fix and passing with it is what shows that the fix works. Checks for Safari run in WebKit,
   the engine Safari uses, in its Linux version (WebKitGTK). That has no WebGPU, so a shader fix is checked against WebKit's size limit instead.
4. When all of it passed, [`tools/publish.py`](tools/publish.py) publishes the zip as a release `<app>-<version>-z<id>`, records its
   URL and SHA-256 in `manifest.json` ([`tools/publish.sh`](tools/publish.sh) commits it), and writes [`STATUS.md`](STATUS.md).
5. [`crafts-sync`](mirror/crafts-sync-rs) (on the server, every 15 minutes) reads `manifest.json`,
   downloads each listed zip, checks its SHA-256 and serves it as version `<version>-z<id>`.
6. When a fix doesn't fit a new release, or the build, its tests, the start check or a check of a fix fails, the app's `manifest.json` entry stays as it is:
   the last version that passed stays live. The app is tried again on the next two days, in case it was only a stopped
   runner or a network error, and storytold's next release is tried by itself. After a week, and then once
   a week, [`tools/overdue.py`](tools/overdue.py) fails the daily run, which is when GitHub sends an email. After 30
   days the app is tried once more, and if it still fails it goes back to storytold's own release, because an old build
   misses storytold's own fixes. An app that never had a good version is served as storytold's own release.

## Adding a fix

Add the rules file, patch file or PR to the app's `patches` in `overrides.json`, push, and start the build workflow.
Name its `checks` there too, from the list in [`tools/change_check.py`](tools/change_check.py). When none of them tries what the fix
is for, write one: it must fail on storytold's release. A fix without checks is not published.

Use rules when the fix is new code plus a few lines that hook it up. [`tools/rules.py`](tools/rules.py) describes the
format; `python3 tools/rules_test.py` tests it. Give each rules file an `already` that recognizes storytold's own
version of the fix.

Some web builds don't speak the messages of storytold's `craft-web-host` yet, with which a page that frames an app opens
files in it and stores what it saves. `rules/<app>-host.toml` adds them; [`rules/host/host.rs`](rules/host/host.rs) is the same
for every app, and the check `works_in_a_page` tries it. The rules drop out by themselves once a release has its own.

A fix that rewrites existing code is a patch file. To make one, change storytold's release checkout (`tools/prepare.py` leaves one) and save `git diff --binary --full-index <tag>`
in `patches/<app>.patch`; keep the change based on storytold's `main` so it can also go upstream as a PR.

To try an app's fixes locally: `tools/prepare.py <app> --src /tmp/<app> --out /tmp/result --manifest /dev/null`.

## License

The tools here are MIT. The apps and the patches keep their own licenses (MIT or Apache-2.0, see each app).
