"""Rules for the output of commands we know: test runners, compilers and linters (decision 117,
docs/guides/caching-and-sessions.md#rules-for-commands).

An agent's tool call says which command it ran, next to the result. When every part of that command is one we know (or
prints next to nothing, such as ``cd`` or ``echo``), its output gets two more rules:

* runs of lines that only say a test passed, or that a build step went on, become one line with their count;
* diagnostics with the same message become one line with every place it was reported. No place is left out.

Anything else is left alone: a command we don't know, one with quotes or a pipe we can't follow, and any line these
patterns don't match in full. The output depends only on the command and the text, so it is the same every turn.
"""

from __future__ import annotations

import re
from functools import lru_cache
from typing import Literal

RAW = "MERITORDER_RAW=1"  # before a command: leave its output as it is
MIN_CHARS = 1000  # known output is worth shortening well below the general rules' min_chars
MIN_RUN = 3  # fewer lines (or places) than this stay as they are
MAX_COMMAND = 4000  # a longer command is a script: not worth following
MAX_LINE = 1000  # longer lines are never one of these, and stay

Kind = Literal["known", "raw"]

# What a part of a command may start with, after variables and wrappers are taken off.
_KNOWN = re.compile(
    r"(?:py\.?test|jest|vitest|mocha|ava|tox|nox|rspec|phpunit|ctest|unittest"
    r"|go (?:test|build|vet)|cargo (?:\+\S+ )?(?:test|nextest|build|check|clippy)"
    r"|(?:npm|pnpm|yarn|bun) (?:run )?(?:test|build|lint|check|type-?check)(?::\S+)?|npm t|node --test"
    r"|make(?: -\S+)*(?: (?:test|check|build|lint|all))?(?= *$)|mvn|(?:\./)?mvnw|gradle|(?:\./)?gradlew|dotnet (?:test|build)|swift (?:test|build)"
    r"|tsc|vue-tsc|mypy|pyright|basedpyright|ruff check|flake8|pylint|eslint|biome (?:check|lint)|oxlint|golangci-lint"
    r"|gcc|g\+\+|cc|clang|clang\+\+|javac|rustc)(?= |$)")
_QUIET = re.compile(r"(?:cd|echo|printf|pwd|export|source|\.|set|unset|mkdir|rm|touch|true|:|sleep|ulimit|pushd|popd|nvm use)(?= |$)")
_PASSES_ON = re.compile(r"(?:tail|head|tee|cat)(?: -\S+| \d+| [\w./-]+)*$")  # after a pipe: the same lines, or fewer
_ASSIGN = re.compile(r"[A-Za-z_]\w*=[^\s'\"$`]*\s+")
_WRAPPER = re.compile(
    r"(?:rtk (?:bypass|proxy)|env|time|nice|command|exec|sudo|xvfb-run|npx(?: --?[a-z-]+)*|bunx|pnpm (?:exec|dlx)|yarn exec|npm exec(?: --)?"
    r"|(?:uv|poetry|pdm|hatch|pipenv|rye) run(?: --?[a-z-]+)*|bundle exec|python[\d.]*(?: -[a-zA-Z])* -m|timeout(?: -\S+)* [\d.]+[smh]?|coverage run -m) "
    r"|(?:\S*/)?(?:\.venv|venv|node_modules/\.bin|vendor/bin)(?:/bin)?/(?=\w)")
_REDIRECT = re.compile(r"\s*(?:\d?>&\d|&?>+ ?/dev/null|\d> ?/dev/null)")


@lru_cache(maxsize=4096)
def kind_of(command: str) -> Kind | None:
    """``known`` when the rules here may be applied to all this command prints; ``raw`` when it asks for its output as
    it is; None for anything else, `rtk ...` too: that output is short already. (Mostly the call doesn't show rtk, whose
    hooks rewrite the command as it runs. These rules find next to nothing in what it prints, and lose nothing.)"""
    if re.search(rf"(?:^|[\s;&|(]){RAW}\s", command):
        return "raw"
    if len(command) > MAX_COMMAND:
        return None
    known = False
    for part in re.split(r"&&|\|\||;|\n", _REDIRECT.sub("", command.replace("\\\n", " "))):
        first, *pipes = part.split("|")
        words = _bare(first)
        if not words and not pipes:
            continue
        if _KNOWN.match(words):
            known = True
        elif not _QUIET.match(words) or pipes:
            return None
        if any(not _PASSES_ON.match(p.strip()) for p in pipes):
            return None  # a grep, say: the agent chose these lines
    return "known" if known else None


