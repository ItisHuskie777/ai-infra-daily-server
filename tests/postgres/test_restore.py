"""The SQL of `docs/privacy.md` for a restored backup, run as it stands there."""

import os
import re
import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest

from app.adapters.postgres import PostgresDatabase
from scripts import local_postgres
from tests.fakes import rows

pytestmark = pytest.mark.postgres

_PAGE = Path(__file__).resolve().parents[2] / "docs" / "privacy.md"


def _blocks(language: str) -> list[str]:
    section = _PAGE.read_text().partition("## Restoring a backup")[2]

    return [
        textwrap.dedent(block)
        for block in re.findall(rf"```{language}\n(.*?)```", section, re.DOTALL)
    ]


def export_query() -> str:
    return _blocks("sql")[0]


def _run(command: list[str], folder: Path, **variables: str) -> str:
    ended = subprocess.run(
        command,
        cwd=folder,
        env={"PATH": f"{local_postgres._programs()}:{os.environ['PATH']}", **variables},
        capture_output=True,
        text=True,
        check=False,
    )

    assert ended.returncode == 0, ended.stderr

    return ended.stdout


def _export(url: str, folder: Path, name: str) -> Path:
    """By the documented command, as the role that `roles.sh` makes for it."""

    place = folder / name
    place.mkdir(parents=True)
    (place / "export.sql").write_text(export_query())

    _run(
        ["sh", "-c", _blocks("bash")[0]],
        place,
        DEPARTURES_URL=url,
        PGOPTIONS="-c role=aid_departures",
    )

    (written,) = place.glob("departures-*.csv")

    return written.rename(folder / f"departures-{name}.csv")


def _replay(url: str, folder: Path) -> list[str]:
    """What the statements printed: the export that was taken for the newest."""

    _, pause, table, search, replay = _blocks("sql")
    (load,) = _blocks("text")
    _run(["sh", "-c", _blocks("bash")[1]], folder)
    script = folder / "replay.sql"
    script.write_text("\n".join([pause, table, load, search, replay]))

    printed = _run(
        ["psql", url, *["-XqAt", "-v", "ON_ERROR_STOP=1", "-f"], str(script)], folder
    )

    return printed.splitlines()


def _time_of(export: Path) -> str:
    return export.read_text().partition(",")[0]


async def _suppress(
    database: PostgresDatabase, name: str, reason: str, **values: object
) -> None:
    await rows.add(database, "suppressions", email_hmac=name, reason=reason, **values)


async def _users(database: PostgresDatabase) -> dict[object, object]:
    found = await database.fetch_all("SELECT id, status FROM users")

    return {row["id"]: row["status"] for row in found}


async def _suppressions(database: PostgresDatabase) -> dict[object, object]:
    found = await database.fetch_all(
        "SELECT email_hmac, reason FROM suppressions WHERE expires_at IS NULL"
    )

    return {row["email_hmac"]: row["reason"] for row in found}


async def _set(database: PostgresDatabase, **statuses: str) -> None:
    for user_id, status in statuses.items():
        await database.execute(
            "UPDATE users SET status = ? WHERE id = ?", (status, user_id)
        )


async def _go_back(database: PostgresDatabase) -> None:
    """The backup: everybody was a reader, and one address was held."""

    await database.execute("DELETE FROM users")
    await database.execute("DELETE FROM suppressions")

    for user_id in ("left", "deleted", "purged", "returned", "suspended", "stays"):
        await rows.add(database, "users", id=user_id)

    await _suppress(database, "held", "soft_bounce", expires_at=rows.ago(days=-1))


async def _two_exports(
    url: str, database: PostgresDatabase, folder: Path
) -> tuple[Path, Path]:
    await _go_back(database)
    await _suppress(database, "lifted", "hard_bounce")

    await _set(
        database, deleted="deleted", purged="unsubscribed", returned="unsubscribed"
    )

    older = _export(url, folder, "older")

    # `aid maintain` removes both a month after they left.
    await database.execute("DELETE FROM users WHERE id IN ('deleted', 'purged')")
    await _set(database, returned="active", left="unsubscribed", suspended="suspended")
    await database.execute("DELETE FROM suppressions")
    await _suppress(database, "held", "complaint")

    return older, _export(url, folder, "newest")


