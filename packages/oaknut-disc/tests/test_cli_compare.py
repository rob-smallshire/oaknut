"""``disc compare``: are two images equivalent to whoever uses them?"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from click.testing import CliRunner
from oaknut.disc.cli import cli

SAME, DIFFERENT = 0, 1


def _run(*args, input=None):
    result = CliRunner().invoke(cli, [str(a) for a in args], input=input)
    assert result.exit_code == 0, result.output
    return result.output


def _compare(left, right, *options, exit_code=DIFFERENT):
    """The differences, as ``{(path, attribute): (left, right)}``."""
    result = CliRunner().invoke(cli, ["compare", str(left), str(right), "--as", "json", *options])
    assert result.exception is None or isinstance(result.exception, SystemExit), result.exception
    assert result.exit_code == exit_code, result.output
    if exit_code == SAME:
        assert result.output == ""
        return {}
    lines = CliRunner().invoke(
        cli, ["compare", str(left), str(right), "--as", "tsv", "--no-header", *options]
    )
    json.loads(result.output)
    rows = [line.split("\t") for line in lines.output.splitlines()]
    return {(path, attribute): (a, b) for path, attribute, a, b in rows}


def _adfs(filepath: Path, geometry="l", order=("A", "B")) -> Path:
    _run("create", filepath, "--geometry", geometry, "--title", "Disc")
    _run("mkdir", f"{filepath}:$.Dir", "--datestamp", "1987-01-02")
    for name in order:
        _run(
            *("put", f"{filepath}:$.Dir.{name}", "-", "--datestamp", "1987-01-02"),
            input=f"file {name}",
        )
    return filepath


@pytest.fixture(params=["l", "e"])
def pair(request, tmp_path):
    """Two ADFS images holding the same things, written in different orders."""
    return (
        _adfs(tmp_path / "left.adf", request.param),
        _adfs(tmp_path / "right.adf", request.param, order=("B", "A")),
    )


# -- What does not count --


def test_write_order_and_sequence_numbers_do_not_count(pair):
    left, right = pair
    _run("put", f"{right}:$.Temp", "-", input="x" * 5000)
    _run("put", f"{right}:$.Dir.A", "-", "-f", "--datestamp", "1987-01-02", input="file A")
    _run("rm", f"{right}:$.Temp")
    assert left.read_bytes() != right.read_bytes()
    _compare(left, right, exit_code=SAME)


def test_an_image_equals_itself(pair):
    _compare(pair[0], pair[0], exit_code=SAME)


# -- What does --


@pytest.mark.parametrize(
    "command, attribute, values, aspect",
    [
        (("chmod", "{}:$.Dir.A", "LR/R"), "access", ("WR/R", "LR/R"), "access"),
        (("set-load", "{}:$.Dir.A", "0x1900"), "load", None, "addresses"),
        (("title", "{}", "Other"), "title", ("Disc", "Other"), "titles"),
        (("title", "{}:$.Dir", "Other"), "directory title", ("Dir", "Other"), "titles"),
        (("opt", "{}", "EXEC"), "boot option", ("OFF", "EXEC"), "boot-option"),
    ],
)
def test_a_changed_attribute_is_reported_and_can_be_ignored(
    tmp_path, command, attribute, values, aspect
):
    left, right = _adfs(tmp_path / "left.adl"), _adfs(tmp_path / "right.adl")
    _run(*(word.format(right) for word in command))
    found = _compare(left, right)
    assert [name for _path, name in found] == [attribute]
    if values is not None:
        assert list(found.values()) == [values]
    _compare(left, right, "--ignore", aspect, exit_code=SAME)


def test_changed_contents(pair):
    left, right = pair
    _run("put", f"{right}:$.Dir.A", "-", "-f", "--datestamp", "1987-01-02", input="file Z")
    _run("put", f"{right}:$.Dir.B", "-", "-f", "--datestamp", "1987-01-02", input="longer file")
    found = _compare(left, right)
    assert found[("$.Dir.A", "contents")] == ("&41 at offset &5", "&5A at offset &5")
    assert found[("$.Dir.B", "length")] == ("6", "11")
    assert len(found) == 2
    _compare(left, right, "--ignore", "contents", exit_code=SAME)


def test_a_missing_file_and_a_missing_directory(pair):
    left, right = pair
    _run("rm", f"{left}:$.Dir.A")
    _run("mkdir", f"{right}:$.New")
    _run("put", f"{right}:$.New.Inner", "-", input="x")
    found = _compare(left, right)
    assert found == {("$.Dir.A", "entry"): ("", "file"), ("$.New", "entry"): ("", "dir")}


def test_a_file_where_there_was_a_directory(pair):
    left, right = pair
    _run("rm", "-r", f"{right}:$.Dir")
    _run("put", f"{right}:$.Dir", "-", input="x")
    assert _compare(left, right) == {("$.Dir", "entry"): ("dir", "file")}


def test_a_name_differing_only_in_case(pair):
    left, right = pair
    _run("mv", f"{right}:$.Dir.A", "$.Dir.Temp")
    _run("mv", f"{right}:$.Dir.Temp", "$.Dir.a")
    assert _compare(left, right) == {("$.Dir.A", "name"): ("A", "a")}


def test_riscos_dates_are_dates_not_addresses(tmp_path):
    left, right = (_adfs(tmp_path / f"{name}.adf", "e") for name in ("left", "right"))
    _run("set-datestamp", f"{right}:$.Dir.A", "1990-02-03")
    found = _compare(left, right)
    assert found == {("$.Dir.A", "date"): ("1987-01-02T00:00:00.000", "1990-02-03T00:00:00.000")}
    _compare(left, right, "--ignore", "dates", exit_code=SAME)


def test_a_riscos_filetype_still_counts_when_dates_are_ignored(tmp_path):
    left, right = (_adfs(tmp_path / f"{name}.adf", "e") for name in ("left", "right"))
    _run("set-filetype", f"{right}:$.Dir.A", "Text")
    found = _compare(left, right, "--ignore", "dates")
    assert [name for _path, name in found] == ["filetype"]


# -- Choosing what to compare --


def test_directories_and_files_can_be_compared(pair):
    left, right = pair
    _run("put", f"{right}:$.Extra", "-", input="x")
    _compare(left, right)
    _compare(f"{left}:$.Dir", f"{right}:$.Dir", exit_code=SAME)
    _compare(f"{left}:$.Dir.A", f"{right}:$.Dir.A", exit_code=SAME)
    _compare(f"{left}:$.Dir.A", f"{right}:$.Dir.B")


def _dsd(filepath: Path) -> Path:
    _run("create", filepath, "--geometry", "80t-ds")
    for drive in (0, 2):
        _run("put", f"{filepath}::{drive}.$.File", "-", input=f"side {drive}")
    return filepath


def test_both_sides_of_a_dsd_are_compared(tmp_path):
    left, right = _dsd(tmp_path / "left.dsd"), _dsd(tmp_path / "right.dsd")
    _compare(left, right, exit_code=SAME)
    _run("put", "-f", f"{right}::2.$.File", "-", input="SIDE 2")
    assert list(_compare(left, right)) == [(":2.$.File", "contents")]
    _compare(f"{left}::0", f"{right}::0", exit_code=SAME)
    _compare(f"{left}::2", f"{right}::2")


def test_one_side_equals_a_single_sided_disc_of_the_same_files(tmp_path):
    dsd, ssd = _dsd(tmp_path / "both.dsd"), tmp_path / "one.ssd"
    _run("create", ssd)
    _run("put", f"{ssd}:$.File", "-", input="side 2")
    _compare(f"{dsd}::2", ssd, exit_code=SAME)
    _run("put", "-f", f"{ssd}:$.File", "-", input="side 0")
    assert list(_compare(dsd, ssd).values()) == [("present", "")]


def test_files_in_an_unmatched_dfs_directory_are_each_listed(tmp_path):
    """A DFS directory is only a prefix, so it is not itself missing."""
    left, right = tmp_path / "left.ssd", tmp_path / "right.ssd"
    for filepath in (left, right):
        _run("create", filepath)
    for name in ("A.One", "A.Two"):
        _run("put", f"{right}:{name}", "-", input="x")
    assert set(_compare(left, right)) == {("A.One", "entry"), ("A.Two", "entry")}


def test_different_filesystems_differ_unless_that_is_ignored(tmp_path):
    left = _adfs(tmp_path / "left.adl")
    right = tmp_path / "right.zip"
    _run("create", right)
    assert ("", "filesystem") in _compare(left, right)
    _compare(f"{left}:$.Dir", f"{left}:$.Dir", "--ignore", "filesystem", exit_code=SAME)


# -- AFS --


def _server(filepath: Path, *, created="1987-01-02", users=("Fred", "Jane")) -> Path:
    _run("create", filepath, "--geometry", "capacity=10MB", "--title", "Server")
    _run(
        *("afs", "init", filepath, "--disc-name", "L3DATA", "--datestamp", created),
        *("--user", "Both:1MB"),
    )
    for user in users:
        _run("afs", "useradd", filepath, user)
    return filepath


def test_user_accounts_in_another_order_do_not_count(tmp_path):
    left = _server(tmp_path / "left.dat")
    right = _server(tmp_path / "right.dat", users=("Jane", "Fred"))
    assert left.read_bytes() != right.read_bytes()
    _compare(left, right, exit_code=SAME)


def test_user_accounts_are_compared_without_showing_passwords(tmp_path):
    left = _server(tmp_path / "left.dat")
    right = _server(tmp_path / "right.dat", users=("Fred",))
    _run("afs", "passwd", right, "Fred", "--password", "secret")
    found = _compare(left, right)
    assert found == {
        ("afs:", "user Fred password"): ("(hidden)", "(hidden)"),
        ("afs:", "user Jane"): ("present", ""),
    }
    _compare(left, right, "--ignore", "users", exit_code=SAME)


def test_afs_dates(tmp_path):
    left = _server(tmp_path / "left.dat")
    right = _server(tmp_path / "right.dat", created="1988-03-04")
    found = _compare(left, right)
    assert found[("afs:", "creation date")] == ("1987-01-02", "1988-03-04")
    assert found[("afs:$.Both", "date")] == ("1987-01-02", "1988-03-04")
    _compare(left, right, "--ignore", "dates", exit_code=SAME)


def test_a_missing_partition(tmp_path):
    left, right = _server(tmp_path / "left.dat"), tmp_path / "right.dat"
    _run("create", right, "--geometry", "capacity=10MB", "--title", "Server")
    assert _compare(left, right) == {("afs:", "partition"): ("present", "")}
    _compare(f"{left}:adfs:", right, exit_code=SAME)


# -- Failure is not difference --


def test_failure_never_exits_as_a_difference(pair, tmp_path):
    left, _ = pair
    junk = tmp_path / "junk.bin"
    junk.write_bytes(b"junk" * 1000)
    for right in (junk, tmp_path / "absent.adl", f"{left}:$.Absent", f"{left}:nosuch:$"):
        result = CliRunner().invoke(cli, ["compare", str(left), str(right)])
        assert result.exit_code not in (SAME, DIFFERENT), (right, result.output)
        assert "Error" in result.output


@pytest.mark.parametrize("side", ["left", "right"])
def test_an_unrecognised_image_can_be_forced_on_its_own_side(tmp_path, side):
    """A title detection rejects; the hint names the option for that side."""
    good, odd = tmp_path / "good.ssd", tmp_path / "odd.ssd"
    for filepath in (good, odd):
        _run("create", filepath, "--title", "T")
        _run("put", f"{filepath}:$.File", "-", input="data")
    data = bytearray(odd.read_bytes())
    data[1] = 0x81
    odd.write_bytes(data)
    images = [str(path) for path in ((odd, good) if side == "left" else (good, odd))]
    result = CliRunner().invoke(cli, ["compare", *images])
    assert result.exit_code == 65, result.output
    assert f"--{side}-filesystem" in result.output
    found = _compare(*images, f"--{side}-filesystem", "acorn-dfs")
    assert [attribute for _path, attribute in found] == ["title"]


def test_neither_image_is_changed(pair):
    before = [path.read_bytes() for path in pair]
    _compare(*pair, exit_code=SAME)
    assert [path.read_bytes() for path in pair] == before
