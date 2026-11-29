"""disc freemap reports its free space for machines as well as people (#20)."""

from __future__ import annotations

import json

import pytest
from click.testing import CliRunner
from oaknut.disc.cli import cli


@pytest.fixture
def runner() -> CliRunner:
    return CliRunner()


@pytest.fixture
def holed_image(runner: CliRunner, tmp_path):
    """A 400-sector DFS disc with a 9-sector hole where LOADER was."""
    image = tmp_path / "planet.ssd"
    commands = [
        ["create", str(image), "--geometry", "40t-ss"],
        ["put", f"{image}:$.!BOOT", "-"],
        ["put", f"{image}:$.LOADER", "-"],
        ["put", f"{image}:$.PLANET", "-"],
        ["rm", f"{image}:$.LOADER"],
    ]
    inputs = [None, b"x" * 12, b"x" * 2304, b"x" * 9216, None]
    for args, data in zip(commands, inputs, strict=True):
        result = runner.invoke(cli, args, input=data)
        assert result.exit_code == 0, result.output
    return image


def test_json_carries_summary_and_regions(runner: CliRunner, holed_image):
    result = runner.invoke(cli, ["freemap", "--as", "json", str(holed_image)])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    summary = payload["reports"]["summary"]["rows"][0]
    assert summary == {
        "total_sectors": 400,
        "free_sectors": 9 + 352,
        "regions": 2,
        "largest_region": 352,
    }
    regions = payload["reports"]["regions"]["rows"]
    assert regions == [
        {"start_sector": 3, "length_sectors": 9},
        {"start_sector": 48, "length_sectors": 352},
    ]


def test_json_omits_the_cosmetic_matrix(runner: CliRunner, holed_image):
    result = runner.invoke(cli, ["freemap", "--as", "json", str(holed_image)])
    assert "map" not in json.loads(result.output)["reports"]
    assert "█" not in result.output


def test_tsv_lists_one_row_per_free_region(runner: CliRunner, holed_image):
    result = runner.invoke(
        cli, ["freemap", "--as", "tsv", "--report", "regions", "--no-header", str(holed_image)]
    )
    assert result.exit_code == 0, result.output
    assert result.output.splitlines() == ["3\t9", "48\t352"]


def test_display_keeps_the_matrix_and_summary(runner: CliRunner, holed_image):
    result = runner.invoke(cli, ["freemap", "--as", "display", str(holed_image)])
    assert result.exit_code == 0, result.output
    assert "█" in result.output and "." in result.output
    assert "Largest" in result.output


def test_full_disc_has_no_regions(runner: CliRunner, tmp_path):
    image = tmp_path / "full.ssd"
    assert runner.invoke(cli, ["create", str(image), "--geometry", "40t-ss"]).exit_code == 0
    assert (
        runner.invoke(cli, ["put", f"{image}:$.BIG", "-"], input=b"x" * (398 * 256)).exit_code == 0
    )
    result = runner.invoke(cli, ["freemap", "--as", "json", str(image)])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["reports"]["summary"]["rows"][0]["free_sectors"] == 0
    assert payload["reports"]["summary"]["rows"][0]["largest_region"] == 0
    assert payload["reports"]["regions"]["rows"] == []
