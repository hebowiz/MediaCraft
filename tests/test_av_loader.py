import subprocess
import sys


def test_first_import_is_safe_for_concurrent_media_workers():
    # A fresh interpreter is needed: other tests already import PyAV.
    result = subprocess.run(
        [sys.executable, "-c", """
import sys
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from mediacraft.media.av_loader import load_av
assert 'av' not in sys.modules
barrier = Barrier(4)
def worker(_):
    barrier.wait()
    av = load_av()
    assert av.error.InvalidDataError
    assert av.VideoFrame(16, 16, 'rgb24').width == 16
    return av
with ThreadPoolExecutor(max_workers=4) as pool:
    modules = list(pool.map(worker, range(4)))
assert all(module is modules[0] for module in modules)
"""],
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr
