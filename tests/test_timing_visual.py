"""Compare rendered video, including gaps and a non-zero physical reference."""
from mediacraft.chapters.model import MS, SECOND
from mediacraft.composer.existing import open_mkv, save_metadata
from test_composer_direct import cameras, editor, pytestmark, TOOLS
from test_export_integration import export


def test_visual(editor, qtbot, tmp_path):
    from mediacraft.composer.direct import Direct
    from test_composer_direct import Published

    w = editor
    pane = w.preview
    original = export(cameras(tmp_path, True).edit_chapter(SECOND), tmp_path/"source.mkv").path
    wait = lambda fn: qtbot.waitUntil(fn, timeout=20000)
    project = open_mkv(original, TOOLS)
    def pixels(project, cache):
        w.replace_project(project, None, {})
        pane.open(project, cache, 2)
        wait(lambda: not pane.locked)
        assert pane.ready, w.status.text()
        b = pane.player.channels.backend
        shots = []
        for pos in (2, 1, 4, .08, 5.92):
            pane.seek(pos)
            wait(lambda: (v := b.settled_position()) is not None and round(v*SECOND) == round(pos*SECOND))
            img = b.still()
            shots.append(tuple(img.pixelColor(x, 30).red() for x in (30, 220)))
        pane.dispose(clear=True)
        wait(lambda: b.media_released())
        return shots

    for ms in (400, -400):
        for c in project.clips[2:]:
            project = project.move(c.clip_id, ms*MS, False)
        a = pixels(project, Direct(project))
        project = save_metadata(project, TOOLS, tmp_path)
        dest = tmp_path/str(ms)
        dest.mkdir()
        c = pixels(project, Published(export(project, dest/"out.mkv")))
        print("preview vs remux", ms, a, c)
        assert a == c
        assert a[3 if ms>0 else 4][0] == a[3 if ms>0 else 4][1]
    w.new()
