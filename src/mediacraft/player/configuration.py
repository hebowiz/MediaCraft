"""Conversion between Plan and a validated, ID-independent playback state."""
from dataclasses import asdict, replace
import json
import math
import re

from mediacraft.player.channels import Inset, Strip

LIMIT = 256 * 1024


def require(condition):
    if not condition:
        raise ValueError("再生構成の値またはトラックの対応が不正です。")


def validate_preview(data):
    require(type(data) is dict)
    if not data:
        return
    require(data.keys() == {"large", "audio", "insets", "mixer"})
    require(isinstance(data["large"], str) and isinstance(data["audio"], str))
    require(isinstance(data["insets"], list) and len(data["insets"]) <= 1)
    for row in data["insets"]:
        require(type(row) is dict and row.keys() == {"clipId", "options"}
                and isinstance(row["clipId"], str) and type(row["options"]) is dict)
        item = Inset(None, **row["options"])
        require(item.corner in ("tl", "tr", "bl", "br", "custom")
                and all(type(x) in (float, int) and math.isfinite(x) for x in (item.x, item.y, item.percent))
                and 0 <= item.x <= 1 and 0 <= item.y <= 1 and 15 <= item.percent <= 55
                and type(item.border_enabled) is bool and type(item.border_width) is int
                and 1 <= item.border_width <= 4 and re.fullmatch("#[0-9a-fA-F]{6}", item.border_color))
    require(isinstance(data["mixer"], dict))
    for key, value in data["mixer"].items():
        require(isinstance(key, str) and type(value) is dict)
        strip = Strip(**value)
        require(all(type(v) is bool for v in (strip.enabled, strip.mute, strip.solo))
                and type(strip.gain) is int and -60 <= strip.gain <= 12
                and type(strip.pan) is int and -100 <= strip.pan <= 100)


def settings(plan, ids):
    insets = []
    if plan.inset:
        options = asdict(plan.inset)
        del options["track"]
        insets.append(dict(clipId=ids[plan.inset.track.index], options=options))
    mixer = {ids[t.index]: asdict(strip) for t, strip in zip(plan.choices("audio"), plan.mixer)}
    return dict(large=ids[plan.display.index], insets=insets, mixer=mixer,
                audio=ids[plan.audio.index] if plan.audio else "")


def apply(plan, ids, state, main, default_audio):
    validate_preview(state)
    tracks = {ids[t.index]: t for t in plan.tracks if t.selectable}
    ref = tracks[main]
    view = tracks.get(state.get("large"), ref)
    audio = tracks.get(state.get("audio"), tracks.get(default_audio))
    require(ref.kind == view.kind == "video" and (audio is None or audio.kind == "audio"))
    inset = None
    if state.get("insets"):
        row = state["insets"][0]
        mini = tracks.get(row["clipId"])
        if mini and mini != view and mini.kind == "video":
            inset = Inset(mini, **row["options"])
    mixer = state.get("mixer", {})
    strips = ()
    if mixer and any(key in tracks for key in mixer):
        strips = tuple(Strip(**mixer.get(ids[t.index], {"enabled": False})) for t in plan.choices("audio"))
    return replace(plan, reference=ref, display=view, audio=audio, inset=inset, mixer=strips)


def _unique(pairs):
    obj = dict(pairs)
    require(len(obj) == len(pairs))
    return obj


def decode(raw, tracks, *, with_timing=False):
    """Reject unknown fields and versions, including on replacement or deletion."""
    try:
        require(0 < len(raw) <= LIMIT)
        data = json.loads(raw.decode("utf8"), object_pairs_hook=_unique)
        version = data["schemaVersion"]
        if data["format"] != "MediaCraft" or type(version) is not int or version not in (1, 2):
            raise ValueError("未対応の再生構成です。")
        fields = {"format", "schemaVersion", "tracks", "referenceVideoUid", "layout", "audio"}
        require(data.keys() == (fields | {"timing"} if version == 2 else fields))
        delays = dict.fromkeys(tracks, 0)
        if version == 2:
            require(data["timing"].keys() == {"offsetNsByTrackUid"})
            rows = data["timing"]["offsetNsByTrackUid"]
            require(rows.keys() == tracks.keys())
            for uid, value in rows.items():
                require(type(value) is str and re.fullmatch(r"0|-?[1-9][0-9]{0,18}", value)
                        and -(2**63) <= int(value) < 2**63)
                delays[uid] = int(value)
            require(delays[data["referenceVideoUid"]] == 0)
        require(data["tracks"] == tracks)
        video = {uid for uid, t in tracks.items() if t["kind"] == "video"}
        sound = set(tracks) - video
        for uid in tracks:
            require(re.fullmatch("[1-9][0-9]{0,19}", uid) and int(uid) < 2**64)
        layout, audio = data["layout"], data["audio"]
        ref = data["referenceVideoUid"]
        require(layout.keys() == {"large", "insets"} and ref in video and layout["large"] in video)
        require(type(layout["insets"]) is list and len(layout["insets"]) <= 1)
        insets = []
        for row in layout["insets"]:
            require(row.keys() == {"trackUid", "options"} and row["trackUid"] in video
                    and row["trackUid"] != layout["large"])
            insets.append(dict(clipId=row["trackUid"], options=row["options"]))
        require(audio.keys() == {"selectedTrackUid", "mixerEnabled", "strips"})
        selected, enabled = audio["selectedTrackUid"], audio["mixerEnabled"]
        require(selected in sound if sound else selected is None)
        require(type(enabled) is bool and (not enabled or sound) and audio["strips"].keys() == sound)
        state = dict(large=layout["large"], insets=insets, audio=selected or "", mixer=audio["strips"])
        validate_preview(state)
        if not enabled:
            state["mixer"] = {}
        return (ref, state, delays) if with_timing else (ref, state)
    except (KeyError, TypeError, AttributeError, RecursionError, OverflowError,
            UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError("再生構成のJSONが不正です。") from exc


def encode(tracks, main, state, delays=None):
    validate_preview(state)
    selected = state["audio"]
    strips = state["mixer"]
    sounds = {k for k, v in tracks.items() if v["kind"] == "audio"}
    require(strips.keys() <= sounds)
    rows = [dict(trackUid=r["clipId"], options=r["options"]) for r in state["insets"]]
    audio = dict(selectedTrackUid=selected or None, mixerEnabled=bool(strips),
                 strips={k: asdict(Strip(**strips[k]) if k in strips else Strip(not strips and k == selected))
                         for k in sorted(sounds)})
    data = dict(format="MediaCraft", schemaVersion=1, tracks=tracks, referenceVideoUid=main,
                layout=dict(large=state["large"], insets=rows), audio=audio)
    if delays is not None:
        data.update(schemaVersion=2, timing=dict(offsetNsByTrackUid={k: str(v) for k,v in delays.items()}))
    raw = json.dumps(data, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")).encode()
    decode(raw, tracks)
    return raw


def composer_bytes(project, mapping, tracks, *, direct=False):
    keys = {row["clipId"]: row["uid"] for row in mapping}
    state = project.preview
    view = keys[state.get("large") or project.main]
    sound = state.get("audio") or project.default_audio
    selected = keys[sound] if sound else ""
    rows = [dict(clipId=keys[r["clipId"]], options=r["options"]) for r in state.get("insets", ())]
    strips = {keys[k]: value for k, value in state.get("mixer", {}).items()}
    delays = None
    if direct or project.target:
        delays = {keys[c.clip_id]: project.correction(c) if direct else 0 for c in project.active}
    return encode(tracks, keys[project.main], dict(large=view, audio=selected, insets=rows, mixer=strips), delays)
