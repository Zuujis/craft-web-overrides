#!/usr/bin/env python3
"""The part of `zip` that packaging/web/package.sh uses, for build machines without it.

    zip.py -qr9 <archive> <path>... [-x <pattern>...]

Adds to the archive if it exists. -0 stores without compressing.
"""
import fnmatch
import os
import sys
import zipfile


def main(args):
    flags = "".join(a[1:] for a in args if a.startswith("-") and a != "-x")
    rest = [a for a in args if a == "-x" or not a.startswith("-")]
    excluded = []
    if "-x" in rest:
        excluded = rest[rest.index("-x") + 1:]
        rest = rest[:rest.index("-x")]
    if len(rest) < 2 or set(flags) - set("qr0123456789"):
        sys.exit("zip.py: unsupported arguments: " + " ".join(args))
    archive, paths = rest[0], rest[1:]
    level = next((int(c) for c in flags if c.isdigit()), 6)
    method = zipfile.ZIP_DEFLATED if level else zipfile.ZIP_STORED
    with zipfile.ZipFile(archive, "a", method, compresslevel=level or None) as out:
        for path in paths:
            names = [path]
            for folder, folders, files in os.walk(path):
                names += [os.path.join(folder, n) for n in folders + files]
            for name in sorted(names):
                if not any(fnmatch.fnmatchcase(name, p) for p in excluded):
                    out.write(name)


main(sys.argv[1:])
