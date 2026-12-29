"""Keep physical track identity across a libmpv EDL reload."""
from dataclasses import replace

from mediacraft.player.channels import NS, identify


def segment(path, name, start, length):
    text = str(path)
    return (f"!track_meta,title={name};!no_chapters;"
            f"%{len(text.encode('utf8'))}%{text},{start/NS:.9f},{length/NS:.9f}")


class TimedInput:
    def __init__(self, path, plan, chapters, duration):
        self.path = path
        self.chapters = chapters
        self.duration = duration
        self.origin = plan.origin
        # One demux timeline per distinct correction. The physical reference
        # stays on mpv's original clock, including non-zero start PTS.
        self.delays = {t.index: plan.delay(t) for t in plan.tracks if t.selectable}
        self.groups = list(dict.fromkeys([0, *self.delays.values()]))
        if any(plan.delay(t) for t in plan.choices("video")):
            # As in Composer, let the reference video drive EDL seeks.
            self.groups = self.groups[1:] + [0]
        self.ids = {}

    def url(self):
        return "edl://" + ";!new_stream;".join(
            segment(self.path, f"mc{i}", self.origin - delta, round(self.duration * NS) + NS)
            for i, delta in enumerate(self.groups))

    def bind(self, plan, rows):
        observed = identify(rows)
        for t in plan.tracks:
            if t.selectable:
                group = self.groups.index(self.delays[t.index])
                matches = [r for r in observed if r.title == f"mc{group}" and r.selectable
                           and t.number and r.number == t.number and r.kind == t.kind and r.codec == t.codec]
                if len(matches) != 1:
                    raise ValueError("時間補正後のトラックを一意に確認できません。")
                self.ids[t.index] = matches[0].id

    def render(self, plan):
        def mapped(t):
            return replace(t, id=self.ids[t.index], start=t.start + plan.delay(t),
                           end=t.end + plan.delay(t)) if t and t.selectable else t
        inset = replace(plan.inset, track=mapped(plan.inset.track)) if plan.inset else None
        return replace(plan, tracks=tuple(map(mapped, plan.tracks)), reference=mapped(plan.reference),
                       display=mapped(plan.display), audio=mapped(plan.audio), inset=inset, timing=())


def reference_frame(path, plan, position):
    """Resolve a rebase to the last presentation timestamp at or before T."""
    from bisect import bisect_right
    from mediacraft.media.av_loader import load_av

    ref = plan.reference
    ns = max(ref.start, min(ref.end-1, round(position*NS) + plan.origin))
    times = ref.presentation
    if times and times[0] <= ns/NS <= times[-1]:
        return times[bisect_right(times, ns/NS)-1] - plan.origin/NS
    with load_av().open(str(path)) as media:
        stream = media.streams[ref.index]
        media.seek(int(ns / NS / stream.time_base), stream=stream)
        previous = None
        for frame in media.decode(stream):
            if frame.pts is None:
                continue
            current = round(frame.pts * frame.time_base * NS)
            if current > ns:
                break
            previous = current
        if previous is None:
            raise ValueError("変更後の基準映像の表示時刻を確認できません。")
        return (previous - plan.origin)/NS
