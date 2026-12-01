from pathlib import Path

import pytest

from ocr_tool import __version__


def test_version_is_a_three_part_number():
    parts = __version__.split(".")
    assert len(parts) == 3, __version__
    assert all(part.isdigit() for part in parts), __version__


def test_version_matches_the_latest_changelog_entry():
    """版本号只有一处来源，CHANGELOG 的最新条目必须与它一致。"""
    changelog = Path(__file__).resolve().parents[1] / "CHANGELOG.md"
    text = changelog.read_text(encoding="utf-8")
    versions = [
        line.split("v", 1)[1].split(" ")[0]
        for line in text.splitlines()
        if line.startswith("## v")
    ]
    assert versions, "CHANGELOG.md 里应至少有一个版本条目"
    assert versions[0] == __version__, (
        f"CHANGELOG 最新条目是 {versions[0]}，而 __version__ 是 {__version__}"
    )
