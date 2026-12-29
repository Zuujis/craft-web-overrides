#!/usr/bin/env python3
"""Adds a fix to a checkout by looking its places up in the code, instead of by line numbers as a patch does.

    tools/rules.py rules/<app>.toml <checkout dir>        (tries the rules on a checkout, and changes it)

A rules file is TOML. All paths are inside the checkout, except `from`, which is inside rules/:

- `[[already]]`: `file` (may be a glob) and `text`. When any of these is found, the release has the fix, and nothing is done.
- `[[add]]`: `file` (a new file), and `from`, our file to put there.
- `[[dependency]]`: `file` (a Cargo.toml), `table` (its header without the brackets), and `line`. A crate the table or
  [dependencies] already has is left alone. `{craft-libs}` in the line stands for the commit of storytold's craft-libs
  that the release's own Cargo.toml uses most.
- `[[edit]]`: `file` (may be a glob: the place must be in exactly one of the files), optionally `in`, and one of:
  - `before`, `after` with `insert`: new lines before a statement or item (and the attributes and comments on it), or
    after it;
  - `at = "start"` or `at = "end"` with `insert`: new lines at the start or end of the block `in` names;
  - `item`: one more entry in the comma-separated list `in` names (fields, parameters, arguments);
  - `replace` with `with`.

A place is a piece of code. It is compared word by word, so spacing, line breaks, comments and trailing commas don't
matter, and it must be found exactly once. A list of places means: the first one that is found. `in` is a list of nested
places, from the outside in; each narrows the search to the block that follows it, or, when it ends in an opening bracket,
to what is inside that bracket. In files that aren't Rust a place is one or more whole lines, and only `before`, `after`
and `replace` work.

Anything that is not found, or is found twice, is an error: the fix is never half added.
"""
import collections, glob, os, re, sys, tomllib

HERE = os.path.dirname(os.path.abspath(__file__))
RULES = os.path.join(os.path.dirname(HERE), "rules")
OPEN = {"(": ")", "[": "]", "{": "}"}
CLOSE = set(OPEN.values())
TOKEN = re.compile(r"""
      (?P<space>\s+)
    | (?P<line>//[^\n]*)
    | (?P<block>/\*)
    | (?P<raw>(?:b|c)?r(?P<hashes>\#*)")
    | (?P<string>(?:b|c)?"(?:\\.|[^"\\])*")
    | (?P<char>b?'(?:\\(?:x[0-9a-fA-F]{2}|u\{[^}]*\}|.)|[^'\\\n])')
    | (?P<life>'\w+)
    | (?P<word>\w+)
    | (?P<mark>.)
""", re.X | re.S)


class NoPlace(Exception):
    """A rule's place isn't in the release, or isn't there exactly once."""


def tokens(text):
    """The Rust code's tokens as (text, start, end), without spaces, comments and trailing commas."""
    found, at = [], 0
    while at < len(text):
        m = TOKEN.match(text, at)
        end = m.end()
        if m["block"]:
            depth = 1
            while depth:
                part = re.compile(r"/\*|\*/").search(text, end)
                if not part:
                    raise NoPlace("a comment that never ends")
                depth += 1 if part[0] == "/*" else -1
                end = part.end()
        elif m["raw"]:
            close = text.find('"' + m["hashes"], end)
            if close < 0:
                raise NoPlace("a string that never ends")
            end = close + 1 + len(m["hashes"])
        if not (m["space"] or m["line"] or m["block"]):
            token = (text[at:end], at, end)
            if token[0] in CLOSE and found and found[-1][0] == ",":
                found.pop()
            found.append(token)
        at = end
    return found


def closing(toks, start):
    """The index of the bracket that closes the one at `start`."""
    depth = 0
    for i in range(start, len(toks)):
        if toks[i][0] in OPEN:
            depth += 1
        elif toks[i][0] in CLOSE:
            depth -= 1
            if depth == 0:
                return i
    raise NoPlace("a bracket that never closes")


def places(value):
    return [value] if isinstance(value, str) else value


def find(toks, place, low, high):
    """Where `place` is between the tokens `low` and `high`, as (first, last + 1)."""
    for option in places(place):
        want = [t[0] for t in tokens(option)]
        hits = [i for i in range(low, high - len(want) + 1) if all(toks[i + n][0] == w for n, w in enumerate(want))]
        if len(hits) > 1:
            raise NoPlace(f"found {len(hits)} times: {option}")
        if hits:
            return hits[0], hits[0] + len(want)
    raise NoPlace(f"not found: {' or '.join(places(place))}")


def scope(toks, path):
    """The tokens inside the block that `path` names: (first, closing bracket)."""
    low, high = 0, len(toks)
    for place in path:
        _, end = find(toks, place, low, high)
        opening = end - 1
        if toks[opening][0] not in OPEN:
            opening = end
            while opening < high and toks[opening][0] != "{":
                if toks[opening][0] == ";":
                    raise NoPlace(f"no block after: {place}")
                # `fn a(b: [u8; 2])`: skip what is in other brackets.
                opening = closing(toks, opening) + 1 if toks[opening][0] in OPEN else opening + 1
            if opening >= high:
                raise NoPlace(f"no block after: {place}")
        low, high = opening + 1, closing(toks, opening)
    return low, high


def line_start(text, at):
    return text.rfind("\n", 0, at) + 1


def indent_of(text, at):
    start = line_start(text, at)
    return re.match(r"[ \t]*", text[start:])[0]


def lines(block, indent):
    return "".join(f"{indent}{line}".rstrip() + "\n" for line in block.removesuffix("\n").split("\n"))


def put_before(text, at, block):
    """Whole lines before the statement at `at`, above its attributes and comments."""
    start = line_start(text, at)
    if text[start:at].strip():
        raise NoPlace("the place isn't at the start of a line")
    while start:
        above = line_start(text, start - 1)
        line = text[above:start].strip()
        if not line.startswith(("#[", "//")) or line.startswith("//!"):
            break
        start = above
    return text[:start] + lines(block, indent_of(text, at)) + text[start:]


def put_after_line(text, at, block, indent):
    """Whole lines after the line that `at` is on."""
    end = text.find("\n", at)
    if end < 0:
        text, end = text + "\n", len(text)
    return text[:end + 1] + lines(block, indent) + text[end + 1:]


def edit_rust(text, rule):
    toks = tokens(text)
    low, high = scope(toks, places(rule.get("in", [])))
    if "before" in rule:
        first, _ = find(toks, rule["before"], low, high)
        return put_before(text, toks[first][1], rule["insert"])
    if "after" in rule:
        first, end = find(toks, rule["after"], low, high)
        at = end - 1
        while toks[at][0] != ";":
            at += 1
            if at >= high:
                raise NoPlace(f"no end of the statement: {rule['after']}")
            if toks[at][0] in OPEN:
                at = closing(toks, at)
        return put_after_line(text, toks[at][1], rule["insert"], indent_of(text, toks[first][1]))
    if "replace" in rule:
        first, end = find(toks, rule["replace"], low, high)
        return text[:toks[first][1]] + rule["with"].strip("\n") + text[toks[end - 1][2]:]
    if high >= len(toks):
        raise NoPlace("`item` and `at` need `in`")
    close = toks[high][1]
    many_lines = not text[line_start(text, close):close].strip()
    if "item" in rule:
        last = toks[high - 1]
        if low == high:
            return text[:last[2]] + rule["item"] + text[last[2]:]
        comma = "" if last[0] == "," or text[last[2]:close].lstrip().startswith(",") else ","
        text = text[:last[2]] + comma + text[last[2]:]
        close += len(comma)
        if many_lines:
            start = line_start(text, close)
            return text[:start] + lines(rule["item"] + ",", indent_of(text, last[1])) + text[start:]
        inside = text[:close].rstrip()
        return inside.removesuffix(",") + ", " + rule["item"] + text[len(inside):]
    if not many_lines:
        raise NoPlace("the block is on one line")
    if rule["at"] == "start":
        return put_after_line(text, toks[low - 1][1], rule["insert"], indent_of(text, close) + "    ")
    last = toks[high - 1]
    if last[0] not in (";", "}", "{"):
        text = text[:last[2]] + ";" + text[last[2]:]
        close += 1
    start = line_start(text, close)
    return text[:start] + lines(rule["insert"], indent_of(text, close) + "    ") + text[start:]


def edit_lines(text, rule):
    """The same for a file that isn't Rust, where a place is whole lines."""
    kind = next((k for k in ("before", "after", "replace") if k in rule), None)
    if kind is None or "in" in rule:
        raise NoPlace("only `before`, `after` and `replace` work in this kind of file")
    for option in places(rule[kind]):
        want = [line.strip() for line in option.strip("\n").split("\n")]
        have = text.splitlines(keepends=True)
        hits = [i for i in range(len(have) - len(want) + 1) if [line.strip() for line in have[i:i + len(want)]] == want]
        if len(hits) > 1:
            raise NoPlace(f"found {len(hits)} times: {option}")
        if hits:
            first, end = hits[0], hits[0] + len(want)
            new = lines(rule["with" if kind == "replace" else "insert"], re.match(r"[ \t]*", have[first])[0])
            low = end if kind == "after" else first
            high = first if kind == "before" else end
            return "".join(have[:low]) + new + "".join(have[high:])
    raise NoPlace(f"not found: {' or '.join(places(rule[kind]))}")


