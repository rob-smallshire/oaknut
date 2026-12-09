"""Exporting never writes outside the target directory.

A crafted archive or disc can hold names that, mapped to the host, would
climb out of it: a ZIP member ``../evil``, or an Acorn leaf of slashes,
which the ``/``/``.`` swap turns into ``..``. Such objects are skipped
with a warning naming them, and the export ends with a data error.
"""

from __future__ import annotations

import zipfile
from pathlib import Path

from click.testing import CliRunner
from oaknut.disc.cli import cli
from oaknut.exception import ExitCode


def _files_outside(root: Path, inside: Path) -> list[Path]:
    """Every file under *root* that is not under *inside*.

    The images themselves are excluded, and so is the drive attribute file
    a whole-disc export writes beside its target (``out.inf`` for ``out``).
    """
    drive_filepath = inside.with_name(inside.name + ".inf")
    return sorted(
        path
        for path in root.rglob("*")
        if path.is_file()
        and inside not in path.parents
        and path != drive_filepath
        and path.suffix not in (".zip", ".adf")
    )


def _hostile_zip(zip_filepath: Path) -> Path:
    with zipfile.ZipFile(zip_filepath, "w") as archive:
        for name in ["ok/file", "../evil1", "ok/../../evil2", "/abs", "a/../../../evil3"]:
            archive.writestr(name, name)
    return zip_filepath


class TestExportStaysInside:
    def test_hostile_zip(self, tmp_path):
        zip_filepath = _hostile_zip(tmp_path / "hostile.zip")
        out = tmp_path / "deep" / "er" / "out"
        result = CliRunner().invoke(cli, ["export", str(zip_filepath), str(out)])
        assert _files_outside(tmp_path, out) == []
        assert (out / "ok" / "file").read_bytes() == b"ok/file"
        assert (out / "abs").read_bytes() == b"/abs"
        assert result.exit_code == int(ExitCode.DATA_ERR), result.output
        assert "no safe host filename" in result.output

    def test_adfs_directories_named_with_slashes(self, tmp_path):
        runner = CliRunner()
        image = tmp_path / "crafted.adf"
        assert runner.invoke(cli, ["create", str(image), "--geometry", "s"]).exit_code == 0
        for path in ["$.//", "$.//.//"]:
            result = runner.invoke(cli, ["mkdir", f"{image}:{path}"])
            assert result.exit_code == 0, result.output
        result = runner.invoke(cli, ["put", f"{image}:$.//.//.EVIL", "-"], input="evil")
        assert result.exit_code == 0, result.output
        result = runner.invoke(cli, ["put", f"{image}:$.SAFE", "-"], input="safe")
        assert result.exit_code == 0, result.output

        out = tmp_path / "deep" / "out"
        result = runner.invoke(cli, ["export", str(image), str(out)])
        assert _files_outside(tmp_path, out) == []
        assert (out / "SAFE").read_bytes() == b"safe"
        assert result.exit_code == int(ExitCode.DATA_ERR), result.output

    def test_get_of_an_unsafe_leaf_into_a_directory(self, tmp_path):
        runner = CliRunner()
        image = tmp_path / "crafted.adf"
        assert runner.invoke(cli, ["create", str(image), "--geometry", "s"]).exit_code == 0
        result = runner.invoke(cli, ["put", f"{image}:$.//", "-"], input="evil")
        assert result.exit_code == 0, result.output
        target = tmp_path / "deep" / "target"
        target.mkdir(parents=True)
        result = runner.invoke(cli, ["get", f"{image}:$.//", str(target)])
        assert result.exit_code != 0
        assert "Traceback" not in result.output
        assert _files_outside(tmp_path, target) == []
