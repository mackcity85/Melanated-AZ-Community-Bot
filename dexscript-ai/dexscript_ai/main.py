"""DexScript AI desktop entry point."""
from __future__ import annotations

import sys
from PySide6.QtWidgets import QApplication

from .ui import MainWindow


def main() -> int:
    app = QApplication(sys.argv)
    app.setApplicationName("DexScript AI")
    app.setOrganizationName("DexScript")
    window = MainWindow()
    window.show()
    return app.exec()
