"""Extract descriptive prose while retaining its source line numbers for review."""

import re
from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from html import unescape
from pathlib import PurePosixPath

CLEANER_VERSION = 5

_SKIP_SECTION = re.compile(
    r"^(?:cit(?:ation|ing)|how to cite|references|licen[cs]e|authors?|contributors?|"
    r"acknowledg[e]?ments?|contacts?|funding|supported by|contribution guide|"
    r"цитирование|как цитировать|авторы|контакты|лицензия|благодарности)\b", re.I,
)
_CITATION = re.compile(r"^(?:please cite\b|if you use .*?\bcit(?:e|ations?)\b|to cite\b|для цитирования\b)", re.I)
_BOILERPLATE = re.compile(
    r"^(?:pip3? install\b|python -m pip\b|conda (?:install|create)\b|git clone\b|"
    r"npm (?:install|ci)\b|docker (?:build|run|pull)\b|sudo\b|\$ )", re.I,
)
_LINK = re.compile(r"\[([^\[\]]*)\]\([^()\n]*\)")
_FENCE = re.compile(r"^(\x60{3,}|~{3,})")
_NAV_TITLE = re.compile(r"^(?:table of contents|contents|on this page|оглавление|содержание)\s*:?$", re.I)
_ANCHOR_LINK = re.compile(r"\[[^\[\]]*\]\(\s*#[^\s)]*\s*\)")
_HTML_ANCHOR = re.compile(r"<a\b[^>]*\bhref\s*=\s*(['\"])#[^'\"]*\1[^>]*>.*?</a\s*>", re.I | re.S)
_HTML_VISUAL = re.compile(r"</?(?:img|picture|source)\b[^>]*>", re.I)
_HTML_HIDDEN_TAG = re.compile(r"<(/?)(script|style|nav)\b[^>]*>", re.I)
_BLANK_LINE = re.compile(r"\n[ \t]*\n")
_STACK_WORDS = {"python", "java", "javascript", "typescript", "rust", "ruby", "docker", "library",
                "package", "project", "framework", "repository", "библиотека", "проект"}


@dataclass(frozen=True)
class Fragment:
    source: str
    text: str
    line: int | None = None


def _blank(text: str) -> str:
    """Mask markup without changing offsets or one-based source line numbers."""
    return "".join(char if char in "\r\n" else " " for char in text)


def _balanced_end(text: str, start: int, opening: str, closing: str) -> tuple[int, bool]:
    """Bound malformed markup to its paragraph and avoid rescanning its interior."""
    depth, cursor = 1, start + 1
    limit = min(len(text), start + 16_384)
    while cursor < limit:
        char = text[cursor]
        if char == "\\":
            cursor += 2
            continue
        if char == "\n" and _BLANK_LINE.match(text, cursor):
            return cursor, False
        if char == opening:
            depth += 1
        elif char == closing:
            depth -= 1
            if not depth:
                return cursor + 1, True
        cursor += 1
    return limit, False


def _image_suffix(text: str, start: int) -> tuple[int, int]:
    cursor = start
    while cursor < len(text) and text[cursor] in " \t":
        cursor += 1
    if cursor < len(text) and text[cursor] in "([":
        opening = text[cursor]
        end, closed = _balanced_end(text, cursor, opening, ")" if opening == "(" else "]")
        return (end if closed else start), end
    return start, cursor


def _without_images(text: str) -> str:
    """Remove inline, reference and linked Markdown images, including wrapped alt text."""
    chunks = []
    cursor = saved = 0
    while (start := text.find("![", cursor)) >= 0:
        end, closed = _balanced_end(text, start + 1, "[", "]")
        if not closed:
            cursor = end
            continue
        end, scanned = _image_suffix(text, end)
        if start and text[start - 1] == "[" and end < len(text) and text[end] == "]":
            start -= 1
            end, scanned = _image_suffix(text, end + 1)
        chunks.extend((text[saved:start], _blank(text[start:end])))
        cursor, saved = max(end, scanned), end
    chunks.append(text[saved:])
    return "".join(chunks)


def _navigation_only(text: str, *, any_link: bool = False) -> bool:
    remainder = (_LINK if any_link else _ANCHOR_LINK).sub("", text)
    remainder = _HTML_ANCHOR.sub("", remainder)
    if any_link:
        remainder = re.sub(r"`[^`<>]+\s*<[^>]+>`_{1,2}", "", remainder)
        remainder = re.sub(r"\[[^\[\]\n]+\]\[[^\]\n]*\]", "", remainder)
    remainder = re.sub(r"<[^>]*>", "", remainder)
    remainder = re.sub(r"(?m)^\s*(?:[-+*]|\d+[.)])\s+", "", remainder)
    return not remainder.strip(" \t\r\n|·•,*_>+-")


