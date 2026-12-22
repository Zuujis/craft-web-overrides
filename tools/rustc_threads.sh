#!/bin/sh
# rustc for the tests, with its first half on every core instead of one. build.sh names it as RUSTC_WORKSPACE_WRAPPER,
# so only the app's own crates use it. The option is not finished in Rust yet, hence RUSTC_BOOTSTRAP: it is never used
# for what we publish, and test_patch.py builds again without it when a build fails.
rustc=$1
shift
RUSTC_BOOTSTRAP=1 exec "$rustc" "$@" "-Zthreads=$(nproc)"
