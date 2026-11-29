"""DFS directory characters that differ only in case are one directory (#51).

The Computech Integra-B system disc (1988-89) catalogues ``t.cfgmse``
beside six ``T.*`` files, and ``r.Windows`` alone. DFS matches directory
characters case-insensitively, so ``T`` and ``t`` are one directory and
every file must be listed, walked and copied exactly once.
"""

from __future__ import annotations

from pathlib import Path

from click.testing import CliRunner
from oaknut.disc.cli import cli

from tests.fixtures import REFERENCE_IMAGES_DIRPATH

_IMAGE_FILEPATH = REFERENCE_IMAGES_DIRPATH / "integra-b" / "INTWIN01.SSD"
_CATALOGUED_FILE_COUNT = 15


def _rows(output: str) -> list[list[str]]:
    return [r.split("\t") for r in output.splitlines() if r and not r.startswith("#")]


def test_root_lists_each_directory_once(runner: CliRunner):
    result = runner.invoke(cli, ["ls", "--as", "tsv", str(_IMAGE_FILEPATH)])
    assert result.exit_code == 0, result.output
    names = [row[0] for row in _rows(result.output)]
    assert sorted(name.upper() for name in names) == ["$", "B", "E", "R", "T"]


def test_merged_directory_holds_both_cases(runner: CliRunner):
    result = runner.invoke(cli, ["ls", "--as", "tsv", f"{_IMAGE_FILEPATH}:T"])
    assert result.exit_code == 0, result.output
    assert "cfgmse" in {row[0] for row in _rows(result.output)}


def test_stat_counts_every_catalogued_file_once(runner: CliRunner):
    result = runner.invoke(cli, ["stat", "--as", "tsv", str(_IMAGE_FILEPATH)])
    assert result.exit_code == 0, result.output
    files_row = next(row for row in _rows(result.output) if row[0] == "Files")
    assert int(files_row[1]) == _CATALOGUED_FILE_COUNT


def test_tree_shows_every_file_once(runner: CliRunner):
    result = runner.invoke(cli, ["tree", "--as", "tsv", str(_IMAGE_FILEPATH)])
    assert result.exit_code == 0, result.output
    names = [row[0] for row in _rows(result.output)]
    for name in ("cfgmse", "IWOSW", "Windows"):
        assert names.count(name) == 1, name


def test_export_writes_every_file_once(runner: CliRunner, tmp_path: Path):
    out_dirpath = tmp_path / "out"
    result = runner.invoke(cli, ["export", str(_IMAGE_FILEPATH), str(out_dirpath)])
    assert result.exit_code == 0, result.output
    data_filepaths = [p for p in out_dirpath.rglob("*") if p.is_file() and p.suffix != ".inf"]
    assert len(data_filepaths) == _CATALOGUED_FILE_COUNT
