"""DF: Dockerfiles. A catalog's apps are built on a person's machine, so the build is read for what it asks of the
builder: another build frontend (a program that runs in the build), a file or a repository fetched with no checksum, a download
piped into a shell, a key or host access handed to a build step, a secret written in the image. Four more are warnings that go
into the summary of a review: a base image with no version or not pinned by digest, a final stage that runs as root, and a copy
from an image that is not a stage of the file.

The file is read as text: lines continued with the escape character are one instruction, the parser directives at the top are
read, a here-document belongs to the instruction that opens it, `ONBUILD` is looked through, and a base image or the source of
an `ADD` written with an `ARG` or an `ENV` of the file is resolved from its default. Nothing is executed or fetched. Every
pattern is bounded or linear, so a line of a megabyte takes a fraction of a second.

Which files are Dockerfiles. Compose accepts any name for `build.dockerfile`, so a name is not enough: a file is judged when it is
named like one (`Dockerfile`, `Dockerfile.dev`, `app.Dockerfile`), when a build of the unit names it (`build.docker`,
`Dockerfile.yml`), and, as a net, when a file of a unit starts like one (a parser directive, `FROM`, or an `ARG` and a `FROM`).

Calibration: the 13 Dockerfiles of the first demo catalog held no error, DF22 14 times and DF23 12 times, which is why they are
warnings: a demo image that runs on a laptop and is not pinned or runs as root is a choice to look at, not a fault."""

import posixpath
import re
from typing import Dict, List, NamedTuple, Optional, Set, Tuple

from ..report import ERROR, WARNING, Problem
from ..tree import REGULAR
from . import PER_FILE, Context, basename, problem, read_limit, table, text_of, unit_of
from .images import known, services_of_tree, services_of_units
from .secrets import names_a_secret
from .workflows import downloads_into_a_shell

RULES = table([
    ("DF01", ERROR, "# syntax= names something other than docker/dockerfile[:tag]",
     "{path}:{line}: # syntax= names another frontend. A build frontend is a program that runs in the build. Use "
     "docker/dockerfile or remove the line."),
    ("DF02", ERROR, "ADD of a URL or a .git address without --checksum=",
     "{path}:{line}: ADD of a URL without --checksum. Fix: download it in a RUN and check its digest, or add "
     "--checksum=sha256:..."),
    ("DF03", ERROR, "curl or wget piped to sh, bash, python, perl, node or sudo",
     "{path}:{line}: a download is piped into a shell. Fix: download it, check a digest, then run it."),
    ("DF04", ERROR, "RUN --security=insecure, --network=host, --mount=type=ssh, --mount=type=secret",
     "{path}:{line}: a build is given no key and no host access. Fix: remove the option."),
    ("DF05", ERROR, "ENV or ARG with a secret-looking name and a literal value",
     "{path}:{line}: {name} has a literal value. Fix: take it as a setting at start, not in the image."),
    ("DF21", WARNING, "A base image with no tag, or :latest",
     "{path}:{line}: the base image {image} has no version. Fix: pin a tag."),
    ("DF22", WARNING, "A base image not pinned by digest",
     "{path}:{line}: the base image {image} is not pinned by digest. Dependabot keeps name:tag@sha256:... current."),
    ("DF23", WARNING, "The final stage runs as root",
     "{path}: the final stage runs as root. Fix: add USER."),
    ("DF24", WARNING, "COPY --from=<an external image>",
     "{path}:{line}: copies from the image {image}. It is listed in the summary with the base images."),
])

_FRONTEND = re.compile(r"(?:docker\.io/)?docker/dockerfile(?::[\w.-]{1,128})?(?:@sha256:[0-9a-f]{64})?")
_DIRECTIVE = re.compile(r"#\s{0,8}([A-Za-z]{1,16})\s{0,8}=\s{0,8}(\S.{0,512})\Z")
# At the start of a word outside quotes, where the builder looks: `<<<`, `$((1<<X))`, `"a <<B"` and `\ <<B` open nothing. A quoted
# span and an escaped character with the rest of its word are matched too, to step over the `<<` they hold; the builder's lexer
# escapes with a backslash whatever the escape directive says
_HEREDOC = re.compile(r"(?<!\S)[0-9]{0,9}<<(-?)\s{0,4}([\"']?)([A-Za-z_][A-Za-z0-9_]{0,64})\2|\"(?:[^\"\\]|\\.?)*(?:\"|\Z)|'[^']*(?:'|\Z)"
                      r"|\\.[^\s\"'\\]*")
