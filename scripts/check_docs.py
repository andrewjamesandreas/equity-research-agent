#!/usr/bin/env python3
"""Validate local Markdown references and documented Just recipes without mutation.

Only Git-discovered Markdown is read. External destinations are never fetched.
"""

import argparse
import html
import os
import re
import shlex
import subprocess
import sys
from collections.abc import Collection, Iterable
from dataclasses import dataclass
from pathlib import Path
import unicodedata
from urllib.parse import unquote, urlsplit


INLINE_CODE = re.compile(r"(?<!`)(`+)(?!`)(.+?)(?<!`)\1(?!`)", re.DOTALL)
DESTINATION = r"(?:<[^>\n]*>|(?:\\.|[^\s()<>]|\([^()\n]*\))+)(?:\s+(?:\"[^\"]*\"|'[^']*'|\([^)]*\)))?"
LINK = re.compile(r"!?\[([^\]\n]*)\]\(\s*(" + DESTINATION + r")\s*\)")
JUST_COMMAND_OPTIONS = frozenset(
    {
        "--list",
        "-l",
        "--summary",
        "--help",
        "-h",
        "--version",
        "-V",
        "--dump",
        "--evaluate",
        "--variables",
        "--groups",
        "--completions",
        "--init",
        "--fmt",
        "--edit",
        "-e",
        "--choose",
        "--command",
        "-c",
        "--man",
        "--changelog",
    }
)
JUST_FLAGS = frozenset(
    {
        "--quiet",
        "-q",
        "--verbose",
        "-v",
        "--dry-run",
        "-n",
        "--no-dotenv",
        "--no-deps",
        "--yes",
        "--unstable",
        "--unsorted",
        "-u",
        "--one",
        "--time",
        "--explain",
        "--highlight",
        "--no-highlight",
        "--check",
        "--allow-missing",
        "--show",
        "-s",
        "--usage",
    }
)
JUST_VALUE_OPTIONS = frozenset(
    {
        "--color",
        "--shell",
        "--shell-arg",
        "--jobs",
        "--group",
        "--list-heading",
        "--list-prefix",
        "--chooser",
        "--tempdir",
        "--timestamp-format",
    }
)


@dataclass(frozen=True)
class CheckResult:
    """Report the scanned document count and ordered source diagnostics."""

    documents: int
    errors: tuple[str, ...]


def discover_markdown(root: Path) -> tuple[Path, ...]:
    """List tracked and non-ignored untracked Markdown, relative to root."""
    # A caller's Git hook may select another index or checkout despite cwd.
    environment = {
        name: value for name, value in os.environ.items() if not name.startswith("GIT_")
    }
    result = subprocess.run(
        [
            "git",
            "ls-files",
            "--cached",
            "--others",
            "--exclude-standard",
            "-z",
            "--",
            "*.md",
        ],
        cwd=root,
        env=environment,
        capture_output=True,
        check=True,
    )
    return tuple(
        sorted({Path(path.decode()) for path in result.stdout.split(b"\0") if path})
    )


def _blank(text: str) -> str:
    """Preserve source offsets while hiding code or comments."""
    return re.sub(r"[^\n]", " ", text)


def _markdown_regions(text: str) -> tuple[str, list[tuple[int, str]]]:
    """Separate prose and shell examples, retaining original source offsets."""
    text = re.sub(r"<!--[\s\S]*?-->", lambda match: _blank(match[0]), text)
    prose: list[str] = []
    commands: list[tuple[int, str]] = []
    fence = ""
    shell = False
    offset = 0
    for line in text.splitlines(keepends=True):
        marker = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", line)
        if not fence and marker:
            fence = marker[1]
            shell = marker[2].strip().lower() in {
                "",
                "sh",
                "shell",
                "bash",
                "zsh",
                "console",
            }
            prose.append(_blank(line))
        elif fence:
            if (
                marker
                and marker[1][0] == fence[0]
                and len(marker[1]) >= len(fence)
                and not marker[2].strip()
            ):
                fence = ""
            elif shell:
                if commands and commands[-1][0] + len(commands[-1][1]) == offset:
                    start, previous = commands[-1]
                    commands[-1] = (start, previous + line)
                else:
                    commands.append((offset, line))
            prose.append(_blank(line))
        else:
            prose.append(line)
        offset += len(line)
    visible = "".join(prose)
    commands.extend(
        (match.start(2), match[2]) for match in INLINE_CODE.finditer(visible)
    )
    return visible, commands


