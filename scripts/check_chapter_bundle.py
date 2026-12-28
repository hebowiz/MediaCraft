"""Windows release smoke test using only bundled programs and synthetic video."""

from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

import av

from mediacraft.chapters import service
from mediacraft.chapters.model import Chapter, SECOND
from mediacraft.composer import mux


def create_video(path: Path) -> None:
    with av.open(str(path), mode="w") as container:
        stream = container.add_stream("ffv1", rate=25)
        stream.width, stream.height, stream.pix_fmt = 64, 64, "yuv420p"
        for i in range(50):
            frame = av.VideoFrame(64, 64, "yuv420p")
            for plane in frame.planes:
                plane.update(bytes(plane.buffer_size))
            frame.pts = i
            for packet in stream.encode(frame):
                container.mux(packet)
        for packet in stream.encode():
            container.mux(packet)


def check() -> None:
    app = Path(__file__).resolve().parents[1] / "dist" / "MediaCraft" / "MediaCraft.exe"
    if not app.is_file():
        raise FileNotFoundError(app)
    folder = app.parent / "mkvtoolnix"
    expected = service.Tools(folder / "mkvextract.exe", folder / "mkvpropedit.exe")
    with TemporaryDirectory() as temp:
        root = Path(temp).resolve()
        movie = root / "配布 テスト.mkv"
        create_video(movie)
        # Reproduce PyInstaller's executable location with no user override.
        with patch.object(sys, "frozen", True, create=True), patch.object(sys, "executable", str(app)):
            if service.detect("") != expected or mux.tools("") != folder / "mkvmerge.exe":
                raise RuntimeError("The application did not select its bundled tools")
            snapshot = service.inspect(movie, "", (), 2 * SECOND)
        for items in [(Chapter(123, SECOND, "日本語 & Test"),), ()]:
            result = service.commit(service.prepare(snapshot, items, root / "backup"))
            if result.warning or result.snapshot.items != items:
                raise RuntimeError(f"Chapter verification failed: {result.warning}")
            snapshot = result.snapshot
    print("Bundled MKVToolNix detection, add, extract and clear passed.")


if __name__ == "__main__":
    check()