_SOURCE_URL = re.compile(r"(?:https?://|git@|git://|ssh://)|\.git(?:#|\Z)", re.I)
_ARG_USE = re.compile(r"\$(?:\{([A-Za-z_]\w{0,64})(?::?-([^}${]{0,256}))?\}|([A-Za-z_]\w{0,64}))", flags=re.ASCII)
_PAIR = re.compile(r"(?<!(?a:\w))([A-Za-z_](?a:\w{0,255}))=(\"[^\"]*\"|'[^']*'|\S+)")
_ROOT = ("root", "0")


class Instruction(NamedTuple):
    """One instruction of a Dockerfile: the line it starts on, its keyword in upper case, and everything after it (a continued
    line joined with a blank, a here-document's lines joined with line feeds)."""
    line: int
    keyword: str
    rest: str


DOCUMENTS = (".md", ".markdown", ".txt", ".json", ".yml", ".yaml", ".toml", ".png", ".svg")   # a file named after a Dockerfile that is not one


def is_dockerfile(path: str) -> bool:
    """Whether a file is a Dockerfile: `Dockerfile`, `Dockerfile.dev`, `app.Dockerfile`, in any case, unless it is a document."""
    name = basename(path).lower()
    if name.endswith(DOCUMENTS):
        return False
    return name.startswith("dockerfile") or name.endswith(".dockerfile")


DIRECTIVES = ("syntax", "escape", "check")


def _parser_directives(lines):
    directives = {}
    escape, at = "\\", 0
    while at < len(lines):
        stripped = lines[at].strip()
        directive = _DIRECTIVE.match(stripped) if stripped.startswith("#") else None
        if not directive or directive.group(1).lower() not in DIRECTIVES:
            break
        name, value = directive.group(1).lower(), directive.group(2).strip()
        at += 1
        if name in directives:
            continue
        directives[name] = (at, value)
        if name == "escape" and value in ("`", "\\"):
            escape = value
    return directives, escape, at


def _continued(lines, at, first, escape):
    parts = [first]
    while parts[-1].endswith(escape):
        parts[-1] = parts[-1][:-1].rstrip()
        while at < len(lines) and (not lines[at].strip() or lines[at].strip().startswith("#")):
            at += 1
        if at >= len(lines):
            break
        parts.append(lines[at].rstrip("\r").strip())
        at += 1
    return " ".join(part for part in parts if part), at


def _heredoc_body(lines, at, word, strip_tabs):
    body = []
    while at < len(lines):
        row = lines[at].rstrip("\r")
        at += 1
        if (row.lstrip("\t") if strip_tabs else row) == word:
            break
        body.append(row)
    return "\n".join(body), at


def _heredocs(lines, at, joined, rest):
    for marker in _HEREDOC.finditer(joined[:65536]):
        if marker.group(3) is None:   # a quoted span or an escape
            continue
        body, at = _heredoc_body(lines, at, marker.group(3), marker.group(1) == "-")
        rest += "\n" + body
    return rest, at


def instructions(text: str) -> Tuple[List[Instruction], Dict[str, Tuple[int, str]]]:
    """(instructions, directives) of a Dockerfile. Comments and empty lines are dropped; the parser directives at the very top
    (`# syntax=...`, `# escape=...`, `# check=...`) are returned as {name: (line, value)} and `escape` changes the continuation
    character. A here-document's text is part of the instruction that opens it. A line is continued while it ends with the
    escape character; comment lines and empty lines between two are skipped, as the builder does."""
    lines = text.split("\n")
    found: List[Instruction] = []
    directives, escape, at = _parser_directives(lines)
    while at < len(lines):
        stripped, number = lines[at].strip(), at + 1
        at += 1
        if not stripped or stripped.startswith("#"):
            continue
        joined, at = _continued(lines, at, stripped, escape)
        keyword, _, rest = joined.partition(" ")
        keyword, rest = keyword.upper(), rest.strip()
        if keyword in ("RUN", "COPY", "ADD", "ONBUILD"):
            rest, at = _heredocs(lines, at, joined, rest)
        found.append(Instruction(number, keyword, rest))
    return found, directives


