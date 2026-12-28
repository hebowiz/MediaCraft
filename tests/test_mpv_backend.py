from pathlib import Path
import pytest

from mediacraft.player.mpv_backend import MpvBackend


class CommandRecorder:
    def __init__(self) -> None:
        self.commands: list[tuple[object, ...]] = []

    def command(self, *args: object) -> None:
        self.commands.append(args)


def test_single_track_probe_only_for_shorter_mkvmerge_video():
    backend = MpvBackend()
    backend._player = p = CommandRecorder()
    backend._loaded_id = backend._requested_id = 1
    p.demuxer_start_time = 0
    p.duration = 10
    tags = {"DURATION":"00:00:08.000000000"}
    p.track_list = [{"type":"video", "metadata":tags}, {"type":"audio"}]
    assert backend.channel_info() is None
    tags["_STATISTICS_WRITING_APP"] = "mkvmerge v99.0"
    assert backend.channel_info() == (p.track_list, 0)
    p.duration = 8
    assert backend.channel_info() is None


def test_screenshot_command_uses_extension_and_video_only_mode() -> None:
    backend = MpvBackend()
    player = CommandRecorder()
    backend._player = player
    output = Path("frame.png")

    backend.save_screenshot(output)
    backend.save_screenshot(Path("with-subs.jpg"), include_subtitles=True)

    assert player.commands == [
        ("screenshot-to-file", str(output), "video"),
        ("screenshot-to-file", "with-subs.jpg", "subtitles"),
    ]


@pytest.mark.parametrize("autoplay", [True, False])
def test_load_sets_playback_intent_before_asynchronous_open(autoplay):
    class LoadingPlayer(CommandRecorder):
        def command(self, *args):
            if not autoplay:
                assert self.pause is True
            assert args[0] == "loadfile", "seek is unavailable until loading finishes"
            self.pause = True  # The previous file can still report EOF.
            super().command(*args)

    backend = MpvBackend()
    player = LoadingPlayer()
    backend._player = player
    backend.load(Path("first.mp4"), autoplay=autoplay)
    assert player.pause is not autoplay
    assert player.commands == [("loadfile", "first.mp4", "replace")]
