#!/usr/bin/env python3
"""Fails when a script in a built web app imports a file that the package doesn't contain.

    tools/check_imports.py <zip>

Such a page never gets past its loading screen. Only the static imports wasm-bindgen writes are read.
"""
import posixpath, re, sys, zipfile

IMPORT = re.compile(r"""^\s*(?:import|export)\b[^;'"\n]*?(?:\bfrom\s*)?['"](\.{1,2}/[^'"]+)['"]""", re.M)


def missing(names, read):
    """[(script, file it imports)] for each import that isn't in `names`; `read(name)` gives a script's text."""
    found = []
    for name in sorted(n for n in names if n.endswith(".js")):
        for target in sorted(set(IMPORT.findall(read(name)))):
            path = posixpath.normpath(posixpath.join(posixpath.dirname(name), target.split("?")[0]))
            if path not in names:
                found.append((name, path))
    return found


def main():
    with zipfile.ZipFile(sys.argv[1]) as z:
        names = set(z.namelist())
        gaps = missing(names, lambda name: z.read(name).decode("utf-8", "replace"))
    for script, path in gaps:
        print(f"{script} imports {path}, which is not in the package", file=sys.stderr)
    sys.exit(1 if gaps else 0)


if __name__ == "__main__":
    main()