def flags(rest: str) -> Tuple[List[Tuple[str, str]], str]:
    """The leading `--name[=value]` words of an instruction as [(name, value)] (a flag may be given twice), then the rest. The
    text is walked once, whatever the number of flags."""
    given: List[Tuple[str, str]] = []
    at = 0
    while rest.startswith("--", at):
        end = rest.find(" ", at)
        word = rest[at:end] if end != -1 else rest[at:]
        at = end + 1 if end != -1 else len(rest)
        while rest.startswith(" ", at):
            at += 1
        name, _, value = word[2:].partition("=")
        given.append((name.lower(), value))
    return given, rest[at:]


def _resolve(image: str, args: Dict[str, str]) -> Optional[str]:
    """A base image with the `ARG`s of the file put in, or None when one has no default."""
    if len(image) > 1024:
        return None
    missing = False

    def put(found):
        nonlocal missing
        name = found.group(1) or found.group(3)
        value = args.get(name)
        if value is None:
            value = found.group(2)
        if value is None:
            missing = True
            return found.group(0)
        return value

    out = _ARG_USE.sub(put, image)
    return None if missing or "$" in out else out


def _expanded(word: str, variables: Dict[str, str]) -> str:
    """A word of an instruction with the ARG and ENV of the file put in (`${BASE}/a.tgz`), or as it is when one has no value."""
    if "$" not in word:
        return word
    return _resolve(word, variables) or word


def _parts(image: str) -> Tuple[str, bool]:
    """(the tag of an image, whether it is pinned by digest)."""
    name = image.split("@", 1)[0]
    return name.rsplit("/", 1)[-1].partition(":")[2], "@" in image


def _user(rest: str) -> str:
    words = rest.split()
    return words[0].split(":", 1)[0] if words else ""


def _stage_base(rest, line, stages, users, args, add):
    words = flags(rest)[1].split()
    if not words:
        return False
    image = words[0]
    name = words[2].lower() if len(words) >= 3 and words[1].lower() == "as" else ""
    parent = stages.get(image.lower())
    resolved = _resolve(image, args) if "$" in image else image
    if parent is None and resolved not in (None, "scratch"):
        tag, digest = _parts(resolved)
        if not digest:
            code = "DF21" if not tag or tag == "latest" else "DF22"
            add(code, line, image=resolved)
    users.append(users[parent] if parent is not None else "")
    if name:
        stages[name] = len(users) - 1
    stages[str(len(users) - 1)] = len(users) - 1
    return True


def _check_add(rest, line, variables, add):
    given, tail = flags(rest)
    first = tail.split("\n", 1)[0]
    if "<<" in first or any(name == "checksum" for name, _ in given):
        return
    if any(_SOURCE_URL.search(_expanded(word, variables)) for word in first.split()[:-1]):
        add("DF02", line)


def _check_run(rest, line, add):
    given, body = flags(rest)
    if any((name == "security" and value == "insecure") or (name == "network" and value == "host")
           or (name == "mount" and re.search(r"(?:\A|,)type=(?:ssh|secret)(?:,|\Z)", value)) for name, value in given):
        add("DF04", line)
    if downloads_into_a_shell(body):
        add("DF03", line)


def _check_variables(keyword, rest, line, variables, add):
    pairs = _PAIR.findall(rest)
    if not pairs and keyword == "ENV" and len(rest.split(None, 1)) == 2:
        pairs = [tuple(rest.split(None, 1))]
    for name, value in pairs:
        literal = value.strip("'\"")
        variables[name] = _expanded(literal, variables)
        if literal and "$" not in value and names_a_secret(name):
            add("DF05", line, name=name)


def _check_copy(rest, line, stages, add):
    for key, value in flags(rest)[0]:
        if key == "from" and value and value.lower() not in stages:
            add("DF24", line, image=value)


def _keyword_of(item):
    if item.keyword == "ONBUILD":
        nested, _, inner = item.rest.partition(" ")
        return nested.upper(), inner.strip()
    return item.keyword, item.rest


def _check_stage_instruction(keyword, rest, line, stages, users, variables, add):
    if keyword == "ADD":
        _check_add(rest, line, variables, add)
    elif keyword == "RUN":
        _check_run(rest, line, add)
    elif keyword in ("ENV", "ARG"):
        _check_variables(keyword, rest, line, variables, add)
    elif keyword == "COPY":
        _check_copy(rest, line, stages, add)
    elif keyword == "USER" and users:
        users[-1] = _user(rest)


