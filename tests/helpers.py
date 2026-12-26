import subprocess
import sys
import textwrap


def write(directory, files):
    for name, body in files.items():
        path = directory / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(body))


def run_ok(directory, *args, env=None):
    proc = subprocess.run(
        [sys.executable, "-m", "ok", *args],
        cwd=directory,
        capture_output=True,
        text=True,
        timeout=60,
        env={"NO_COLOR": "1", "PATH": "", **(env or {})},
    )
    return proc.returncode, proc.stdout + proc.stderr