def craft_libs_commit(src):
    """The commit of storytold's craft-libs that the release takes most of its library crates from."""
    crates = tomllib.loads(read(inside(src, "Cargo.toml"))).get("workspace", {}).get("dependencies", {}).values()
    commits = collections.Counter(crate["rev"] for crate in crates if isinstance(crate, dict) and "rev" in crate
                                  and crate.get("git", "").removesuffix(".git") == "https://github.com/storytold/craft-libs")
    if not commits:
        raise NoPlace("the release names no commit of craft-libs")
    return commits.most_common(1)[0][0]


def add_dependency(text, rule):
    name = next(iter(tomllib.loads(rule["line"])))
    header = f"[{rule['table']}]"
    table = tomllib.loads(text)
    for key in header_keys(header):
        table = table.get(key)
        if table is None:
            raise NoPlace(f"no table {header}")
    if name in table or name in tomllib.loads(text).get("dependencies", {}):
        return text
    have = text.splitlines(keepends=True)
    start = next((i for i, line in enumerate(have) if line.strip() == header), None)
    if start is None:
        raise NoPlace(f"no table {header}")
    end = next((i for i in range(start + 1, len(have)) if have[i].lstrip().startswith("[")), len(have))
    while have[end - 1].lstrip().startswith("#") or not have[end - 1].strip():
        end -= 1
    if not have[end - 1].endswith("\n"):
        have[end - 1] += "\n"
    new = "".join(have[:end]) + lines(rule["line"], "") + "".join(have[end:])
    tomllib.loads(new)
    return new


def header_keys(header):
    """The keys of a table header: [a.'b c'.d] is a, b c, d."""
    keys, table = [], tomllib.loads(header)
    while table:
        key = next(iter(table))
        keys.append(key)
        table = table[key]
    return keys


def inside(root, name):
    path = os.path.realpath(os.path.join(root, name))
    if not path.startswith(os.path.realpath(root) + os.sep):
        raise NoPlace(f"{name}: outside {root}")
    return path


def files(src, pattern, added=()):
    """The checkout's files a rule's `file` names, without the ones these rules added."""
    paths = sorted(inside(src, name) for name in glob.glob(pattern, root_dir=src, recursive=True))
    paths = [path for path in paths if os.path.isfile(path) and path not in added]
    if not paths:
        raise NoPlace("no such file")
    return paths


def read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def edit(src, rule, added):
    change = edit_rust if rule["file"].endswith(".rs") else edit_lines
    done, problems = [], []
    for path in files(src, rule["file"], added):
        try:
            done.append((path, change(read(path), rule)))
        except NoPlace as e:
            problems.append(str(e))
    if len(done) > 1:
        raise NoPlace("found in more than one file: " + ", ".join(os.path.relpath(path, os.path.realpath(src)) for path, _ in done))
    if not done:
        # "Found twice" says more than "not found" in the other files.
        raise NoPlace(next((p for p in problems if p.startswith("found")), problems[0]))
    write(*done[0])


def has(src, rule):
    try:
        return any(rule["text"] in read(path) for path in files(src, rule["file"]))
    except NoPlace:
        return False


def apply(rules_path, src):
    """Adds the fix to the checkout. False when the release already has it. Raises NoPlace when a place is missing;
    the checkout may then be half changed, and the caller must reset it."""
    with open(rules_path, "rb") as f:
        rules = tomllib.load(f)
    unknown = set(rules) - {"already", "add", "dependency", "edit"}
    if unknown:
        raise NoPlace(f"unknown rules: {', '.join(sorted(unknown))}")
    if any(has(src, rule) for rule in rules.get("already", [])):
        return False
    added = []
    for kind in ("add", "dependency", "edit"):
        for rule in rules.get(kind, []):
            try:
                if kind == "add":
                    path = inside(src, rule["file"])
                    if os.path.exists(path):
                        raise NoPlace("the release has a file with this name")
                    write(path, read(inside(RULES, rule["from"])))
                    added.append(path)
                elif kind == "dependency":
                    path = inside(src, rule["file"])
                    if not os.path.isfile(path):
                        raise NoPlace("no such file")
                    if "{craft-libs}" in rule["line"]:
                        rule = {**rule, "line": rule["line"].replace("{craft-libs}", craft_libs_commit(src))}
                    write(path, add_dependency(read(path), rule))
                else:
                    edit(src, rule, added)
            except NoPlace as e:
                raise NoPlace(f"{rule['file']}: {e}") from None
    return True


if __name__ == "__main__":
    try:
        print("added" if apply(sys.argv[1], sys.argv[2]) else "already in this release")
    except NoPlace as e:
        sys.exit(str(e))
