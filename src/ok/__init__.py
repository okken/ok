"""ok: a small, fast, streaming test runner for Python."""

from ok.api import fixture, only_if, param, parametrize, resource, skip, Skipped, startup, xfail
from ok.checks import check, raises

__all__ = [
    "check", "fixture", "only_if", "param", "parametrize", "raises", "resource", "skip", "Skipped", "startup", "xfail",
]


def __getattr__(name: str):
    # The version is written once, in pyproject.toml, and read from the
    # installed package's metadata. Only on request: importlib.metadata
    # costs several milliseconds to import.
    if name == "__version__":
        from importlib.metadata import PackageNotFoundError, version

        try:
            return version("ok")
        except PackageNotFoundError:  # run from a source tree that isn't installed
            return "unknown"
    raise AttributeError(f"module 'ok' has no attribute {name!r}")
