"""Where a dry run leaves its digest. The directory is replaced, so the test writes
under `tmp_path` and not into the working directory."""

from pathlib import Path

import pytest

from app.pipeline import preview


async def test_the_preview_is_written_under_its_date(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(preview, "_DIRECTORY", tmp_path / "data")

    path = await preview.write("<p>A digest</p>", "2026-11-02")

    assert path == tmp_path / "data" / "digest-2026-11-02.html"
    assert path.read_text(encoding="utf-8") == "<p>A digest</p>"


async def test_a_second_preview_of_a_day_replaces_the_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(preview, "_DIRECTORY", tmp_path)
    await preview.write("first", "2026-11-02")

    path = await preview.write("second", "2026-11-02")

    assert path.read_text(encoding="utf-8") == "second"

    assert [entry.name for entry in tmp_path.iterdir()] == [  # noqa: ASYNC240
        "digest-2026-11-02.html"
    ]
