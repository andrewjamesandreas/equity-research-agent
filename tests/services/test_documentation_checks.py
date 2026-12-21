"""Check Markdown contracts directly and retain real CLI/Git boundary coverage."""

from collections.abc import Iterator
import subprocess
import sys
import importlib.util
import os
from pathlib import Path
from types import ModuleType

import pytest


CHECKER = Path(__file__).resolve().parents[2] / "scripts" / "check_docs.py"


@pytest.fixture(scope="module")
def checker() -> Iterator[ModuleType]:
    """Load the production checker once without importing app configuration."""
    spec = importlib.util.spec_from_file_location("documentation_checker", CHECKER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # Dataclass annotations resolve through the module registry during loading.
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
        yield module
    finally:
        del sys.modules[spec.name]


@pytest.fixture
def markdown_tree(tmp_path: Path) -> Path:
    """Supply real documents and a recipe that must never execute."""
    (tmp_path / "Justfile").write_text(
        "safe *args:\n    touch COMMAND_WAS_EXECUTED\n", encoding="utf-8"
    )
    return tmp_path


@pytest.fixture
def docs_tree(markdown_tree: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Create a disposable Git checkout only for discovery and CLI contracts."""
    # Git hooks export repository-local variables, including the real index path.
    for name in tuple(os.environ):
        if name.startswith("GIT_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    subprocess.run(["git", "init", "--quiet", str(markdown_tree)], check=True)
    # Discovery clears GIT_* variables; pin its exclude file in repository config.
    subprocess.run(
        ["git", "config", "core.excludesFile", os.devnull],
        cwd=markdown_tree,
        check=True,
    )
    return markdown_tree


def run_checker(root: Path) -> subprocess.CompletedProcess[str]:
    """Run the production CLI without importing application configuration."""
    return subprocess.run(
        [sys.executable, str(CHECKER), "--root", str(root)],
        capture_output=True,
        text=True,
        check=False,
    )


def test_valid_local_reference_passes(docs_tree: Path) -> None:
    (docs_tree / "README.md").write_text("[guide](guide.md)\n", encoding="utf-8")
    (docs_tree / "guide.md").write_text("# Guide\n", encoding="utf-8")

    result = run_checker(docs_tree)

    assert result.returncode == 0, result.stderr
    assert "2 Markdown files" in result.stdout


def test_explicit_root_ignores_an_inherited_foreign_index(
    docs_tree: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    foreign = tmp_path_factory.mktemp("foreign-checkout")
    subprocess.run(["git", "init", "--quiet", str(foreign)], check=True)
    (foreign / "foreign.md").write_text("# Foreign\n", encoding="utf-8")
    subprocess.run(["git", "add", "foreign.md"], cwd=foreign, check=True)
    (docs_tree / "README.md").write_text("# Start\n", encoding="utf-8")
    monkeypatch.setenv("GIT_INDEX_FILE", str(foreign / ".git" / "index"))

    result = run_checker(docs_tree)

    assert result.returncode == 0, result.stderr
    assert "1 Markdown files" in result.stdout


@pytest.mark.parametrize(
    ("link", "diagnostic"),
    [
        ("[missing](gone.md)", "missing target 'gone.md'"),
        ("![image](gone.png)", "missing target 'gone.png'"),
        ("[section](guide.md#absent)", "missing anchor 'absent'"),
        ("[section](#absent)", "missing anchor 'absent'"),
    ],
)
def test_unresolved_references_report_source_location(
    markdown_tree: Path, checker: ModuleType, link: str, diagnostic: str
) -> None:
    (markdown_tree / "README.md").write_text(f"# Start\n\n{link}\n", encoding="utf-8")
    (markdown_tree / "guide.md").write_text("# Guide\n", encoding="utf-8")

    result = checker.check_documents(
        markdown_tree,
        markdown_paths=[Path("README.md"), Path("guide.md")],
        recipes={"safe"},
    )

    assert result.errors
    assert f"README.md:3: {diagnostic}" in "\n".join(result.errors)


def test_literal_html_anchor_examples_do_not_create_anchors(
    markdown_tree: Path, checker: ModuleType
) -> None:
    (markdown_tree / "README.md").write_text(
        '`<a id="absent"></a>`\n[section](#absent)\n', encoding="utf-8"
    )

    result = checker.check_documents(
        markdown_tree, markdown_paths=[Path("README.md")], recipes={"safe"}
    )

    assert result.errors
    assert "README.md:2: missing anchor 'absent'" in "\n".join(result.errors)


def test_malformed_external_urls_do_not_stop_local_checks(
    markdown_tree: Path, checker: ModuleType
) -> None:
    (markdown_tree / "README.md").write_text(
        "[external](https://[broken])\n[missing](gone.md)\n", encoding="utf-8"
    )

    result = checker.check_documents(
        markdown_tree, markdown_paths=[Path("README.md")], recipes={"safe"}
    )

    assert result.errors
    assert list(result.errors) == ["README.md:2: missing target 'gone.md'"]


@pytest.mark.parametrize(
    "reference",
    [
        "[section](guide%20name.md#same-1)",
        '[section](<guide name.md#explicit> "title")',
        "[section](guide%20name.md#caf%C3%A9--code)",
        "[section](guide%20name.md#underlined)",
        "[section](guide%20name.md#linked-heading)",
        "[section](#start)",
        "[external](https://invalid.example/no-file#missing)",
        "[external](mailto:nobody@invalid.example)",
        "[external](//invalid.example/no-file)",
        '[reference][guide]\n\n[guide]: guide%20name.md#same-1 "Title"',
        "![image](image%20%281%29.png)",
        "![image](image(1).png)",
        "[section](/guide%20name.md#same-1)",
    ],
)
def test_supported_destinations_and_anchors_pass(
    markdown_tree: Path, checker: ModuleType, reference: str
) -> None:
    (markdown_tree / "README.md").write_text(
        f"# Start\n{reference}\n", encoding="utf-8"
    )
    (markdown_tree / "guide name.md").write_text(
        '# Same\n## Same\n<a id="explicit"></a>\n'
        "## Café & `code`\nUnderlined\n---\n## [Linked](#same) heading\n",
        encoding="utf-8",
    )
    (markdown_tree / "image (1).png").touch()
    (markdown_tree / "image(1).png").touch()

    result = checker.check_documents(
        markdown_tree,
        markdown_paths=[Path("README.md"), Path("guide name.md")],
        recipes={"safe"},
    )

    assert not result.errors


def test_markdown_examples_do_not_create_links_or_heading_anchors(
    markdown_tree: Path,
    checker: ModuleType,
) -> None:
    (markdown_tree / "README.md").write_text(
        "# Start\n```markdown\n# Fake\n[example](gone.md)\n```\n"
        "`[example](gone.md)`\n[section](#fake)\n",
        encoding="utf-8",
    )

    result = checker.check_documents(
        markdown_tree, markdown_paths=[Path("README.md")], recipes={"safe"}
    )

    assert result.errors
    assert list(result.errors) == ["README.md:7: missing anchor 'fake' in '#fake'"]


@pytest.mark.parametrize(
    ("example", "unknown"),
    [
        ("`just safe first --flag second`", False),
        ("`just --list` and `just --summary` and `just --help`", False),
        ("```bash\n  just safe \\\n    --flag argument\n```", False),
        ("```sh\njust \\\n  safe argument\n```", False),
        ("```console\n$ just --quiet safe\n```", False),
        ("`just --set name value safe argument`", False),
        ("`just --color always safe`", False),
        ("`just absent argument`", True),
        ("```bash\njust safe && just absent\n```", True),
        ("```sh\njust \\\n  absent\n```", True),
        ("```python\ntext = 'just absent'\n```", False),
        ("```bash\necho 'just absent'\n# just absent\n```", False),
        ("```sh\njust safe\njust absent\n```", True),
        ("```bash\nSETTING=value just absent\n```", True),
    ],
)
def test_documented_recipes_are_checked_without_execution(
    markdown_tree: Path, checker: ModuleType, example: str, unknown: bool
) -> None:
    (markdown_tree / "README.md").write_text(f"# Start\n{example}\n", encoding="utf-8")

    result = checker.check_documents(
        markdown_tree, markdown_paths=[Path("README.md")], recipes={"safe"}
    )

    assert bool(result.errors) is unknown
    if unknown:
        assert "README.md:" in "\n".join(result.errors)
        assert "unknown Just recipe 'absent'" in "\n".join(result.errors)
    assert not (markdown_tree / "COMMAND_WAS_EXECUTED").exists()


def test_unstaged_guides_are_discovered_and_ignored_outputs_are_excluded(
    docs_tree: Path,
) -> None:
    (docs_tree / ".gitignore").write_text(
        ".scratch/\n.venv/\nreports/\n", encoding="utf-8"
    )
    (docs_tree / "README.md").write_text("# Start\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=docs_tree, check=True)
    (docs_tree / "new-guide.md").write_text("[missing](gone.md)\n", encoding="utf-8")
    (docs_tree / ".scratch").mkdir()
    (docs_tree / ".scratch" / "ticket.md").write_text(
        "[missing](gone.md)", encoding="utf-8"
    )

    result = run_checker(docs_tree)

    assert result.returncode == 1
    assert result.stderr.splitlines() == ["new-guide.md:1: missing target 'gone.md'"]


@pytest.mark.parametrize(
    "reference", ["[link][target]", "[target][]", "[target]", "![target]"]
)
def test_reference_links_do_not_silently_skip_missing_targets(
    markdown_tree: Path, checker: ModuleType, reference: str
) -> None:
    (markdown_tree / "README.md").write_text(
        f"{reference}\n\n[target]: gone.md\n", encoding="utf-8"
    )

    result = checker.check_documents(
        markdown_tree, markdown_paths=[Path("README.md")], recipes={"safe"}
    )

    assert result.errors
    assert "README.md:1: missing target 'gone.md'" in "\n".join(result.errors)


def test_callable_checks_a_tree_with_a_controlled_recipe_list(
    tmp_path: Path, checker: ModuleType
) -> None:
    (tmp_path / "README.md").write_text("`just absent`\n", encoding="utf-8")
    result = checker.check_documents(
        tmp_path,
        markdown_paths=[Path("README.md"), Path("README.md")],
        recipes={"safe"},
    )

    assert result.documents == 1
    assert result.errors == ("README.md:1: unknown Just recipe 'absent'",)


def test_cli_reports_unknown_recipe_without_execution(docs_tree: Path) -> None:
    (docs_tree / "README.md").write_text(
        "`just safe && just absent`\n", encoding="utf-8"
    )

    result = run_checker(docs_tree)

    assert result.returncode == 1
    assert result.stderr.splitlines() == ["README.md:1: unknown Just recipe 'absent'"]
    assert not (docs_tree / "COMMAND_WAS_EXECUTED").exists()


def test_symlinked_markdown_is_not_read(docs_tree: Path) -> None:
    private_file = docs_tree / "private-file.txt"
    private_file.write_text("[private](PRIVATE_CONTENT)\n", encoding="utf-8")
    (docs_tree / "README.md").symlink_to(private_file)

    result = run_checker(docs_tree)

    assert result.returncode == 1
    assert "README.md:1: refusing to read symlinked Markdown" in result.stderr
    assert "PRIVATE_CONTENT" not in result.stderr


def test_ignored_markdown_fragment_is_reported_without_reading_it(
    docs_tree: Path,
) -> None:
    (docs_tree / ".gitignore").write_text("private.md\n", encoding="utf-8")
    (docs_tree / "private.md").write_text("# Private\n", encoding="utf-8")
    (docs_tree / "README.md").write_text(
        "[private](private.md#private)\n", encoding="utf-8"
    )

    result = run_checker(docs_tree)

    assert result.returncode == 1
    assert "README.md:1: fragment target is outside checked Markdown" in result.stderr


def test_listing_does_not_evaluate_justfile_substitutions(docs_tree: Path) -> None:
    (docs_tree / "Justfile").write_text(
        "unused := `touch SUBSTITUTION_WAS_EXECUTED`\nsafe:\n    touch COMMAND_WAS_EXECUTED\n",
        encoding="utf-8",
    )
    (docs_tree / "README.md").write_text("`just safe`\n", encoding="utf-8")

    result = run_checker(docs_tree)

    assert result.returncode == 0, result.stderr
    assert not (docs_tree / "SUBSTITUTION_WAS_EXECUTED").exists()
    assert not (docs_tree / "COMMAND_WAS_EXECUTED").exists()