def _bare(part: str) -> str:
    """One part of a command without the variables and wrappers before it: `CI=1 uv run pytest -q` is `pytest -q`."""
    part = " ".join(part.split()) + " "
    while m := _ASSIGN.match(part) or _WRAPPER.match(part):
        part = part[m.end():]
    return part.strip()


# A whole line that only says something passed.
_PASSED = re.compile(
    r"(?=\S+::)\S.* (?:PASSED|SKIPPED)(?: +\[ *\d+%\])?"  # pytest -v
    r"|(?:\S+\.py )?[.s]+(?: +\[ *\d+%\])?"  # pytest: dots
    r"|\[gw\d+\] \[ *\d+%\] PASSED \S.*"  # pytest-xdist
    r"|test \S.* \.\.\. ok|\w+ \([\w.]+\)(?: \.\.\.|.* \.\.\.) ok"  # cargo test, unittest -v
    r"|=== (?:RUN|PAUSE|CONT|NAME) +\S+|\s*--- PASS: \S+ \([\d.]+s\)"  # go test -v
    r"|\s*[\u2713\u2714\u221a] \S.*"  # jest, vitest, mocha, node --test
    r"|\s*ok \d+ (?:- )?\S.*|\s*# Subtest: \S.*|\s+(?:---|\.\.\.|duration_ms: [\d.]+|type: '\w+')"  # TAP, and node --test's notes
    r"|\s*\d+/\d+ Test +#\d+: .* Passed +[\d.]+ sec|\s*Start +\d+: \S.*"  # ctest
    r"|\s*Passed \S.* \[(?:< )?\d+ m?s\]")  # dotnet test
_GO_HEADING = re.compile(r"=== (?:RUN|CONT|NAME) ")  # what follows belongs to this test
_STEP = re.compile(
    r"\s*(?:Compiling|Checking|Downloading|Downloaded|Fresh|Locking|Adding|Unpacking) \S+ v?\d\S*(?: \(.*\))?"  # cargo
    r"|\s*Downloading crates \.\.\.|\[INFO\] (?:Downloading|Downloaded) from \S.*|(?:Downloading|Downloaded) from \S.*"  # maven
    r"|> Task :\S+(?: (?:UP-TO-DATE|NO-SOURCE|FROM-CACHE|SKIPPED))?")  # gradle
# A diagnostic on one line: where, then what. path(1,2): text · path:1:2: text · path:1: text · (eslint) 1:2  error  text
_DIAGNOSTIC = re.compile(r"(\s*)(?:([^\s:()]+)(?:\((\d+,\d+)\)|:(\d+(?::\d+)?)):|(\d+:\d+) ) *(\S.*)")


def shorten(text: str) -> str:
    """The rules for a known command's output (already without terminal codes)."""
    lines = text.split("\n")
    out: list[str] = []
    said = False
    i = 0
    while i < len(lines):
        for what, rx in (("lines of passing or skipped tests", _PASSED), ("lines of build steps", _STEP)):
            j = i
            while j < len(lines) and len(lines[j]) <= MAX_LINE and rx.fullmatch(lines[j]):
                j += 1
            while j > i and _GO_HEADING.match(lines[j - 1]):
                j -= 1
            if j - i >= MIN_RUN:
                how = "" if said else f"; {RAW} before the command keeps them"
                out.append(f"[{j - i} {what} omitted by Merit Order{how}]")
                said = True
                break
        else:
            j = i
            found = []
            while j < len(lines) and len(lines[j]) <= MAX_LINE and (m := _DIAGNOSTIC.fullmatch(lines[j])):
                found.append(m)
                j += 1
            if j - i >= MIN_RUN:
                out += _grouped(found)
            else:
                j = i + 1
                out.append(lines[i])
        i = j
    return "\n".join(out)


def _grouped(found: list[re.Match]) -> list[str]:
    """Consecutive diagnostics, with those that say the same thing on one line: the message, then each place."""
    by_message: dict[tuple[str, str], list[re.Match]] = {}
    for m in found:
        by_message.setdefault((m[1], m[6]), []).append(m)
    out = []
    for m in found:
        same = by_message.get((m[1], m[6]))
        if same is None:
            continue  # on an earlier line
        if len(same) < MIN_RUN:
            out.append(m[0])
            continue
        files: dict[str, list[str]] = {}
        for s in same:
            files.setdefault(s[2] or "", []).append((s[3] or s[4] or s[5]).replace(",", ":"))
        places = "; ".join(f"{f}:{', '.join(at)}" if f else ", ".join(at) for f, at in files.items())
        out.append(f"{m[1]}{m[6]} [{len(same)} places: {places}]")
        del by_message[(m[1], m[6])]
    return out