def check_text(path: str, text: str) -> List[Problem]:
    """DF01 to DF05 and DF21 to DF24 for the text of one Dockerfile."""
    found: List[Problem] = []
    count: Dict[str, int] = {}

    def add(code: str, line: int, **fields):
        if count.get(code, 0) < PER_FILE:
            count[code] = count.get(code, 0) + 1
            found.append(problem(RULES, code, path, line, **fields))

    parsed, directives = instructions(text)
    if "syntax" in directives and not _FRONTEND.fullmatch(directives["syntax"][1]):
        add("DF01", directives["syntax"][0])
    stages: Dict[str, int] = {}     # stages so far, by case-insensitive name or position
    users: List[str] = []           # the user set by each stage
    args: Dict[str, str] = {}       # base image arguments appear before the first FROM
    variables: Dict[str, str] = {}  # ARG and ENV values visible at the instruction that reads them
    last, started = 0, False
    for item in parsed:
        keyword, rest = _keyword_of(item)
        line = item.line
        if keyword == "ARG" and not started:
            args.update({name: value.strip("'\"") for name, value in _PAIR.findall(rest)})
        if keyword == "FROM":
            started = True
            if _stage_base(rest, line, stages, users, args, add):
                last = line
            continue
        _check_stage_instruction(keyword, rest, line, stages, users, variables, add)
    if users and users[-1] in ("", *_ROOT):
        found.append(problem(RULES, "DF23", path, last))
    return found


SNIFF = 4096   # the bytes of a file read to see whether it starts like a Dockerfile
_FIRST = re.compile(r"(FROM|ARG)[ \t]", re.I)
# Files that are never Dockerfiles, so that they are not read to see: images, fonts, documents, archives
NEVER = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".bmp", ".svg", ".pdf", ".woff", ".woff2", ".ttf", ".otf", ".eot", ".zip",
         ".gz", ".tgz", ".tar", ".md", ".markdown")


def looks_like_dockerfile(head: str) -> bool:
    """Whether the start of a text is the start of a Dockerfile: a parser directive (`# syntax=`, `# escape=`, `# check=`) or `FROM`
    as the first instruction, or `ARG` and a `FROM` after it. A comment or a blank line before it does not matter."""
    for line in head.split("\n", 80)[:80]:
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("#"):
            directive = _DIRECTIVE.match(stripped)
            if directive and directive.group(1).lower() in DIRECTIVES:
                return True
            continue
        if not _FIRST.match(stripped):
            return False
        return stripped[:4].upper() == "FROM" or bool(re.search(r"(?im)^[ \t]*FROM[ \t]", head))
    return False


def built_files(tree, ctx: Context) -> Set[str]:
    """The paths of the files the builds of the units name as their Dockerfile, from the Compose files as text (or the units the
    caller loaded): `build: {context: ., dockerfile: build.docker}` is `<folder>/build.docker`. A build from an address, a context
    that holds a variable with no default and a path that leaves the catalog name none."""
    rows = services_of_units(ctx.units) if ctx.units is not None else services_of_tree(tree)
    found: Set[str] = set()
    for row in rows:
        if not row.built or not row.context:
            continue
        where, name = known(row.context), known(row.dockerfile or "Dockerfile")
        if where is None or name is None or "://" in where or posixpath.isabs(where) or posixpath.isabs(name):
            continue
        joined = posixpath.normpath(posixpath.join(row.folder, where, name))
        if joined != ".." and not joined.startswith("../"):
            found.add(joined)
    return found


def _is_build_file(tree, path, named):
    if is_dockerfile(path) or path in named:
        return True
    if unit_of(path) is None or path.lower().endswith(NEVER):
        return False
    head = tree.read(path, SNIFF)
    return head is not None and looks_like_dockerfile(text_of(head))


def check(tree, ctx: Context) -> List[Problem]:
    """DF01 to DF24 over every Dockerfile of a tree: the files named like one, the files a build of the unit names, and the files
    of a unit that start like one."""
    entries = [each for each in tree.entries() if each.mode in REGULAR and each.size <= read_limit(each.path)]
    named = built_files(tree, ctx) if any(unit_of(each.path) is not None for each in entries) else set()
    found: List[Problem] = []
    for entry in entries:
        if not _is_build_file(tree, entry.path, named):
            continue
        data = tree.read(entry.path, read_limit(entry.path))
        if data is not None:
            found += check_text(entry.path, text_of(data))
    return found