def _mask_navigation_links(text: str, pattern: re.Pattern) -> str:
    newlines = [match.start() for match in re.finditer("\n", text)]
    cache = {}

    def replace(match: re.Match) -> str:
        first = bisect_right(newlines, match.start() - 1)
        last = bisect_left(newlines, match.end())
        start = newlines[first - 1] + 1 if first else 0
        end = newlines[last] if last < len(newlines) else len(text)
        key = (start, end)
        if key not in cache:
            cache[key] = end - start <= 16_384 and _navigation_only(text[start:end])
        return _blank(match[0]) if cache[key] else match[0]

    return pattern.sub(replace, text)


def _without_navigation(text: str) -> str:
    """Discard anchor-only navigation while retaining links inside descriptive sentences."""
    for pattern in (_ANCHOR_LINK, _HTML_ANCHOR):
        text = _mask_navigation_links(text, pattern)
    return text


def _without_visual_markup(text: str) -> str:
    chunks = []
    saved = start = depth = 0
    hidden = ""
    for match in _HTML_HIDDEN_TAG.finditer(text):
        closing, tag = match[1], match[2].lower()
        if not hidden and not closing:
            hidden, start, depth = tag, match.start(), 1
        elif tag == hidden:
            if closing:
                depth -= 1
                if not depth:
                    chunks.extend((text[saved:start], _blank(text[start:match.end()])))
                    saved, hidden = match.end(), ""
            elif tag == "nav":
                depth += 1
    chunks.append(text[saved:])
    text = "".join(chunks)
    text = _HTML_VISUAL.sub(lambda match: _blank(match[0]), text)
    return _without_images(text)


def _mask_inline_markup(line: str, comment: bool) -> tuple[str, bool]:
    """Only interpret comments outside matched code spans, and vice versa."""
    stripped = line.strip()
    if not comment and "<" not in line and "![" not in line and not stripped.startswith("```"):
        return line, False
    # Pair equal-length backtick runs without rescanning the rest of a malformed line.
    previous, ends = {}, {}
    for run in re.finditer(r"`+", line):
        size = len(run[0])
        if size in previous:
            ends[previous[size]] = run.end()
        previous[size] = run.start()

    chunks = []
    start = 0
    for token in re.finditer(r"`+|<!--|-->", line):
        if token.start() < start:
            continue
        if comment:
            if token[0] == "-->":
                chunks.append(_blank(line[start:token.end()]))
                start, comment = token.end(), False
        elif token[0] == "<!--":
            chunks.append(line[start:token.start()])
            start, comment = token.start(), True
        elif token.start() in ends:
            end = ends[token.start()]
            span = line[token.start():end]
            chunks.append(line[start:token.start()])
            standalone = len(token[0]) >= 3 and stripped == span
            if standalone or "<!--" in span or _HTML_HIDDEN_TAG.search(span) or _HTML_VISUAL.search(span) or "![" in span:
                span = _blank(span)
            chunks.append(span)
            start = end
    chunks.append(_blank(line[start:]) if comment else line[start:])
    return "".join(chunks), comment


def _without_code_and_comments(text: str, *, adoc: bool, rst: bool) -> str:
    """Mask comments and delimited examples without interpreting markup inside either."""
    lines = []
    fence = ""
    comment = False
    directive = False
    for original in text.splitlines(keepends=True):
        line = original.strip()
        if fence:
            lines.append(_blank(original))
            if line == fence or (fence[0] in "\x60~" and len(line) >= len(fence)
                                 and set(line) == {fence[0]}):
                fence = ""
            continue
        if directive and (not line or original[:1].isspace()):
            lines.append(_blank(original))
            continue
        directive = False
        masked, comment = _mask_inline_markup(original, comment)
        line = masked.strip()
        if ((match := _FENCE.match(line)) and not (rst and line.startswith("~"))
                and not (line.startswith("`") and "`" in line[match.end():])):
            fence = match[1]
            comment = False
            lines.append(_blank(original))
        elif adoc and line in {"----", "....", "++++", "////"}:
            fence = line
            comment = False
            lines.append(_blank(original))
        elif rst and line.startswith(".. "):
            directive = True
            comment = False
            lines.append(_blank(original))
        else:
            lines.append(masked)
    return "".join(lines)


