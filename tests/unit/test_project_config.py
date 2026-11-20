import subprocess
import tomllib
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]


def ignored_by_gitignore(path: str) -> bool:
    """Ask git whether .gitignore itself, rather than a local exclude, ignores the path."""
    result = subprocess.run(
        ["git", "check-ignore", "--no-index", "-v", path],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    # Output format: <source>:<line>:<pattern><TAB><path>. A "!" pattern means not ignored.
    if not result.stdout:
        return False
    source, _, pattern = result.stdout.split("\t")[0].split(":", 2)
    return source == ".gitignore" and not pattern.startswith("!")


@pytest.mark.parametrize(
    "path",
    [
        ".env",
        "secrets/gmail_credentials.json",
        "secrets/gmail_token.json",
        "secrets/anything.txt",
        "token.json",
        "credentials.json",
        "leadops.db",
        "data/leadops.db",
        "data/leadops.db-wal",
        "data/leadops.db-shm",
    ],
)
def test_gitignore_covers_secrets(path: str) -> None:
    assert ignored_by_gitignore(path)


@pytest.mark.parametrize("path", ["secrets/.gitkeep", ".env.example"])
def test_gitignore_keeps_project_files(path: str) -> None:
    assert not ignored_by_gitignore(path)


def test_integration_tests_are_excluded_by_default() -> None:
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    pytest_options = pyproject["tool"]["pytest"]["ini_options"]

    assert "-m 'not integration'" in pytest_options["addopts"]
    assert any(marker.startswith("integration:") for marker in pytest_options["markers"])


def test_business_profile_parses() -> None:
    profile = yaml.safe_load((ROOT / "config" / "business_profile.yaml").read_text("utf-8"))

    assert profile["name"]
    assert 3 <= len(profile["services"]) <= 5
    assert profile["service_area"]
    assert profile["reply_tone"]
