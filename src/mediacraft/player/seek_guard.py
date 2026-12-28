"""Correlate mpv's unnumbered SEEK/PLAYBACK_RESTART events with the latest command."""
from bisect import bisect_left


class SeekGuard:
    MARKER = "mediacraft-seek"

    def __init__(self):
        self.serial = 0
        self._marker = self._started = self._completed = 0
        self.reset()

    def reset(self):
        self.pending = 0
        self.target = self.before = None
        self.steps = 0

    def begin(self, player, target=None):
        self.reset()
        self.serial += 1
        self.pending = self.serial
        self.target = target
        # The client message and playback notifications share mpv's event queue.
        # A delayed restart already in the queue cannot acknowledge this request.
        player.command("script-message", self.MARKER, str(self.serial))

    def marker(self, token):
        if token == str(self.serial).encode():
            self._marker = self.serial

    def seeking(self):
        self._started = self._marker

    def restarted(self):
        self._completed = self._started

    def step(self, before, count):
        # Forward frame-step can present a frame without a SEEK event.
        self.reset()
        self.before, self.steps = before, count

    @staticmethod
    def index(times, value):
        i = bisect_left(times, value - 1e-6)
        if i < len(times) and abs(times[i]-value) <= 1e-6:
            return i
        return None

    def accepts(self, position, paused, plan):
        if self.pending and self._completed != self.pending:
            return False
        if self.steps and (not paused or (position-self.before)*self.steps <= 0):
            return False
        if paused and plan and plan.reference:
            # Reuse only the packet PTS already measured by the MKV probe.
            # Beyond this window we have no independent timestamp index.
            times = plan.reference.presentation
            origin = plan.origin / 1e9
            current = position + origin
            if times and times[0] <= current <= times[-1]:
                if self.index(times, current) is None:
                    return False
            if self.target is not None and self.index(times, self.target + origin) is not None:
                if abs(position - self.target) > 1e-6:
                    return False
            if self.steps:
                start = self.index(times, self.before + origin)
                if start is not None and 0 <= start+self.steps < len(times):
                    if abs(current - times[start+self.steps]) > 1e-6:
                        return False
        return True
