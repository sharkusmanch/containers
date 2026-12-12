"""`python -m gamelib`: logging set up before uvicorn starts (I3)."""
import os
import re
import subprocess
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
LINE = re.compile(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d{3} INFO gamelib\.api started: ", re.M)


def _env(tmp_path, **extra):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GAMELIB_")}
    env.update(GAMELIB_DB=str(tmp_path / "m.sqlite"), GAMELIB_PORT="0", GAMELIB_READ_TOKENS="read-secret-token",
               PYTHONPATH=str(ROOT), **extra)
    return env


def _serve(tmp_path, **extra) -> str:
    """Start the service, wait until uvicorn says it is up (or 20 s), stop it, return its stderr."""
    proc = subprocess.Popen([sys.executable, "-m", "gamelib"], cwd=tmp_path, env=_env(tmp_path, **extra),
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    lines, up = [], threading.Event()

    def read():
        for line in proc.stdout:
            lines.append(line)
            if "Application startup complete" in line:
                up.set()
    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    try:
        up.wait(20)
        proc.terminate()
        proc.wait(10)
        reader.join(5)
    finally:  # a timeout or failure above must never leave the server running
        proc.kill()
        proc.wait()
        reader.join(5)
        proc.stdout.close()
    return "".join(lines)


def test_the_service_logs_its_own_lines_and_uvicorns(tmp_path):
    out = _serve(tmp_path)
    assert LINE.search(out), out
    assert out.count("Application startup complete") == 1, out  # uvicorn's line, once: no double handler
    assert "read-secret-token" not in out


def test_the_log_level_can_be_raised(tmp_path):
    out = _serve(tmp_path, GAMELIB_LOG_LEVEL="warning")
    assert "Application startup complete" in out, out  # uvicorn keeps its own level
    assert not LINE.search(out), out


def test_an_unknown_log_level_stops_start_up(tmp_path):
    r = subprocess.run([sys.executable, "-m", "gamelib"], cwd=tmp_path, env=_env(tmp_path, GAMELIB_LOG_LEVEL="chatty"),
                       capture_output=True, text=True, timeout=30)
    assert r.returncode != 0
    assert "GAMELIB_LOG_LEVEL" in r.stderr
