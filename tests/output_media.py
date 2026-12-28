"""Only generate new synthetic files for opt-in output tests."""
from pathlib import Path
import subprocess


def sample(folder: Path, *, multi=False, duration=12):
    path = folder / ("同名 3+4.mkv" if multi else "同名 2+2.mkv")
    sources = [
        f"testsrc2=s=320x180:r=25:d={duration}",
        f"color=red:s=256x144:r=30:d={duration-2}",
    ]
    if multi:
        sources.append(f"color=blue:s=192x108:r=20:d={duration-3}")
    for freq in ([440, 880, 660, 220] if multi else [440, 880]):
        sources.append(f"sine=f={freq}:r=48000:d={duration-1},volume=0.04")
    args = ["ffmpeg", "-nostdin", "-v", "error"]
    for i, source in enumerate(sources):
        if multi:
            args.extend(["-itsoffset", str((.4, 0, 1.2, 0, .4, 1.2, 0)[i])])
        args.extend(["-f", "lavfi", "-i", source])
    for i in range(len(sources)):
        args.extend(["-map", str(i), f"-metadata:s:{i}", "title=同名"])
    if multi:
        args.extend(["-filter:v:2", r"select=not(mod(n\,2))+not(mod(n\,5))", "-fps_mode:v:2", "vfr"])
    subprocess.run([*args, "-c:v", "libx264", "-preset", "ultrafast", "-g", "30",
                    "-c:a", "flac", "-disposition:v:0", "default", path], check=True)
    return path


def high_resolution(folder, size, seconds):
    assert size in ("1920x1080", "3840x2160")
    # Reuse a six-second GOP-aligned motion pattern to keep generation bounded.
    seed = folder / "motion.mkv"
    target = folder / "three-video.mkv"
    ffmpeg = ["ffmpeg", "-nostdin", "-v", "error"]
    subprocess.run([*ffmpeg, "-f", "lavfi", "-i", f"testsrc2=s={size}:r=25:d=6",
                    "-c:v", "libx264", "-threads", "4", "-preset", "veryfast",
                    "-b:v", "10M", "-g", "25", "-bf", "0", seed], check=True)
    subprocess.run([*ffmpeg, "-stream_loop", "-1", "-i", seed, "-f", "lavfi",
                    "-i", "anullsrc=r=48000:cl=mono", "-t", str(seconds + 48),
                    *(["-map", "0:v"] * 3), *(["-map", "1:a"] * 3),
                    "-c:v", "copy", "-c:a", "flac", "-disposition:v:0", "default", target], check=True)
    return target
