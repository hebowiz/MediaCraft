"""Standalone editor entry point. The normal player owns no preview widgets."""
import os
from queue import SimpleQueue
import sys
from threading import Thread

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication

from mediacraft.app.application import create_application
from mediacraft.app.logging_config import configure_logging, install_exception_hook
from mediacraft.composer.window import Composer


def listen(commands):
    buffer = b""
    while block := os.read(0, 4096):
        buffer += block
        while b"\n" in buffer:
            command, buffer = buffer.split(b"\n", 1)
            commands.put(command.strip())
    commands.put(b"close")


def main():
    app = create_application([])
    app.setApplicationName("MediaCraftComposer")
    configure_logging()
    install_exception_hook()
    managed = sys.argv[1:2] == ["--managed"]
    editor = Composer(sys.argv[2] if managed and len(sys.argv) > 2 else "")
    editor.show()
    if managed:
        commands = SimpleQueue()
        Thread(target=listen, args=(commands,), daemon=True).start()

        def poll():
            while not commands.empty():
                command = commands.get()
                modal = QApplication.activeModalWidget()
                target = modal or editor
                if editor.isMinimized():
                    editor.showNormal()
                target.raise_()
                target.activateWindow()
                if command == b"close":
                    if modal or not editor.close():
                        if sys.stdout:
                            print("cancel", flush=True)
                    return

        timer = QTimer(editor, interval=100)
        timer.timeout.connect(poll)
        timer.start()
        print("ready", flush=True)
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
