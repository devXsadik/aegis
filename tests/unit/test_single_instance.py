"""One pipeline per checkout: a second one gets the first one's pid and must exit."""
import subprocess
import sys
import textwrap
from pathlib import Path

from utils.system import single_instance

ROOT = Path(__file__).resolve().parents[2]


def test_second_pipeline_is_refused_and_lock_frees_when_holder_exits(tmp_path):
    holder = subprocess.Popen([sys.executable, "-c", textwrap.dedent(f"""
        import sys, time
        sys.path.insert(0, {str(ROOT)!r})
        from utils.system.single_instance import acquire
        assert acquire({str(tmp_path)!r}) is None
        print("locked", flush=True)
        time.sleep(30)
    """)], stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "locked"
        assert single_instance.acquire(tmp_path) == holder.pid          # refused, told who holds it
    finally:
        holder.kill()
        holder.wait()
    assert single_instance.acquire(tmp_path) is None                    # the OS dropped the dead holder's lock
    assert single_instance.holder_pid(single_instance.lock_path(tmp_path)) > 0
