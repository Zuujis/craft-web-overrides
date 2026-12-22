#!/usr/bin/env bash
# Builds one prepared app's web zip the way storytold's release `web` job does.
#
#   tools/build.sh <app> <checkout prepared by prepare.py> <result dir>
#   tools/build.sh <app> <checkout prepared by prepare.py> <result dir> test <libraries|app>
#
# Needs git, trunk and rustup. The zip is copied into <result dir>. With `test`, nothing is built for the web: the
# crates the patch touches are tested with the same toolchain, translations, fonts and libraries (test_patch.py).
set -euo pipefail

app=$1
tools=$(cd "$(dirname "$0")" && pwd)
src=$(cd "$2" && pwd)
out=$(cd "$3" && pwd)
mode=${4:-build}
deps=$(mktemp -d)
trap 'rm -rf "$deps"' EXIT
cd "$src"

# Some build machines have no zip.
if ! command -v zip >/dev/null; then
  mkdir "$deps/bin"
  install -m 755 "$tools/zip.py" "$deps/bin/zip"
  export PATH=$deps/bin:$PATH
fi

# The toolchain the app pins.
channel=$(sed -n 's/^channel *= *"\([0-9A-Za-z.-]*\)".*/\1/p' rust-toolchain.toml 2>/dev/null || true)
channel=${channel:-stable}
# Tried again: a runner's connection to the download server can drop.
for attempt in 1 2 3; do
  rustup toolchain install "$channel" --profile minimal --no-self-update --component clippy,rustfmt --target wasm32-unknown-unknown && break
  [ "$attempt" != 3 ] || exit 1
  sleep 20
done
export RUSTUP_TOOLCHAIN=$channel

# A download that stalls fails instead of hanging the whole run.
export GIT_HTTP_LOW_SPEED_LIMIT=1000 GIT_HTTP_LOW_SPEED_TIME=60

gitea_auth() { # curl settings that sign in with the read-only token, if there is one
  [ -z "${CRAFT_READ_TOKEN:-}" ] ||
    printf 'header = "Authorization: Basic %s"\n' "$(printf 'x-access-token:%s' "$CRAFT_READ_TOKEN" | base64 -w0)"
}

fetch_commit() { # <repository> <commit> <directory>
  git init -q "$3"
  # The Gitea copy first, GitHub when it lacks the commit.
  { [ -n "${GITEA:-}" ] && git -C "$3" fetch -q --depth 1 "$GITEA/zuujis-craft/${1#*/}.git" "$2"; } ||
    git -C "$3" fetch -q --depth 1 "https://github.com/$1.git" "$2"
  git -C "$3" checkout -q --detach FETCH_HEAD
}

# Translations, for apps that pin them.
if [ -f craft-i18n.rev ]; then
  rev=$(tr -d '[:space:]' <craft-i18n.rev)
  [[ "$rev" =~ ^[0-9a-f]{40}$ ]] || { echo "craft-i18n.rev is not a commit: $rev" >&2; exit 1; }
  fetch_commit storytold/craft-i18n "$rev" "$deps/craft-i18n"
  export CRAFT_I18N_DIR=$deps/craft-i18n CRAFT_I18N_REQUIRED=1
fi

# Fonts, for apps whose release builds the web app with them. The tests get them whenever the app pins them, as in
# storytold's own test runs: without them a test that draws Chinese text, for one, fails.
release=.github/workflows/release.yml
rev=$(sed -n 's/^ *craft-fonts-ref: *\([0-9a-f]\{40\}\).*/\1/p' "$release" 2>/dev/null | head -1 || true)
fonts=
if grep -qE '^ *web-craft-fonts: *true' "$release" 2>/dev/null; then
  [ -n "$rev" ] || { echo "$release wants craft-fonts but pins no commit" >&2; exit 1; }
  fonts=1
elif [ "$mode" = test ] && [ -n "$rev" ]; then
  fonts=1
fi
if [ -n "$fonts" ]; then
  echo "Fonts: craft-fonts $rev"
  fetch_commit storytold/craft-fonts "$rev" "$deps/craft-fonts"
  export CRAFT_FONTS_DIR=$deps/craft-fonts CRAFT_FONTS_REQUIRED=1
fi

prefix=$(printf '%s' "$app" | tr '[:lower:]' '[:upper:]')
version=$(python3 -I -c 'import json, sys; print(json.load(open(sys.argv[1]))["version"])' "$out/result.json")
BUILD_DATE=$(date -u +%Y-%m-%d)
BUILD_SHA=$(git rev-parse HEAD)
# Not for the tests: with these an app takes itself for an installed copy, and VectorCraft's tests then miss the fonts.
if [ "$mode" != test ]; then
  export BUILD_DATE BUILD_SHA "${prefix}_VERSION=$version" "${prefix}_BUILD_DATE=$BUILD_DATE" "${prefix}_BUILD_SHA=$BUILD_SHA"
fi
# PDFCraft asks for 1, which compiles each crate on a single core. The other apps use 16.
export CARGO_PROFILE_RELEASE_CODEGEN_UNITS=16
# The wasm is public: keep this machine's folders out of it.
export CARGO_INCREMENTAL=0
export CARGO_TARGET_WASM32_UNKNOWN_UNKNOWN_RUSTFLAGS="--remap-path-prefix=$src=/build/src --remap-path-prefix=${CARGO_HOME:-$HOME/.cargo}=/build/cargo"