async def test_a_replay_undoes_nothing_that_was_lifted_and_forgets_no_deletion(
    postgres_url: str, database: PostgresDatabase, tmp_path: Path
) -> None:
    older, newest = await _two_exports(postgres_url, database, tmp_path)
    await _go_back(database)

    # A copy of a file does no harm.
    shutil.copy(older, tmp_path / "departures-older-copy.csv")
    shutil.copy(newest, tmp_path / "departures-newest-copy.csv")

    # Four accounts, one suppression and the row at the end.
    assert _replay(postgres_url, tmp_path) == [f"{_time_of(newest)}|6"]

    assert await _users(database) == {
        "left": "unsubscribed",
        "returned": "active",
        "suspended": "suspended",
        "stays": "active",
    }

    assert await _suppressions(database) == {"held": "complaint"}


async def test_a_replay_makes_nobody_a_reader_who_is_none_in_the_backup(
    postgres_url: str, database: PostgresDatabase, tmp_path: Path
) -> None:
    await _two_exports(postgres_url, database, tmp_path)
    await _go_back(database)
    await _set(database, returned="unsubscribed", stays="pending")

    _replay(postgres_url, tmp_path)
    found = await _users(database)

    assert (found["returned"], found["stays"]) == ("unsubscribed", "pending")


async def test_an_export_that_was_cut_off_is_not_taken_for_the_newest(
    postgres_url: str, database: PostgresDatabase, tmp_path: Path
) -> None:
    older, newest = await _two_exports(postgres_url, database, tmp_path)
    await _go_back(database)

    newest.write_text("".join(newest.read_text().splitlines(keepends=True)[:2]))

    assert _replay(postgres_url, tmp_path) == [f"{_time_of(older)}|8"]
    assert (await _users(database))["stays"] == "active"


@pytest.mark.parametrize(
    "lost", [1, 2, 9, 40], ids=["line end", "end row", "half of it", "row before"]
)
async def test_an_export_that_ends_within_a_line_does_not_spoil_the_next(
    postgres_url: str, database: PostgresDatabase, tmp_path: Path, lost: int
) -> None:
    older, newest = await _two_exports(postgres_url, database, tmp_path)
    await _go_back(database)

    # The files are read by name, and this one has to come first.
    cut = older.rename(tmp_path / "departures-0.csv")
    cut.write_text(cut.read_text()[:-lost])

    assert _replay(postgres_url, tmp_path) == [f"{_time_of(newest)}|6"]
    assert (await _users(database))["left"] == "unsubscribed"


def test_an_export_that_fails_gets_no_name(postgres_url: str, tmp_path: Path) -> None:
    (tmp_path / "export.sql").write_text("SELECT 'half', 'user', 'a', 'active', ''")

    ended = subprocess.run(
        ["sh", "-c", _blocks("bash")[0]],
        cwd=tmp_path,
        env={
            "PATH": f"{local_postgres._programs()}:{os.environ['PATH']}",
            "DEPARTURES_URL": postgres_url,
        },
        capture_output=True,
        check=False,
    )

    assert ended.returncode != 0
    assert list(tmp_path.glob("departures-*.csv")) == []


async def test_without_a_complete_export_no_account_is_removed_for_its_absence(
    postgres_url: str, database: PostgresDatabase, tmp_path: Path
) -> None:
    older, newest = await _two_exports(postgres_url, database, tmp_path)
    await _go_back(database)

    newest.unlink()
    older.write_text("".join(older.read_text().splitlines(keepends=True)[:-1]))

    assert _replay(postgres_url, tmp_path) == []

    assert set(await _users(database)) == {
        "left",
        "purged",
        "returned",
        "suspended",
        "stays",
    }
