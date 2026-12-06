"""macOS update locks must not execute a legacy Intel Perl ahead of system Perl."""

import os
from pathlib import Path
import shlex
import subprocess

import pytest

MARKER_SH = Path(__file__).resolve().parents[3] / "scripts" / "desktop-update" / "marker.sh"


@pytest.mark.platforms("macos")
@pytest.mark.parametrize("probe", ["sidecar", "checkout"])
@pytest.mark.parametrize("held", [False, True])
def test_locks_use_system_perl_when_path_perl_is_unusable(tmp_path, probe, held):
    import fcntl

    legacy = tmp_path / "legacy"
    legacy.mkdir()
    invoked = tmp_path / "legacy-perl-invoked"
    perl = legacy / "perl"
    perl.write_text(
        f"#!/bin/sh\n: > {shlex.quote(str(invoked))}\nexit 97\n", encoding="utf-8"
    )
    perl.chmod(0o755)
    install = tmp_path / "install"
    (install / ".git").mkdir(parents=True)
    lock = install / ".git" / "hermes-update.lock" if probe == "checkout" else tmp_path / "marker.lock"
    command = "checkout_lock_held" if probe == "checkout" else f"exec 9>>{shlex.quote(str(lock))}; fd_flock 9 0"
    script = (
        f"log() {{ :; }}; INSTALL_ROOT={shlex.quote(str(install))}; "
        f". {shlex.quote(str(MARKER_SH))}; {command}"
    )
    with lock.open("w") as owner:
        if held:
            fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = subprocess.run(
            ["/bin/bash", "-c", script], capture_output=True, text=True, timeout=10,
            env={**os.environ, "PATH": f"{legacy}:/usr/bin:/bin:/usr/sbin:/sbin", "MARKER_LOCK_TOOL": "perl"},
            check=False,
        )
    expected = int(not held) if probe == "checkout" else int(held)
    assert result.returncode == expected, result.stderr
    assert not invoked.exists(), "The shadowed Perl must never be launched on macOS"
