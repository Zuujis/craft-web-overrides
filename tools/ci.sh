#!/usr/bin/env bash
# The steps of .gitea/workflows/build.yml.
#
#   ci.sh releases <dir>       in <dir>, a checkout of main: new=true and apps= the released apps (needs GITEA_TOKEN)
#   ci.sh check                stop at once if this runner lacks a tool, disk, memory or network
#   ci.sh apps                 list every app and claim this runner's first one (needs GITEA_TOKEN)
#   ci.sh build <n>            build the app claimed for slot n; an empty slot does nothing
#   ci.sh publish <n> <dir>    publish it from <dir>, a fresh checkout of main, then claim the next one
#
# Both runners take apps from one list, slowest first: whichever is free claims the next app by pushing
# refs/claims/<run>/<app>. Gitea refuses a second push to the same ref, so no app is built twice. The
# claimed apps go in $JOB_TMP/apps, one per line, in slot order.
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

releases() { # <dir>
  cd "$1"
  git_auth
  # A release already looked at is one the manifest was built from, or one with a refs/seen/<app>/<tag> ref.
  latest=$(python3 -I -c 'import json, sys
sys.path.insert(0, "tools")
import prepare
manifest = json.load(open("manifest.json"))
for app in sorted(json.load(open("overrides.json"))["apps"]):
    tag = prepare.latest_release(app)
    if not prepare.VERSION.fullmatch(tag.lstrip("v")) or ".." in tag:
        sys.exit(f"{app}: release tag {tag!r} does not look like a version")
    print(app, tag, int(manifest.get(app, {}).get("upstream_tag") == tag))')
  seen=$(git ls-remote "$url/$GITHUB_REPOSITORY.git" 'refs/seen/*' | awk '{ print $2 }')
  new=false
  apps=
  while read -r app tag built; do
    ref=refs/seen/$app/$tag
    if [ "$built" = 1 ] || grep -qxF "$ref" <<<"$seen"; then
      continue
    fi
    echo "$app: new release $tag"
    new=true
    apps+="$app "
    git push -q "$url/$GITHUB_REPOSITORY.git" "HEAD:$ref"
  done <<<"$latest"
  echo "new=$new" >>"$GITHUB_OUTPUT"
  echo "apps=${apps% }" >>"$GITHUB_OUTPUT"
  echo "new releases: $new"
}

app_at() { # <n>
  sed -n "${1}p" "$JOB_TMP/apps"
}

git_auth() { # the job token for this repository, for the git commands that follow
  url=${GITHUB_SERVER_URL%/}
  export GIT_TERMINAL_PROMPT=0 GIT_CONFIG_COUNT=1
  export GIT_CONFIG_KEY_0="http.$url/.extraHeader"
  export GIT_CONFIG_VALUE_0="Authorization: Basic $(printf 'x-access-token:%s' "$GITEA_TOKEN" | base64 -w0)"
}

claim() { # the next app nobody has taken, into $JOB_TMP/apps; run in a checkout with git_auth done
  if [ $(($(date +%s) - $(cat "$JOB_TMP/start"))) -ge "$BUDGET" ]; then
    echo "past BUDGET: no more apps on this runner; the next run takes the rest"
    return 0
  fi
  taken=$(git ls-remote "$url/$GITHUB_REPOSITORY.git" "refs/claims/$GITHUB_RUN_ID/*" | sed 's|.*/||') || return 0
  tree=$(git hash-object -t tree -w --stdin </dev/null)
  # Memory + swap this machine has in all, for BIG_APPS.
  total=$(awk '/^(MemTotal|SwapTotal):/ { k += $2 } END { print int(k / 1048576) }' /proc/meminfo)
  while read -r next; do
    if grep -qxF "$next" <<<"$taken"; then
      continue
    fi
    if grep -qxF "$next" < <(tr ' ' '\n' <<<"${BIG_APPS:-}") && [ "$total" -lt "$BIG_MEM_GB" ]; then
      echo "$next: needs $BIG_MEM_GB GB of memory + swap, this runner has $total; left for the other runner"
      continue
    fi
    mark=$(echo "$(uname -m) $(hostname) $(date +%s%N)" |
      git -c user.name=zuujiscom -c user.email=zuujis@gmail.com commit-tree "$tree")
    if git push -q "$url/$GITHUB_REPOSITORY.git" "$mark:refs/claims/$GITHUB_RUN_ID/$next" 2>/dev/null; then
      echo "$next" >>"$JOB_TMP/apps"
      echo "claimed $next"
      return 0
    fi
    echo "$next: taken by the other runner"
  done <"$JOB_TMP/all"
  echo "no apps left"
}

choose() {
  cd "$JOB_TMP/repo"
  date +%s >"$JOB_TMP/start"
  : >"$JOB_TMP/failed"
  : >"$JOB_TMP/apps"
  python3 -I -c 'import json, os
apps = sorted(json.load(open("overrides.json"))["apps"])
only = os.environ.get("ONLY_APPS", "").split()
if only:
    apps = [a for a in apps if a in only]
first = [a for a in os.environ.get("FIRST_APPS", "").split() if a in apps]
for a in first + [a for a in apps if a not in first]:
    print(a)' >"$JOB_TMP/all"
  # An app past the last slot would never be built: say so instead of staying quiet.
  slots=$(grep -c '^      - name: Build [0-9]' .gitea/workflows/build.yml)
  count=$(wc -l <"$JOB_TMP/all")
  if [ "$count" -gt "$slots" ]; then
    echo "$count apps but only $slots Build steps in build.yml" >&2
    exit 1
  fi
  echo "apps:" $(cat "$JOB_TMP/all")
  git_auth
  # Runs never overlap (the workflow's concurrency group), so claims of other runs are left over: remove them.
  git ls-remote "$url/$GITHUB_REPOSITORY.git" 'refs/claims/*' | awk '{ print $2 }' |
    { grep -v "^refs/claims/$GITHUB_RUN_ID/" || true; } | while read -r old; do
      git push -q "$url/$GITHUB_REPOSITORY.git" ":$old" 2>/dev/null || true
    done
  claim
}

# The zuujis-craft repositories are private. CRAFT_READ_TOKEN (an Actions secret) can only read them; builds hold it.
# A runner may rewrite Gitea's address in its git config, and git picks a header by the address it ends up using,
# so the token is given for both.
clean() {
  local read=(GIT_CONFIG_COUNT=1) repos=https://gitea.zuujis.com/zuujis-craft/ used header
  if [ -n "${CRAFT_READ_TOKEN:-}" ]; then
    used=$(env -i PATH="$PATH" HOME="$HOME" git ls-remote --get-url "$repos")
    header="Authorization: Basic $(printf 'x-access-token:%s' "$CRAFT_READ_TOKEN" | base64 -w0)"
    read=(GIT_CONFIG_COUNT=3 "GIT_CONFIG_KEY_1=http.$repos.extraHeader" "GIT_CONFIG_VALUE_1=$header"
      "GIT_CONFIG_KEY_2=http.$used.extraHeader" "GIT_CONFIG_VALUE_2=$header")
    # Not rewritten: the header once, or git would send it twice.
    [ "$used" != "$repos" ] || read=(GIT_CONFIG_COUNT=2 "${read[@]:1:2}")
  fi
  env -i PATH="$JOB_TMP/bin:$PATH" HOME="$HOME" CARGO_HOME="$CARGO_HOME" RUSTUP_HOME="$RUSTUP_HOME" \
    XDG_CACHE_HOME="$XDG_CACHE_HOME" LANG=C.UTF-8 CARGO_TERM_COLOR=always \
    CARGO_NET_GIT_FETCH_WITH_CLI=true GIT_TERMINAL_PROMPT=0 GITEA=https://gitea.zuujis.com \
    "${read[@]}" GIT_CONFIG_KEY_0=url.https://gitea.zuujis.com/zuujis-craft/.insteadOf \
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
    # build.sh limits the build and the deferred wasm-opt itself; this only stops a step they don't cover.
    elif ! clean BUILD_MINUTES="$BUILD_MINUTES" OPTIMIZE_MINUTES="$OPTIMIZE_MINUTES" \
      DEFER_WASM_OPT_APPS="${DEFER_WASM_OPT_APPS:-}" DEFER_WASM_OPT_COMMIT="$DEFER_WASM_OPT_COMMIT" \
      CRAFT_READ_TOKEN="${CRAFT_READ_TOKEN:-}" \
      timeout "$((BUILD_MINUTES + OPTIMIZE_MINUTES + 15))m" tools/build.sh "$app" "$JOB_TMP/src" "$out"; then
      echo "$app" >>"$JOB_TMP/failed"
    fi
  else
    echo "$app: unchanged"
  fi
  chmod -R u+w "$JOB_TMP/src" 2>/dev/null || true
  rm -rf "$JOB_TMP/src"
}

publish_app() { # $app, from the current directory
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

publish() { # <n> <dir>
  app=$(app_at "$1")
  [ -n "$app" ] || exit 0
  cd "$2"
  git_auth
  publish_app
  claim
}

case ${1:-} in
  releases) releases "$2" ;;
  check) check ;;
  apps) choose ;;
  build) build "$2" ;;
  publish) publish "$2" "$3" ;;
  *) echo "usage: ci.sh releases <dir> | check | apps | build <n> | publish <n> <dir>" >&2; exit 2 ;;
esac
