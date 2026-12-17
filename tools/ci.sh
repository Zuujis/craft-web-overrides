#!/usr/bin/env bash
# The steps of .gitea/workflows/build.yml.
#
#   ci.sh check                stop at once if this runner lacks a tool, disk, memory or network
#   ci.sh apps                 list this runner's apps in $JOB_TMP/apps, one per line
#   ci.sh build <n>            build the n-th of them; an empty slot does nothing
#   ci.sh publish <n> <dir>    publish the n-th of them from <dir>, a fresh checkout of main
#
# Building runs other people's build scripts, so it gets no token and a clean environment. A failed build or
# publish is written to $JOB_TMP/failed and the step still succeeds, so the next app is built anyway.
set -euo pipefail

check() {
  command -v rustup >/dev/null || PATH=$PATH:/opt/rust/cargo/bin
  bad=0
  for t in git curl python3 tar sha256sum timeout rustup; do
    command -v "$t" >/dev/null || { echo "missing: $t" >&2; bad=1; }
  done
  command -v zip >/dev/null || echo "no zip here; build.sh uses its own zip.py"
  disk=$(($(df -Pk "$JOB_TMP" | awk 'NR == 2 { print $4 }') / 1048576))
  mem=$(awk '/^(MemAvailable|SwapFree):/ { k += $2 } END { print int(k / 1048576) }' /proc/meminfo)
  echo "free disk ${disk} GB (need $MIN_DISK_GB), free memory + swap ${mem} GB (need $MIN_MEM_GB)"
  [ "$disk" -ge "$MIN_DISK_GB" ] || { echo "not enough free disk" >&2; bad=1; }
  [ "$mem" -ge "$MIN_MEM_GB" ] || { echo "not enough free memory + swap" >&2; bad=1; }
  for u in https://gitea.zuujis.com/api/v1/version https://github.com \
      https://static.rust-lang.org/dist/channel-rust-stable.toml.sha256; do
    curl -fsS -o /dev/null --max-time 20 --retry 2 "$u" || { echo "cannot reach $u" >&2; bad=1; }
  done
  [ "$bad" = 0 ] || { echo "this runner is not ready; nothing was built" >&2; exit 1; }
}

app_at() { # <n>
  sed -n "${1}p" "$JOB_TMP/apps"
}

choose() {
  cd "$JOB_TMP/repo"
  date +%s >"$JOB_TMP/start"
  : >"$JOB_TMP/failed"
  python3 -I -c 'import json, os, platform
arm = os.environ["ARM_APPS"].split()
apps = sorted(json.load(open("overrides.json"))["apps"])
for a in apps:
    if (a in arm) == (platform.machine() == "aarch64"):
        print(a)' >"$JOB_TMP/apps"
  # An app past the last slot would never be built: say so instead of staying quiet.
  slots=$(grep -c '^      - name: Build [0-9]' .gitea/workflows/build.yml)
  count=$(wc -l <"$JOB_TMP/apps")
  if [ "$count" -gt "$slots" ]; then
    echo "$count apps for this runner but only $slots Build steps in build.yml" >&2
    exit 1
  fi
  echo "apps:" $(cat "$JOB_TMP/apps")
}

clean() {
  env -i PATH="$JOB_TMP/bin:$PATH" HOME="$HOME" CARGO_HOME="$CARGO_HOME" RUSTUP_HOME="$RUSTUP_HOME" \
    XDG_CACHE_HOME="$XDG_CACHE_HOME" LANG=C.UTF-8 CARGO_TERM_COLOR=always \
    CARGO_NET_GIT_FETCH_WITH_CLI=true GIT_TERMINAL_PROMPT=0 GITEA=https://gitea.zuujis.com \
    GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=url.https://gitea.zuujis.com/zuujis-craft/.insteadOf \
    GIT_CONFIG_VALUE_0=https://github.com/zuujis-craft/ "$@"
}

build() { # <n>
  app=$(app_at "$1")
  [ -n "$app" ] || exit 0
  cd "$JOB_TMP/repo"
  command -v rustup >/dev/null || PATH=$PATH:/opt/rust/cargo/bin
  force=()
  [ "${FORCE:-}" != true ] || force=(--force)
  out=$JOB_TMP/results/result-$app
  if ! clean python3 tools/prepare.py "$app" --src "$JOB_TMP/src" --out "$out" "${force[@]}" >"$JOB_TMP/prepared"; then
    echo "$app" >>"$JOB_TMP/failed"
  elif grep -qx build=true "$JOB_TMP/prepared"; then
    # No new build starts after BUDGET seconds; the next run takes the rest.
    if [ $(($(date +%s) - $(cat "$JOB_TMP/start"))) -ge "$BUDGET" ]; then
      python3 -I -c 'import json, sys; p = sys.argv[1]; r = json.load(open(p)); r["build"] = False; json.dump(r, open(p, "w"))' "$out/result.json"
      echo "$app: left for the next run"
    elif ! clean timeout 90m tools/build.sh "$app" "$JOB_TMP/src" "$out"; then
      echo "$app" >>"$JOB_TMP/failed"
    fi
  else
    echo "$app: unchanged"
  fi
  chmod -R u+w "$JOB_TMP/src" 2>/dev/null || true
  rm -rf "$JOB_TMP/src"
}

publish() { # <n> <dir>
  app=$(app_at "$1")
  [ -n "$app" ] || exit 0
  cd "$2"
  url=${GITHUB_SERVER_URL%/}
  export GIT_TERMINAL_PROMPT=0 GIT_CONFIG_COUNT=1
  export GIT_CONFIG_KEY_0="http.$url/.extraHeader"
  export GIT_CONFIG_VALUE_0="Authorization: Basic $(printf 'x-access-token:%s' "$GITEA_TOKEN" | base64 -w0)"
  # The other runner writes the same two files. If it pushed first, publish again on top of it.
  # A failure here must not stop the job, or the apps after this one would not be built.
  for attempt in 1 2 3 4 5; do
    if ! git fetch -q "$url/$GITHUB_REPOSITORY.git" refs/heads/main ||
      ! git reset -q --hard FETCH_HEAD ||
      ! python3 -I tools/publish.py "$JOB_TMP/results" "$app" ||
      ! git add manifest.json STATUS.md; then
      echo "$app: publish attempt $attempt failed" >&2
      sleep 10
      continue
    fi
    if git diff --cached --quiet; then
      return 0
    fi
    # Nothing new to serve and no failure to clear: don't commit just the time of the run.
    old_row=$(git show HEAD:STATUS.md | grep -F "| $app |" || true)
    new_row=$(grep -F "| $app |" STATUS.md || true)
    if git diff --cached --quiet -- manifest.json && [[ $new_row == "| $app | unchanged:"* ]] &&
      [[ $old_row != *failed* ]]; then
      echo "$app: unchanged, nothing to publish"
      git reset -q --hard
      return 0
    fi
    git -c user.name=zuujiscom -c user.email=zuujis@gmail.com commit -qm "Update $app in manifest and status"
    if git push -q "$url/$GITHUB_REPOSITORY.git" HEAD:refs/heads/main; then
      return 0
    fi
    echo "$app: push $attempt refused, trying again"
  done
  echo "$app (publish)" >>"$JOB_TMP/failed"
}

case ${1:-} in
  check) check ;;
  apps) choose ;;
  build) build "$2" ;;
  publish) publish "$2" "$3" ;;
  *) echo "usage: ci.sh apps | build <n> | publish <n> <dir>" >&2; exit 2 ;;
esac
