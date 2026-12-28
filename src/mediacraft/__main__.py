from mediacraft.app.application import run
import sys


def main() -> int:
    if getattr(sys, "frozen", False) and sys.argv[1:2] == ["--mediacraft-composer"]:
        from mediacraft.composer.__main__ import main as composer_main
        sys.argv.pop(1)
        return composer_main()
    return run()


if __name__ == "__main__":
    raise SystemExit(main())