def _destination(value: str) -> str:
    """Remove a link title and decode Markdown escapes and HTML entities."""
    value = value.strip()
    if value.startswith("<"):
        value = value[1 : value.index(">")]
    else:
        value = re.split(r"\s", value, maxsplit=1)[0]
    return html.unescape(
        re.sub(r"\\([!\"#$%&'()*+,\-./:;<=>?@\[\]\\^_`{|}~])", r"\1", value)
    )


def _links(text: str) -> Iterable[tuple[int, str]]:
    """Read inline/image and defined full, collapsed, and shortcut references."""
    visible = INLINE_CODE.sub(lambda match: _blank(match[0]), text)
    definitions: dict[str, str] = {}
    for match in re.finditer(
        r"^ {0,3}\[([^\]]+)\]:\s*(" + DESTINATION + r")\s*$", visible, re.MULTILINE
    ):
        definitions[" ".join(match[1].split()).casefold()] = _destination(match[2])
    for match in LINK.finditer(visible):
        yield match.start(), _destination(match[2])
    visible = LINK.sub(lambda match: _blank(match[0]), visible)
    visible = re.sub(
        r"^ {0,3}\[[^\]]+\]:.*$",
        lambda match: _blank(match[0]),
        visible,
        flags=re.MULTILINE,
    )
    for match in re.finditer(r"!?\[([^\]\n]+)\](?:\[([^\]\n]*)\])?", visible):
        label = match[2] or match[1]
        destination = definitions.get(" ".join(label.split()).casefold())
        if destination is not None:
            yield match.start(), destination


def _anchors(text: str) -> set[str]:
    """Collect explicit IDs and GitHub heading IDs, including repeated headings."""
    visible = INLINE_CODE.sub(lambda match: _blank(match[0]), text)
    anchors = {
        html.unescape(anchor)
        for anchor in re.findall(r"<[^>]+\bid=[\"\']([^\"\']+)[\"\']", visible)
    }
    heading_ids: set[str] = set()
    headings = re.finditer(
        r"^ {0,3}(?:#{1,6}[ \t]+(.+?)(?:[ \t]+#+)?[ \t]*$|([^\n]+)\n {0,3}(?:=+|-+)[ \t]*$)",
        text,
        re.MULTILINE,
    )
    for match in headings:
        heading = match[1] or match[2]
        heading = LINK.sub(lambda link: link[1], heading)
        heading = html.unescape(re.sub(r"<[^>]*>", "", heading)).lower()
        slug = "".join(
            character
            for character in heading
            if character in "_- " or unicodedata.category(character)[0] not in "PS"
        ).replace(" ", "-")
        candidate = slug
        suffix = 0
        while candidate in heading_ids:
            suffix += 1
            candidate = f"{slug}-{suffix}"
        heading_ids.add(candidate)
    return anchors | heading_ids


def _just_problem(arguments: list[str], recipes: Collection[str]) -> str | None:
    """Check the first recipe after supported Just options and variable overrides."""
    index = 0
    while index < len(arguments):
        token = arguments[index]
        option, _, value = token.partition("=")
        if option in JUST_COMMAND_OPTIONS:
            return None
        if token == "--":
            index += 1
            break
        if option == "--set":
            index += 3
        elif option in JUST_VALUE_OPTIONS:
            index += 1 if value else 2
        elif token in JUST_FLAGS or re.fullmatch(r"-v+", token):
            index += 1
        elif token.startswith("-"):
            return (
                f"unsupported Just option {token!r}; use a supported literal invocation"
            )
        elif "=" in token:
            index += 1
        else:
            break
    if index < len(arguments) and arguments[index] not in recipes:
        return f"unknown Just recipe {arguments[index]!r}"
    return None


