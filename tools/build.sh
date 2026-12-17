#!/usr/bin/env bash
# Builds one prepared app's web zip the way storytold's release `web` job does.
#
#   tools/build.sh <app> <checkout prepared by prepare.py> <result dir>
#
# Needs git, trunk and rustup. The zip is copied into <result dir>.
set -euo pipefail

app=$1
tools=$(cd "$(dirname "$0")" && pwd)
src=$(cd "$2" && pwd)
out=$(cd "$3" && pwd)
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

# Fonts, for apps whose release builds the web app with them.
release=.github/workflows/release.yml
if grep -qE '^ *web-craft-fonts: *true' "$release" 2>/dev/null; then
  rev=$(sed -n 's/^ *craft-fonts-ref: *\([0-9a-f]\{40\}\).*/\1/p' "$release" | head -1)
  [ -n "$rev" ] || { echo "$release wants craft-fonts but pins no commit" >&2; exit 1; }
  fetch_commit storytold/craft-fonts "$rev" "$deps/craft-fonts"
  export CRAFT_FONTS_DIR=$deps/craft-fonts CRAFT_FONTS_REQUIRED=1
fi

prefix=$(printf '%s' "$app" | tr '[:lower:]' '[:upper:]')
version=$(python3 -I -c 'import json, sys; print(json.load(open(sys.argv[1]))["version"])' "$out/result.json")
BUILD_DATE=$(date -u +%Y-%m-%d)
BUILD_SHA=$(git rev-parse HEAD)
export BUILD_DATE BUILD_SHA "${prefix}_VERSION=$version" "${prefix}_BUILD_DATE=$BUILD_DATE" "${prefix}_BUILD_SHA=$BUILD_SHA"
# The wasm is public: keep this machine's folders out of it.
export CARGO_INCREMENTAL=0
export CARGO_TARGET_WASM32_UNKNOWN_UNKNOWN_RUSTFLAGS="--remap-path-prefix=$src=/build/src --remap-path-prefix=${CARGO_HOME:-$HOME/.cargo}=/build/cargo"

# Dependencies come from the Gitea copy where it has every commit the app pins (nearer than GitHub), else GitHub.
if [ -n "${GITEA:-}" ] && [ -f Cargo.lock ]; then
  n=${GIT_CONFIG_COUNT:-0}
  for repo in $(sed -n 's|^source = "git+https://github.com/storytold/\([A-Za-z0-9_.-]*\)[?#].*|\1|p' Cargo.lock | sed 's|\.git$||' | sort -u); do
    all=1
    for sha in $(sed -n "s|^source = \"git+https://github.com/storytold/${repo//./\\.}\(\.git\)\{0,1\}[?#].*#\([0-9a-f]\{40\}\)\"|\2|p" Cargo.lock | sort -u); do
      curl -fsS -o /dev/null --max-time 15 "$GITEA/api/v1/repos/zuujis-craft/$repo/git/commits/$sha" 2>/dev/null || { all=; break; }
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

# Fetch the dependencies first: trunk hides what it is downloading.
cargo fetch --target wasm32-unknown-unknown

packaging/web/package.sh
cp dist/release/"$app"-web-*.zip "$out/"
