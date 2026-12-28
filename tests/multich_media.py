"""Synthetic, numbered, two-colour MKVs. Requires a drawtext-enabled FFmpeg."""
from pathlib import Path
import subprocess


def make_movie(folder: Path, *, vfr=False, large=False, origin=0):
    movie = folder / f"CH-{vfr}-{large}-{origin}.mkv"
    subtitles = folder / "sample.srt"
    subtitles.write_text("1\n00:00:00,500 --> 00:00:02,500\nCaption\n", encoding="utf8")
    args = ["ffmpeg", "-v", "error", "-y"]
    for color, size, fps, duration in [
        ("red", "3840x2160" if large else "640x360", 25, 6), ("blue", "320x240", 15, 3)
    ]:
        source = (f"color={color}:size={size}:rate={fps}:d={duration},"
                  "drawtext=font=Arial:text='%{n} %{pts}':x=16:y=h/2:fontsize=22:fontcolor=white")
        if vfr and color == "red":
            source += r",select=not(mod(n\,2))+not(mod(n\,5))"
        args += ["-f", "lavfi", "-i", source]
    args += ["-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=7",
             "-f", "lavfi", "-i", "sine=frequency=880:sample_rate=44100:duration=3",
             "-i", str(subtitles), "-map", "0:v", "-map", "2:a", "-map", "1:v",
             "-map", "3:a", "-map", "4:s", "-filter:v:1", "setpts=PTS+1/TB",
             "-filter:a:1", "asetpts=PTS+1/TB", "-ac:a:1", "2",
             "-c:v", "libx264", "-preset", "ultrafast", "-threads:v", "3",
             "-g", "25", "-fps_mode", "vfr", "-c:a", "flac", "-c:s", "srt",
             "-metadata:s:v:0", "title=Camera A", "-metadata:s:a:1", "language=jpn",
             "-output_ts_offset", str(origin), str(movie)]
    subprocess.run(args, check=True)
    return movie
