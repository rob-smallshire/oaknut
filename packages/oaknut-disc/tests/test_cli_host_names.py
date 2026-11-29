"""Acorn names crossing the host boundary: a ``/`` maps to ``.`` RISC OS-style (#101)."""

from __future__ import annotations

from pathlib import Path

import pytest
from click.testing import CliRunner
from oaknut.dfs import ACORN_DFS_80T_SINGLE_SIDED as SSD
from oaknut.dfs import DFS
from oaknut.disc.cli import cli


def _make_ssd(filepath: Path, title: str, files: dict[str, bytes]) -> Path:
    with DFS.create_file(filepath, SSD, title=title) as dfs:
        for name, data in files.items():
            (dfs.root / f"$.{name}").write_bytes(data)
    return filepath


def _names_on(runner: CliRunner, compound_path: str) -> set[str]:
    result = runner.invoke(cli, ["ls", "--as", "display", compound_path])
    assert result.exit_code == 0, result.output
    return {tok for line in result.output.splitlines() for tok in line.split()}


class TestSlashInDfsNames:
    """A DFS name may hold ``/``, which a host name cannot. It crosses the
    host boundary RISC OS-style, as ``.`` (DOSFS's mapping), with the true
    name kept in the ``.inf`` (#101)."""

    def _image(self, tmp_path: Path) -> Path:
        return _make_ssd(
            tmp_path / "metal.ssd", "METAL", {"METAL": b"m", "METAL/2": b"m2", "METAL/5": b"m5"}
        )

    def test_export_maps_slash_to_dot(self, runner: CliRunner, tmp_path: Path) -> None:
        out_dirpath = tmp_path / "out"
        result = runner.invoke(cli, ["export", str(self._image(tmp_path)), str(out_dirpath)])
        assert result.exit_code == 0, result.output
        dollar_dirpath = out_dirpath / "$"
        assert (dollar_dirpath / "METAL").read_bytes() == b"m"
        assert (dollar_dirpath / "METAL.2").read_bytes() == b"m2"
        assert "METAL/2" in (dollar_dirpath / "METAL.2.inf").read_text()

    def test_get_maps_slash_to_dot(
        self, runner: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        image = self._image(tmp_path)
        monkeypatch.chdir(tmp_path)
        result = runner.invoke(cli, ["get", f"{image}:$.METAL/2"])
        assert result.exit_code == 0, result.output
        assert (tmp_path / "METAL.2").read_bytes() == b"m2"

    def test_export_import_round_trips(self, runner: CliRunner, tmp_path: Path) -> None:
        out_dirpath = tmp_path / "out"
        assert (
            runner.invoke(cli, ["export", str(self._image(tmp_path)), str(out_dirpath)]).exit_code
            == 0
        )
        dest = _make_ssd(tmp_path / "dest.ssd", "DEST", {})
        result = runner.invoke(cli, ["import", str(dest), str(out_dirpath)])
        assert result.exit_code == 0, result.output
        assert {"METAL", "METAL/2", "METAL/5"} <= _names_on(runner, f"{dest}:$")

    def test_import_bare_host_dot_becomes_slash(self, runner: CliRunner, tmp_path: Path) -> None:
        host_dirpath = tmp_path / "host"
        host_dirpath.mkdir()
        (host_dirpath / "READ.ME").write_bytes(b"readme")
        dest = _make_ssd(tmp_path / "dest.ssd", "DEST", {})
        result = runner.invoke(cli, ["import", str(dest), str(host_dirpath)])
        assert result.exit_code == 0, result.output
        assert "READ/ME" in _names_on(runner, f"{dest}:$")

    def test_put_bare_host_dot_becomes_slash(self, runner: CliRunner, tmp_path: Path) -> None:
        host_filepath = tmp_path / "READ.ME"
        host_filepath.write_bytes(b"readme")
        dest = _make_ssd(tmp_path / "dest.ssd", "DEST", {})
        result = runner.invoke(cli, ["put", f"{dest}:$", str(host_filepath)])
        assert result.exit_code == 0, result.output
        assert "READ/ME" in _names_on(runner, f"{dest}:$")
