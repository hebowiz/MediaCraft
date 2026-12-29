"""Open one existing MKV with a separate baseline for metadata-only saves."""
from dataclasses import replace
from hashlib import sha256
from pathlib import Path

from mediacraft.composer import mux
from mediacraft.composer.model import EditTarget, Project
from mediacraft.player import attachments, configuration


def open_mkv(path, directory, cancel=None):
    path = Path(path).resolve(strict=True)
    if path.suffix.lower() != ".mkv":
        raise ValueError("再編集するMKVを指定してください。")
    package = attachments.inspect(path, cancel=cancel)
    source = mux.inspect(path, directory, cancel, light=True, resolve_starts=True)
    if source.warning:
        raise ValueError(source.warning + " 元のチャプターを保護するため再編集できません。")
    if attachments.stamp(path) != package.identity:
        raise ValueError("読み込み中にMKVが変更されました。")
    project = Project().add(source)
    if not project.main:
        raise ValueError("基準にする映像が必要です。")
    keys = {str(c.track.uid): c.clip_id for c in project.clips}
    configuration.require(len(keys) == len(project.clips) and keys.keys() == package.tracks.keys())
    for track in source.tracks:
        uid = str(track.uid)
        configuration.require(package.numbers.get(track.number) == uid and package.tracks[uid]["kind"] == track.kind)
    values = dict.fromkeys(keys, 0)
    if package.raw:
        ref, state = configuration.decode(package.raw, package.tracks)
        preview = dict(large=keys[state["large"]], audio=keys.get(state["audio"], ""),
                       mixer={keys[k]: v for k, v in state["mixer"].items()},
                       insets=[dict(row, clipId=keys[row["clipId"]]) for row in state["insets"]])
        project = replace(project.rebase(keys[ref]), preview=preview)
    target = EditTarget(source.source_id, package.identity, sha256(package.raw or b"").hexdigest(), values)
    clips = tuple(replace(c, offset=project.physical(c) + values[str(c.track.uid)]) for c in project.clips)
    return replace(project, clips=clips, target=target)
