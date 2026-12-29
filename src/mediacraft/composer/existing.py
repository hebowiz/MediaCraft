"""Open one existing MKV with a separate baseline for metadata-only saves."""
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
import json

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
        ref, state, values = configuration.decode(package.raw, package.tracks, with_timing=True)
        preview = dict(large=keys[state["large"]], audio=keys.get(state["audio"], ""),
                       mixer={keys[k]: v for k, v in state["mixer"].items()},
                       insets=[dict(row, clipId=keys[row["clipId"]]) for row in state["insets"]])
        project = replace(project.rebase(keys[ref]), preview=preview)
    target = EditTarget(source.source_id, package.identity, sha256(package.raw or b"").hexdigest(), values)
    clips = tuple(replace(c, offset=project.physical(c) + values[str(c.track.uid)]) for c in project.clips)
    project = replace(project, clips=clips, target=target)
    return replace(project, target=replace(target, playback_hash=playback_hash(project)))


def playback_hash(p):
    data = [p.main, p.preview, [(c.clip_id, c.offset) for c in p.clips]]
    return sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def output_reason(p):
    if not p.target:
        return "「MKVを再編集…」で保存先を開いてください。"
    if len(p.sources) != 1:
        return "外部素材の追加"
    if not p.editing_mkv or len(p.active) != len(p.sources[0].tracks) or len(p.clips) != len(p.active):
        return "トラック構成の変更"
    source = p.sources[0]
    for c, track in zip(p.clips, source.tracks, strict=True):
        if c.source_id != source.source_id or c.track != track:
            return "トラックの順序または構成の変更"
        name = track.title or f"{source.path.stem} · {track.index + 1}"
        if (c.name, c.language) != (name, track.language):
            return "トラック名または言語の変更"
    audio = [t for t in source.tracks if t.kind == "audio"]
    if audio and p.clip(p.default_audio).track != next((t for t in audio if t.default), audio[0]):
        return "既定音声の変更"
    return ""


def physical_chapters(p):
    start = p.clip(p.main).track.start
    return tuple(replace(c, start_ns=c.start_ns + start) for c in p.chapters)


def chapters_dirty(p):
    return p.editing_mkv and physical_chapters(p) != p.sources[0].chapters


def prepare_chapters(p, directory, root):
    from mediacraft.chapters import service
    from mediacraft.chapters.model import ChapterTimeline
    from mediacraft.media.av_loader import load_av
    from mediacraft.player.channels import tail_end
    from threading import Event

    source = p.sources[0]
    ref = p.clip(p.main).track
    with load_av().open(str(source.path)) as media:
        starts = tuple(round(c["start"] * c["time_base"] * 1e9) for c in media.chapters())
        end = tail_end(media, media.streams[ref.index], Event(), ref.start)
        timeline = ChapterTimeline(media.start_time * 1000, media.duration * 1000, ref.start,
                                   end - ref.start, ref.index)
    snap = service.inspect(source.path, directory, starts, timeline.duration_ns, timeline)
    editable, outside = timeline.split(physical_chapters(p))
    if snap.identity != p.target.identity or snap.physical(snap.items) != source.chapters:
        raise ValueError("チャプターの読み込み後にファイルが変更されました。")
    if outside != snap.outside:
        raise ValueError("範囲外のチャプターが変更されています。基準映像を切り替えてください。")
    return service.prepare(snap, editable, root / "chapter-recovery")


def save_metadata(p, directory, root, chapters=False):
    """After reader release. No retry, including on post-write verification errors."""
    from mediacraft.chapters import service

    if reason := output_reason(p):
        raise ValueError(reason + "。再生設定を保存できません。")
    s = p.sources[0]
    s.check()
    before = attachments.inspect(s.path)
    if (before.identity != p.target.identity or sha256(before.raw or b"").hexdigest() != p.target.attachment_hash
            or mux.sample_hash(s.path) != s.sample):
        raise ValueError("対象MKVまたは保存済み設定が変わりました。開き直してください。")
    mapping = []
    for c in p.active:
        uid = str(c.track.uid)
        configuration.require(before.numbers.get(c.track.number) == uid and before.tracks[uid]["kind"] == c.track.kind)
        mapping.append(dict(clipId=c.clip_id, uid=uid))
    configuration.require(len(mapping) == len(before.tracks) and {r["uid"] for r in mapping} == before.tracks.keys())
    if chapters:
        job = prepare_chapters(p, directory, root)
        saved = service.commit(job)
        identity = saved.snapshot.identity
        values, raw = p.target.saved_ns, before.raw
        s = replace(s, chapters=physical_chapters(p))
    else:
        raw = configuration.composer_bytes(p, mapping, before.tracks, direct=True)
        _, _, values = configuration.decode(raw, before.tracks, with_timing=True)
        job = attachments.prepare(s.path, before, raw, False, directory, root / "configuration-recovery")
        identity = attachments.commit(job).identity
    try:
        updated = replace(s, size=identity[2], modified=identity[3], sample=mux.sample_hash(s.path),
                          digest="", tracks=tuple(replace(t, packets=0, signature="") for t in s.tracks))
        if attachments.stamp(s.path) != identity:
            raise ValueError("検証後にMKVが変更されました。")
        target = EditTarget(s.source_id, identity, sha256(raw or b"").hexdigest(), values,
                            p.target.playback_hash if chapters else playback_hash(p))
        clips = tuple(replace(c, track=t) for c,t in zip(p.clips, updated.tracks, strict=True))
        return replace(p, target=target, sources=(updated,), clips=clips)
    except Exception as exc:
        raise service.WriteUnknown(f"保存後の再読み込みに失敗しました。{exc}") from exc
