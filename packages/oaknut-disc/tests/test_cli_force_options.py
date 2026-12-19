"""Every command that opens an image can be told how to read it (#83).

A command that opens an image accepts ``--filesystem`` / ``--geometry`` to
open it as a given filesystem when content detection rejects it. ``cp``
and ``gather``, which open several images, force each side separately with
``--source-*`` / ``--dest-*``, as does ``compare`` with ``--left-*`` /
``--right-*``. The not-recognised error names the option
the command actually takes.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from click.testing import CliRunner
from oaknut.disc.cli import cli
from oaknut.exception import ExitCode

# Top-level commands that open no image by path, or force it their own way.
_NO_IMAGE = {
    "identify",
    "list-filesystems",
    "describe-filesystem",
    "list-reports",
    "describe-report",
    "list-report-formats",
    "describe-report-format",
    "create",
}
# Per-filesystem command groups open images with their own format's reader.
_GROUPS = {"dfs", "adfs", "afs", "romfs", "hfe"}
_MULTI_IMAGE = {
    "cp": ("source", "dest"),
    "gather": ("source", "dest"),
    "compare": ("left", "right"),
}


def _command_names() -> list[str]:
    seen, names = set(), []
    for name, command in sorted(cli.commands.items()):
        if name.startswith("*") or id(command) in seen:
            continue  # an Acorn alias of a command listed under its own name
        seen.add(id(command))
        names.append(name)
    return names


def _options(name: str) -> set[str]:
    return {opt for param in cli.commands[name].params for opt in getattr(param, "opts", [])}


@pytest.mark.parametrize(
    "name", [n for n in _command_names() if n not in _NO_IMAGE | _GROUPS | set(_MULTI_IMAGE)]
)
def test_a_command_that_opens_an_image_accepts_the_force_options(name):
    assert {"--filesystem", "--geometry"} <= _options(name)


@pytest.mark.parametrize("name", sorted(_MULTI_IMAGE))
def test_a_multi_image_command_forces_each_side_separately(name):
    assert {
        f"--{side}-{what}" for side in _MULTI_IMAGE[name] for what in ("filesystem", "geometry")
    } <= _options(name)


# -- Forcing opens an image detection rejects --


def _rejected_dfs(runner: CliRunner, tmp_path: Path, name: str = "odd.ssd") -> Path:
    """A real Acorn DFS disc with one file, whose boot option byte detection rejects."""
    image = tmp_path / name
    runner.invoke(cli, ["create", str(image), "--title", "T"])
    host = tmp_path / "payload"
    host.write_bytes(b"data")
    runner.invoke(cli, ["put", f"{image}:$.FILE", str(host), "--meta-format", "none"])
    raw = bytearray(image.read_bytes())
    raw[0x106] |= 0x40  # a bit no DFS uses: not recognised as DFS
    image.write_bytes(bytes(raw))
    assert runner.invoke(cli, ["ls", str(image)]).exit_code != 0
    return image


def test_validate_with_filesystem_opens_a_rejected_image(runner, tmp_path):
    image = _rejected_dfs(runner, tmp_path)
    result = runner.invoke(cli, ["validate", "--filesystem", "acorn-dfs", str(image)])
    assert result.exit_code != 2, result.output  # not a usage error
    assert "no installed filesystem recognises" not in result.output, result.output


def test_get_with_filesystem_reads_a_rejected_image(runner, tmp_path):
    image = _rejected_dfs(runner, tmp_path)
    out = tmp_path / "out"
    result = runner.invoke(cli, ["get", "--filesystem", "acorn-dfs", f"{image}:$.FILE", str(out)])
    assert result.exit_code == 0, result.output
    assert out.read_bytes() == b"data"


def test_put_with_filesystem_writes_a_rejected_image(runner, tmp_path):
    image = _rejected_dfs(runner, tmp_path)
    host = tmp_path / "more"
    host.write_bytes(b"more")
    result = runner.invoke(
        cli,
        ["put", "--filesystem", "acorn-dfs", f"{image}:$.MORE", str(host), "--meta-format", "none"],
    )
    assert result.exit_code == 0, result.output
    listing = runner.invoke(cli, ["ls", "--filesystem", "acorn-dfs", f"{image}:$"]).output
    assert "MORE" in listing


def test_cp_from_a_rejected_source(runner, tmp_path):
    source = _rejected_dfs(runner, tmp_path)
    dest = tmp_path / "dest.ssd"
    runner.invoke(cli, ["create", str(dest), "--title", "D"])
    result = runner.invoke(
        cli,
        ["cp", "--source-filesystem", "acorn-dfs", f"{source}:$.FILE", f"{dest}:$.FILE"],
    )
    assert result.exit_code == 0, result.output
    assert runner.invoke(cli, ["cat", f"{dest}:$.FILE"]).output == "data"


def test_cp_to_a_rejected_destination(runner, tmp_path):
    source = tmp_path / "source.ssd"
    runner.invoke(cli, ["create", str(source), "--title", "S"])
    host = tmp_path / "payload"
    host.write_bytes(b"data")
    runner.invoke(cli, ["put", f"{source}:$.NEW", str(host), "--meta-format", "none"])
    dest = _rejected_dfs(runner, tmp_path)
    result = runner.invoke(
        cli, ["cp", "--dest-filesystem", "acorn-dfs", f"{source}:$.NEW", f"{dest}:$.NEW"]
    )
    assert result.exit_code == 0, result.output


# -- The hint names the option the command takes --


def test_the_hint_names_filesystem_for_a_single_image_command(runner, tmp_path):
    image = _rejected_dfs(runner, tmp_path)
    result = runner.invoke(cli, ["validate", str(image)])
    assert "--filesystem" in result.output


def test_the_hint_names_the_side_for_cp(runner, tmp_path):
    source = _rejected_dfs(runner, tmp_path)
    dest = tmp_path / "dest.ssd"
    runner.invoke(cli, ["create", str(dest), "--title", "D"])
    result = runner.invoke(cli, ["cp", f"{source}:$.FILE", f"{dest}:$.FILE"])
    assert "--source-filesystem" in result.output
    assert "--dest-filesystem" not in result.output


@pytest.mark.parametrize("command", [["find"], ["for-each"]])
def test_partition_walking_commands_search_the_forced_mount(runner, tmp_path, command):
    image = _rejected_dfs(runner, tmp_path)
    args = [*command, "--filesystem", "acorn-dfs", f"{image}:$.F*"]
    if command == ["for-each"]:
        args += ["--", "echo", "{}"]
    result = runner.invoke(cli, args)
    assert result.exit_code == 0, result.output
    assert "FILE" in result.output


# -- No command ignores a forced geometry (#110) --

#: What follows ``IMAGE:PATH`` for each command that needs more than that.
_FURTHER_ARGUMENTS = {
    "chmod": ["L"],
    "compare": ["{image}"],
    "cp": ["{image}:$.COPY"],
    "export": ["{dirpath}/out"],
    "for-each": ["--", "cat"],
    "gather": ["{image}"],  # after the destination, made below
    "get": ["{dirpath}/out"],
    "import": ["{dirpath}"],
    "materialise": ["--", "cat"],
    "mv": ["$.MOVED"],
    "opt": ["EXEC"],
    "put": ["{image}"],
    "set-datestamp": ["now"],
    "set-exec": ["1"],
    "set-filetype": ["Text"],
    "set-load": ["1"],
}

#: Commands that accept an image with no path in it.
_WHOLE_IMAGE = {
    "compact",
    "compare",
    "cp",
    "export",
    "freemap",
    "gather",
    "import",
    "ls",
    "opt",
    "repair",
    "stat",
    "storage-order",
    "title",
    "tree",
    "validate",
}


def _geometry_cases():
    for name in _command_names():
        if name == "create":
            continue  # it makes the image, rather than opening one
        for option in sorted(_options(name)):
            if option.endswith("geometry"):
                if name != "gather":
                    yield name, option, ":$.FILE"
                if name in _WHOLE_IMAGE:
                    yield name, option, ""


@pytest.mark.parametrize("name, option, path", _geometry_cases())
def test_a_nonsense_geometry_is_never_ignored(runner, tmp_path, name, option, path):
    image = tmp_path / "disc.ssd"
    runner.invoke(cli, ["create", str(image)])
    runner.invoke(cli, ["put", f"{image}:$.FILE", "-"], input="data")
    further = [
        arg.format(image=image, dirpath=tmp_path) for arg in _FURTHER_ARGUMENTS.get(name, [])
    ]
    target = f"{image}{path}"
    if name == "gather":  # needs a destination with directories
        target = str(tmp_path / "gathered.adl")
        runner.invoke(cli, ["create", target])
    result = runner.invoke(cli, [name, option, "nonsense", target, *further])
    assert result.exit_code == int(ExitCode.DATA_ERR), result.output
    assert "cannot parse geometry 'nonsense'" in result.output


def _double_sided_image(runner, tmp_path: Path) -> Path:
    """A 40-track double-sided disc, which is read as such unless forced."""
    image = tmp_path / "both.dsd"
    runner.invoke(cli, ["create", str(image), "--geometry", "40t-ds"])
    for side in ("0", "2"):
        runner.invoke(cli, ["put", f"{image}::{side}.$.SIDE{side}", "-"], input="data")
    return image


@pytest.mark.parametrize("command", ["stat", "tree", "find"])
def test_a_whole_image_is_read_with_the_forced_geometry(runner, tmp_path, command):
    image = _double_sided_image(runner, tmp_path)
    argument = f"{image}:*" if command == "find" else str(image)
    detected = runner.invoke(cli, [command, argument, "--as", "tsv"])
    forced = runner.invoke(cli, [command, argument, "--as", "tsv", "--geometry", "80t-ss"])
    assert detected.exit_code == forced.exit_code == 0, forced.output
    if command == "stat":
        assert detected.output.count("Files") == 2
        assert forced.output.count("Files") == 1
    else:
        assert "SIDE2" in detected.output
        assert "SIDE0" in forced.output
        assert "SIDE2" not in forced.output


@pytest.fixture
def partitioned_image(runner, tmp_path) -> Path:
    """A hard disc with an ADFS and an AFS partition."""
    image = tmp_path / "server.dat"
    assert runner.invoke(cli, ["create", str(image), "--geometry", "capacity=10MB"]).exit_code == 0
    result = runner.invoke(cli, ["afs", "init", str(image), "--disc-name", "L3DATA"])
    assert result.exit_code == 0, result.output
    return image


@pytest.mark.parametrize("arguments", [["stat", "{}"], ["tree", "{}"], ["ls", "{}:afs:"]])
def test_a_forced_geometry_describes_the_whole_disc(runner, partitioned_image, arguments):
    """Its own one changes nothing, and a partition's filesystem has no say."""
    arguments = [word.format(partitioned_image) for word in arguments]
    sidecar = partitioned_image.with_suffix(".dsc").read_bytes()
    cylinders, heads = int.from_bytes(sidecar[13:15], "big"), sidecar[15]
    detected = runner.invoke(cli, [*arguments, "--as", "tsv"])
    forced = runner.invoke(
        cli,
        [*arguments, "--as", "tsv", "--geometry", f"cylinders={cylinders},heads={heads},spt=33"],
    )
    assert detected.exit_code == forced.exit_code == 0, forced.output
    assert forced.output == detected.output


def test_a_partition_rejects_a_geometry_in_the_discs_terms(runner, partitioned_image):
    result = runner.invoke(cli, ["ls", f"{partitioned_image}:afs:", "--geometry", "nonsense"])
    assert result.exit_code == int(ExitCode.DATA_ERR)
    assert "presets" in result.output  # ADFS's, which AFS has none of


@pytest.mark.parametrize("geometry", ["l", "cylinders=10,heads=4,spt=33"])
def test_a_geometry_too_small_for_a_partition_is_refused(runner, partitioned_image, geometry):
    result = runner.invoke(cli, ["ls", f"{partitioned_image}:afs:", "--geometry", geometry])
    assert result.exit_code == int(ExitCode.DATA_ERR), result.output
    assert "too small" in result.output
