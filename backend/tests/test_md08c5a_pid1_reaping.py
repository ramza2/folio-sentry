"""MD08C5-A: narrowly scoped PID1 zombie reaping; no live KIS or DB."""
from __future__ import annotations

import subprocess
import sys
import textwrap

import pytest


@pytest.mark.skipif(sys.platform != "linux", reason="Linux /proc and child subreaper")
def test_pid1_reaps_only_adopted_worker_group_zombies():
    # A separate process acts as a subreaper to emulate PID1 adoption.
    # No host/global subreaper changes, no Docker or external APIs.
    script = textwrap.dedent("""
        import ctypes
        import os
        import signal
        import sys
        import time
        from pathlib import Path
        from app import md08_process_isolation as iso

        libc = ctypes.CDLL("libc.so.6", use_errno=True)
        assert libc.prctl(36, 1, 0, 0, 0) == 0  # PR_SET_CHILD_SUBREAPER
        iso._is_pid_namespace_init = lambda: True

        other = os.fork()
        if other == 0:
            os._exit(17)
        try:
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                fields = Path(f"/proc/{other}/stat").read_text().rsplit(")", 1)[1].split()
                if fields[0] == "Z":
                    break
                time.sleep(0.01)
            else:
                raise AssertionError("unrelated child did not become zombie")

            worker = (
                "import os,signal,time\\n"
                "r,w=os.pipe()\\n"
                "if os.fork()==0:\\n"
                " os.close(r)\\n"
                " signal.signal(signal.SIGTERM,signal.SIG_IGN)\\n"
                " print(os.getpid(),flush=True)\\n"
                " os.write(w,b'x'); os.close(w)\\n"
                " time.sleep(8); os._exit(0)\\n"
                "os.close(w); assert os.read(r,1)==b'x'; os.close(r)\\n"
                "os._exit(23)\\n"
            )
            result = iso.run_with_hard_timeout(
                [sys.executable, "-c", worker],
                hard_timeout_seconds=4, term_grace_seconds=0.2,
                kill_wait_seconds=3,
            )
            assert result.exit_code == 23, result
            assert result.child_exited and result.process_group_exited
            assert result.kill_sent
            orphan = int(result.stdout.strip())
            assert not Path(f"/proc/{orphan}").exists()
            # The unrelated zombie must remain owned by its original caller.
            waited, status = os.waitpid(other, os.WNOHANG)
            assert waited == other and os.waitstatus_to_exitcode(status) == 17
        finally:
            try:
                os.waitpid(other, os.WNOHANG)
            except ChildProcessError:
                pass
    """)
    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 0, result.stderr


def test_non_init_does_not_reap_unrelated_children(monkeypatch):
    from app import md08_process_isolation as iso

    monkeypatch.setattr(iso, "_is_pid_namespace_init", lambda: False)

    def forbidden(*args, **kwargs):
        raise AssertionError("non-init must not reap adopted children")

    monkeypatch.setattr(iso, "_reap_adopted_group_zombies", forbidden)
    result = iso.run_with_hard_timeout(
        [sys.executable, "-c", "raise SystemExit(19)"],
        hard_timeout_seconds=3,
    )
    assert result.exit_code == 19
    assert result.child_exited and result.process_group_exited