# Our library overrides: prepare.py built them as local repositories under <result dir>/libs, and cargo reaches them
# through the GitHub address the patched apps name.
export CARGO_NET_GIT_FETCH_WITH_CLI=true
n=${GIT_CONFIG_COUNT:-0}
for lib in "$out"/libs/*/; do
  [ -d "$lib/.git" ] || continue
  # The second owner is the library's earlier address, which older patch files still name.
  for owner in Zuujis zuujis-craft; do
    export "GIT_CONFIG_KEY_$n=url.file://${lib%/}.insteadOf" "GIT_CONFIG_VALUE_$n=https://github.com/$owner/$(basename "$lib")"
    n=$((n + 1))
    export GIT_CONFIG_COUNT=$n
  done
done

# Dependencies come from the Gitea copy where it has every commit the app pins (nearer than GitHub), else GitHub.
if [ -n "${GITEA:-}" ] && [ -f Cargo.lock ]; then
  n=${GIT_CONFIG_COUNT:-0}
  for repo in $(sed -n 's|^source = "git+https://github.com/storytold/\([A-Za-z0-9_.-]*\)[?#].*|\1|p' Cargo.lock | sed 's|\.git$||' | sort -u); do
    all=1
    for sha in $(sed -n "s|^source = \"git+https://github.com/storytold/${repo//./\\.}\(\.git\)\{0,1\}[?#].*#\([0-9a-f]\{40\}\)\"|\2|p" Cargo.lock | sort -u); do
      # The header goes in on stdin, so the token is not in the process list.
      gitea_auth | curl -K - -fsS -o /dev/null --max-time 15 "$GITEA/api/v1/repos/zuujis-craft/$repo/git/commits/$sha" 2>/dev/null ||
        { all=; break; }
    done
    if [ -z "$all" ]; then
      echo "$repo: from GitHub"
      continue
    fi
    export "GIT_CONFIG_KEY_$n=url.$GITEA/zuujis-craft/$repo.insteadOf" "GIT_CONFIG_VALUE_$n=https://github.com/storytold/$repo"
    n=$((n + 1))
    export GIT_CONFIG_COUNT=$n
    echo "$repo: from Gitea"
  done
fi

if [ "$mode" = test ]; then
  # Panics still name their file and line without debug info, and the binaries fit the disk.
  export CARGO_PROFILE_DEV_DEBUG=0 CARGO_PROFILE_TEST_DEBUG=0 CARGO_PROFILE_TEST_STRIP=symbols
  # The libraries' tests took 40 minutes for VectorCraft and take 23 with these two. Rust brings a fast linker for x86
  # only; on ARM it uses the machine's, which is slow.
  if [ "$5" = libraries ]; then
    export RUSTC_WORKSPACE_WRAPPER=$tools/rustc_threads.sh
    if command -v mold >/dev/null; then
      export CARGO_TARGET_AARCH64_UNKNOWN_LINUX_GNU_RUSTFLAGS="-Clink-arg=-fuse-ld=mold"
    fi
  fi
  python3 -I "$tools/test_patch.py" run "$src" "$out" "$5"
  exit
fi

# Fetch the dependencies first: trunk hides what it is downloading.
cargo fetch --target wasm32-unknown-unknown

# For DEFER_WASM_OPT_APPS, wasm-opt runs after the build, as storytold's web and web-optimize jobs do:
# trunk builds with a stand-in that only records each wasm-opt call, so wasm-opt never runs while
# wasm-bindgen still holds its memory, and then the recorded calls run with their own time limit.
if grep -qxF "$app" < <(tr ' ' '\n' <<<"${DEFER_WASM_OPT_APPS:-}"); then
  fetch_commit storytold/craft-common-actions "$DEFER_WASM_OPT_COMMIT" "$deps/common"
  defer=$deps/common/actions/defer-wasm-opt/defer_wasm_opt.py
  state=$deps/defer-state
  site=$deps/defer-site
  trunk_version=$(trunk --version | awk '{ print $2 }')
  python3 -I "$defer" prepare --state "$state" --root "$src" --trunk-version "$trunk_version"
  # The stand-in's build runs package.sh again with the real wasm-opt when it can't defer.
  timeout "${BUILD_MINUTES:-90}m" "$state/build" packaging/web/package.sh
  python3 -I "$defer" finish --state "$state" --root "$src" --out "$site"
  if [ -d "$site/dist" ]; then
    timeout "${OPTIMIZE_MINUTES:-45}m" python3 -I "$defer" replay --root "$src" --out "$site"
    packaging/web/package.sh --skip-build
    python3 -I "$defer" check-names --root "$src" --out "$site"
  fi
else
  timeout "${BUILD_MINUTES:-90}m" packaging/web/package.sh
fi
# A page that imports a file the package lacks never finishes loading, so such a package isn't published.
for package in dist/release/"$app"-web-*.zip; do
  python3 -I "$tools/check_imports.py" "$package"
done
cp dist/release/"$app"-web-*.zip "$out/"