def _prose(line: str) -> str:
    line = _without_visual_markup(line)
    line = re.sub(r"\x60([^<\x60]+?)\s*<[^>]+>\x60_{1,2}", r"\1", line)
    line = re.sub(r"<[^<>\n]*>", " ", line)
    line = _LINK.sub(r"\1", line)
    line = re.sub(r"https?://\S+", "", line)
    if "@" in line:
        line = re.sub(r"[\w.+-]+@[\w.-]+\.[a-zA-Z]{2,}", "", line)
    line = line.replace("**", "").replace("\x60", "")
    return " ".join(unescape(line).strip(" \t-+*#|\x60").split())


def _meaningful(text: str) -> bool:
    words = re.findall(r"[^\W\d_]+", text.casefold())
    return len(words) >= 2 and not _STACK_WORDS.issuperset(words)


def fragments(path: str, text: str) -> list[Fragment]:
    suffix = PurePosixPath(path).suffix.lower()
    rst = suffix in {".rst", ".rest"}
    adoc = suffix in {".adoc", ".asciidoc", ".asc"}
    text = _without_code_and_comments(text.lstrip("\ufeff"), adoc=adoc, rst=rst)
    lines = _without_navigation(_without_visual_markup(text)).splitlines()
    kept = []
    skip_level = 0
    underline = -1
    bib_depth = 0
    citation_paragraph = False
    rst_levels: dict[str, int] = {}
    navigation = False
    for i, original in enumerate(lines):
        line = original.strip()
        if not line:
            citation_paragraph = False
            continue
        if i == underline:
            continue
        if len(line) > 16_384:
            # Embedded images and minified assets can occupy an entire README line.
            continue
        if rst:
            line = re.sub(r"\|[\w.-]+\|", "", line)
        if adoc:
            if (line.startswith(("//", "ifdef::", "ifndef::", "endif::", "include::"))
                    or (i == 1 and lines[0].startswith("= ") and re.search(r"<[^>]+>", line))):
                continue
            line = re.sub(r"\{[\w-]+\}\[([^]]*)\]", r"\1", line)
        if bib_depth or re.match(r"^@\w+\s*\{", line):
            bib_depth = max(0, bib_depth + line.count("{") - line.count("}"))
            citation_paragraph = False
            continue
        heading = re.match(r"^(#{1,6}|={1,6})\s+(.+)", line)
        level, title = (len(heading[1]), heading[2]) if heading else (0, "")
        if not level and i + 1 < len(lines):
            marker = lines[i + 1].strip()
            if re.fullmatch(r"([=\-~^\"*])\1{2,}", marker) and not adoc:
                level = rst_levels.setdefault(marker[0], len(rst_levels) + 1) if rst else (1 if marker[0] == "=" else 2)
                title, underline = line, i + 1
        if level:
            citation_paragraph = False
            navigation = bool(_NAV_TITLE.fullmatch(_prose(title)))
            if not skip_level or level <= skip_level:
                skip_level = level if _SKIP_SECTION.match(title) else 0
            continue
        if _CITATION.match(line.lstrip("-* ")):
            citation_paragraph = True
        if skip_level or citation_paragraph or _BOILERPLATE.match(line.lstrip("-* ")):
            continue
        if (re.match(r"^\[[^]]+\]:", line) or line.startswith(("image:", ":alt:", ":target:"))
                or adoc and (line.startswith(":") or re.fullmatch(r"\[[^]]+\]", line))):
            continue
        prose = _prose(line)
        if _NAV_TITLE.fullmatch(prose):
            navigation = True
            continue
        if navigation:
            if not prose or _navigation_only(line, any_link=True):
                continue
            navigation = False
        if _meaningful(prose):
            kept.append(Fragment("readme", prose, i + 1))
    return kept


def prepare_document(description: str, path: str, body: bytes) -> tuple[list[Fragment], str | None]:
    """A short description can stand alone when the source file is absent or unusable."""
    parts = []
    description = _prose(description)
    if _meaningful(description):
        parts.append(Fragment("description", description))
    try:
        readme = body.decode("utf-8-sig")
        if "\0" in readme:
            return parts, "binary_readme"
    except UnicodeDecodeError:
        return parts, "non_utf8_readme"
    parts.extend(fragments(path, readme))
    return parts, None
