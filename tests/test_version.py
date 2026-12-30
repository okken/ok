"""The version is written only in pyproject.toml; ok reads it from the package metadata."""

import tomllib
from importlib import metadata
from pathlib import Path
from unittest import mock

import ok

from helpers import run_ok

PYPROJECT = Path(__file__).parent.parent / "pyproject.toml"


def project_version():
    return tomllib.loads(PYPROJECT.read_text())["project"]["version"]


def test_dunder_version_is_the_pyproject_version():
    assert ok.__version__ == project_version()


def test_version_option(tmp_path):
    code, out = run_ok(tmp_path, "--version")
    assert code == 0
    assert out == f"ok {project_version()}\n"


def test_other_missing_attributes_still_raise():
    try:
        ok.no_such_thing
    except AttributeError as e:
        assert "no_such_thing" in str(e)
    else:
        raise AssertionError("ok.no_such_thing should raise AttributeError")


def test_version_without_an_install():
    # A source tree on sys.path that was never installed has no metadata.
    missing = metadata.PackageNotFoundError("ok")
    with mock.patch("importlib.metadata.version", side_effect=missing):
        assert ok.__version__ == "unknown"
