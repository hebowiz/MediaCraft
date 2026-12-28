"""Prepare a destination before confirmation and publish only verified packages."""
from dataclasses import dataclass
import os
from pathlib import Path
import stat


def identity(path):
    st = path.lstat()
    if (not stat.S_ISREG(st.st_mode) or path.is_symlink()
            or getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError(f"通常のファイルを指定してください。{path}")
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


@dataclass(frozen=True)
class Destination:
    path: Path
    previous: tuple | None
    parent_id: tuple

    @classmethod
    def inspect(cls, project, path):
        path = Path(path)
        if (not path.name or path.suffix.lower() != ".mkv" or path.is_reserved()
                or (path.drive and not path.is_absolute())
                or any(c in path.name for c in '<>:"|?*') or path.name != path.name.strip()):
            raise ValueError("出力ファイル名には拡張子 .mkv を指定してください。")
        parent = path.parent.resolve(strict=True)
        if not parent.is_dir():
            raise ValueError("保存先のフォルダーを確認してください。")
        path = parent / path.name
        folder = parent.stat()
        try:
            previous = identity(path)
        except FileNotFoundError:
            previous = None
        for source in project.sources:
            if source.path == path or (previous and source.path.exists() and source.path.samefile(path)):
                raise ValueError("入力素材と同じファイルには出力できません。")
        return cls(path, previous, (folder.st_dev, folder.st_ino))

    def check(self, project, overwrite):
        if self.previous and not overwrite:
            raise ValueError("既存ファイルの上書きには確認が必要です。")
        if self != Destination.inspect(project, self.path):
            raise ValueError("確認後に保存先が変わりました。出力先を選び直してください。")

    def publish(self, staged):
        # Never replace a file that appeared after a new name was chosen.
        if self.previous:
            os.replace(staged, self.path)
        elif os.name == "nt":
            os.rename(staged, self.path)
        else:
            os.link(staged, self.path)


@dataclass(frozen=True)
class ExportResult:
    path: Path
    mapping: list
    size: int
    verification_seconds: float
    timestamps: int
