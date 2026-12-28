import os
import subprocess
import sys
import textwrap


def write(directory, files):
    for name, body in files.items():
        path = directory / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(body))


def clean_env(**extra):
    """A bare environment for running ok in a subprocess, plus ``extra``.

    Windows needs SYSTEMROOT even so: without it Python can't load Winsock,
    and importing asyncio fails (WinError 10106).
    """
    env = {"NO_COLOR": "1", "PATH": ""}
    if "SYSTEMROOT" in os.environ:
        env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
    return {**env, **extra}


def run_ok(directory, *args, env=None):
    proc = subprocess.run(
        [sys.executable, "-m", "ok", *args],
        cwd=directory,
        capture_output=True,
        text=True,
        timeout=60,
        env=clean_env(**(env or {})),
    )
    return proc.returncode, proc.stdout + proc.stderr
