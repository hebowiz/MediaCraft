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
