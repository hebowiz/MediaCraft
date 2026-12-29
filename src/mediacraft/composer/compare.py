"""Short-lived, PTS-indexed PiP frames for paused timeline adjustments."""
from collections import OrderedDict
import ctypes
from fractions import Fraction

from PySide6.QtGui import QColor, QImage, QPainter

from mediacraft.media.av_loader import load_av
from mediacraft.player.channels import inset_rect, NS
from mediacraft.composer.direct import input_start


class Comparison:
    """Cache only the moving camera. Leave the reference video paused in mpv."""

    def __init__(self):
        self.frames = OrderedDict()
        self.buffer = None
        self.pts = None

    def read(self, project, key, instant, size):
        clip = project.clip(key)
        source = project.source(clip.source_id)
        source.check()
        pts = instant + input_start(project, clip)
        # overlay framesync selects the most recent PTS at or before T.
        for (camera, start, end, dims), image in self.frames.items():
            if camera == key and dims == size and start <= pts < end:
                return start, image
        with load_av().open(str(source.path)) as media:
            stream = media.streams[clip.track.index]
            stream.thread_type = "AUTO"
            stream.thread_count = 4
            # Seek a little earlier to retain neighbouring frames for nudges.
            seek = max(clip.track.start, pts - NS // 6)
            media.seek(int(Fraction(seek, NS) / stream.time_base), stream=stream)
            previous = None
            result = None
            for n, frame in enumerate(media.decode(stream)):
                if frame.pts is None or n > 480:
                    break
                now = round(frame.pts * frame.time_base * NS)
                if previous is not None:
                    start, old = previous
                    if start <= pts < now or start >= pts - NS // 6:
                        raw = old.reformat(width=size[0], height=size[1], format="bgra")
                        plane = raw.planes[0]
                        image = QImage(bytes(plane), *size, plane.line_size, QImage.Format.Format_RGB32).copy()
                        self.frames[key, start, now, size] = image
                        while len(self.frames) > 24:
                            self.frames.popitem(last=False)
                        if start <= pts < now:
                            result = (start, image)
                if now > pts + NS // 10:
                    break
                previous = now, frame
            return result

    def show(self, p, plan, result):
        pts, image = result
        ref, inset = plan.reference, plan.inset
        d = p.osd_dimensions
        sx = (d["w"] - d["ml"] - d["mr"]) / ref.width
        sy = (d["h"] - d["mt"] - d["mb"]) / ref.height
        x, y, w, h = inset_rect(ref, inset)
        if min(sx, sy) <= 0:
            return
        target = image.scaled(max(1, round(w*sx)), max(1, round(h*sy)))
        if inset.border_enabled:
            painter = QPainter(target)
            color = QColor(inset.border_color)
            bw = max(1, round(inset.border_width*sx))
            for i in range(bw):
                painter.setPen(color)
                painter.drawRect(target.rect().adjusted(i, i, -1-i, -1-i))
            painter.end()
        buf = ctypes.create_string_buffer(bytes(target.bits()))
        p.overlay_add(42, round(d["ml"] + x*sx), round(d["mt"] + y*sy),
                      "&" + str(ctypes.addressof(buf)), 0, "bgra",
                      target.width(), target.height(), target.bytesPerLine())
        self.buffer = buf
        self.pts = pts

    def hide(self, p):
        if self.buffer is not None:
            p.command("overlay-remove", 42)
            self.buffer = self.pts = None