def _recipe_errors(example: str, recipes: Collection[str]) -> Iterable[tuple[int, str]]:
    """Inspect shell tokens without executing commands or expanding substitutions."""
    offset = 0
    start = 0
    logical_line = ""
    for line in example.splitlines(keepends=True):
        if not logical_line:
            start = offset
        offset += len(line)
        if line.endswith("\\\n"):
            logical_line += line[:-2] + " "
            continue
        logical_line += line
        lexer = shlex.shlex(logical_line, posix=True, punctuation_chars=";&|()")
        lexer.whitespace_split = True
        try:
            tokens = list(lexer)
        except ValueError as exc:
            if re.search(r"\bjust\b", logical_line):
                yield start, f"unsupported Just shell example: {exc}"
            logical_line = ""
            continue
        command_start = True
        for index, token in enumerate(tokens):
            if token in {";", "&&", "||", "|", "(", ")", "do", "then"}:
                command_start = True
                continue
            if not command_start:
                continue
            if token in {"$", "sudo", "env"} or re.match(r"^[A-Za-z_]\w*=", token):
                continue
            command_start = False
            if token != "just":
                continue
            end = index + 1
            while end < len(tokens) and tokens[end] not in {";", "&&", "||", "|", ")"}:
                end += 1
            problem = _just_problem(tokens[index + 1 : end], recipes)
            if problem:
                yield start, problem
        logical_line = ""


def check_documents(
    root: Path, *, markdown_paths: Iterable[Path], recipes: Collection[str]
) -> CheckResult:
    """Check a temporary tree or checkout using a controlled recipe list.

    Args:
        root: Directory containing the documents.
        markdown_paths: Document paths relative to root.
        recipes: Names from a read-only Just listing.

    Returns:
        Document count and deterministic path:line diagnostics.
    """
    root = root.resolve()
    paths = sorted(set(markdown_paths))
    errors: list[str] = []
    texts: dict[Path, str] = {}
    for path in paths:
        source = root / path
        if source.is_symlink() or source.resolve() != source:
            errors.append(f"{path}:1: refusing to read symlinked Markdown")
            continue
        if not source.is_relative_to(root) or source.suffix != ".md":
            errors.append(f"{path}:1: source must be Markdown inside the checkout")
            continue
        try:
            texts[path] = source.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            errors.append(f"{path}:1: cannot read Markdown: {exc}")
    regions = {path: _markdown_regions(text) for path, text in texts.items()}
    anchors = {(root / path).resolve(): _anchors(regions[path][0]) for path in texts}
    for path, text in texts.items():
        for offset, destination in sorted(_links(regions[path][0])):
            # External destinations are out of scope, including URL syntax validation.
            if re.match(
                r"^[A-Za-z][A-Za-z0-9+.-]*:", destination
            ) or destination.startswith("//"):
                continue
            url = urlsplit(destination)
            decoded_path = unquote(url.path)
            if decoded_path.startswith("/"):
                target = root / decoded_path.lstrip("/")
            else:
                target = (
                    root / path.parent / decoded_path if decoded_path else root / path
                )
            target = target.resolve()
            line = text.count("\n", 0, offset) + 1
            if not target.is_relative_to(root):
                errors.append(
                    f"{path}:{line}: local target is outside checkout: {destination!r}"
                )
            elif not target.exists():
                errors.append(f"{path}:{line}: missing target {destination!r}")
            elif url.fragment and target.suffix.lower() == ".md":
                fragment = unquote(url.fragment)
                if target not in anchors:
                    errors.append(
                        f"{path}:{line}: fragment target is outside checked Markdown: {destination!r}"
                    )
                elif fragment not in anchors[target]:
                    errors.append(
                        f"{path}:{line}: missing anchor {fragment!r} in {destination!r}"
                    )
        for start, example in regions[path][1]:
            for offset, problem in _recipe_errors(example, recipes):
                line = text.count("\n", 0, start + offset) + 1
                errors.append(f"{path}:{line}: {problem}")
    return CheckResult(len(paths), tuple(errors))


def main() -> int:
    """Print checkout diagnostics and return a failing status for unresolved references."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--root", type=Path, default=Path(__file__).resolve().parents[1]
    )
    root = parser.parse_args().root.resolve()
    try:
        listing = subprocess.run(
            ["just", "--no-dotenv", "--summary"],
            cwd=root,
            capture_output=True,
            text=True,
            check=True,
        )
        result = check_documents(
            root, markdown_paths=discover_markdown(root), recipes=listing.stdout.split()
        )
    except (OSError, UnicodeError, subprocess.CalledProcessError) as exc:
        print(f"docs-check: {exc}", file=sys.stderr)
        return 2
    if result.errors:
        print("\n".join(result.errors), file=sys.stderr)
        return 1
    print(
        f"Checked {result.documents} Markdown files; documentation references and recipes passed."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
