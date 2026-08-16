"""Desktop application launcher, optionally with an in-process local API."""

from __future__ import annotations

import threading
from typing import Any

from PyQt6.QtWidgets import QApplication

from .api_client import ApiClient
from .main_window import ControlStudio

STYLE = """
QWidget { background: #f4f7fb; color: #1f2937; font-size: 13px; }
QMainWindow, QTabWidget::pane { background: #f4f7fb; }
#appTitle { font-size: 24px; font-weight: 700; color: #132238; }
#appSubtitle { color: #64748b; }
#analysisNotice { color: #64748b; background: #eef4fb; border: 1px solid #d5e2ef; border-radius: 6px; padding: 7px; }
#statusBadge { background: #d9f5ec; color: #087968; padding: 6px 11px; border-radius: 8px; font-weight: 600; }
QGroupBox { background: #ffffff; border: 1px solid #d7e0eb; border-radius: 8px; margin-top: 12px; padding-top: 12px; font-weight: 600; }
QGroupBox::title { subcontrol-origin: margin; left: 10px; padding: 0 5px; color: #425b78; background: #ffffff; }
QPushButton { background: #ffffff; color: #24364b; border: 1px solid #bdcad9; border-radius: 6px; padding: 7px 12px; }
QPushButton:hover { background: #eef4fb; border-color: #8ba4c0; }
QPushButton:pressed { background: #e2eaf4; }
QPushButton:disabled { color: #9aa8b8; background: #edf1f5; border-color: #dce3eb; }
#primaryButton { background: #0f8f80; border-color: #0f8f80; color: white; font-weight: 700; }
#primaryButton:hover { background: #0b796d; }
#globalStartButton { background: #0f8f80; border-color: #0f8f80; color: white; font-weight: 800; min-width: 76px; }
#globalStartButton:hover { background: #0b796d; }
#gracefulStopButton { background: #c62828; border-color: #a91f1f; color: white; font-weight: 800; min-width: 100px; }
#gracefulStopButton:hover { background: #a91f1f; border-color: #8f1919; }
#gracefulStopButton:pressed { background: #7f1515; }
#controlStatusBadge { background: #e8eef5; color: #425b78; padding: 6px 9px; border-radius: 6px; font-weight: 700; }
QLineEdit, QPlainTextEdit, QComboBox, QSpinBox, QDoubleSpinBox, QTableWidget {
  background: #ffffff; color: #1f2937; border: 1px solid #c7d2df; border-radius: 4px; padding: 4px;
  selection-background-color: #ccece7; selection-color: #12352f;
}
QLineEdit:focus, QPlainTextEdit:focus, QComboBox:focus, QSpinBox:focus, QDoubleSpinBox:focus, QTableWidget:focus {
  border: 1px solid #159b8a;
}
QHeaderView::section { background: #e9eff6; color: #425b78; padding: 6px; border: 0; border-right: 1px solid #cfdae6; border-bottom: 1px solid #cfdae6; }
QTableWidget { gridline-color: #e0e7ef; alternate-background-color: #f8fafc; }
QTabBar::tab { background: #e8eef5; color: #52677f; padding: 10px 18px; border: 1px solid #d2dce8; }
QTabBar::tab:hover { background: #f2f6fa; }
QTabBar::tab:selected { background: #ffffff; color: #172b44; border-bottom: 2px solid #12a594; font-weight: 600; }
QProgressBar { border: 1px solid #c7d2df; border-radius: 5px; text-align: center; background: #ffffff; color: #334155; }
QProgressBar::chunk { background: #20a897; }
QScrollBar:vertical { background: #eef2f7; width: 12px; margin: 0; }
QScrollBar::handle:vertical { background: #bdcad8; min-height: 24px; border-radius: 5px; }
QScrollBar:horizontal { background: #eef2f7; height: 12px; margin: 0; }
QScrollBar::handle:horizontal { background: #bdcad8; min-width: 24px; border-radius: 5px; }
QSplitter::handle { background: #d8e1ec; }
QSplitter::handle:hover { background: #8eabc8; }
QStatusBar { color: #64748b; background: #edf2f7; }
QToolTip { background: #ffffff; color: #1f2937; border: 1px solid #b9c7d6; }
"""


def run_gui(
    *,
    api_url: str,
    bearer_token: str | None = None,
    start_server: bool = False,
    server_host: str = "127.0.0.1",
    server_port: int = 8420,
    argv: list[str] | None = None,
) -> int:
    server: Any = None
    if start_server:
        from ..service import RunManager, make_server
        from ..service.parameter_workspace import default_parameter_workspace_path

        server = make_server(
            RunManager(source_commit="desktop-local"), host=server_host, port=server_port,
            parameter_workspace_path=default_parameter_workspace_path(),
        )
        threading.Thread(target=server.serve_forever, name="tisl-api", daemon=True).start()

    application = QApplication(argv or [])
    application.setStyle("Fusion")
    application.setApplicationName("TISL Control Studio")
    application.setOrganizationName("TISL")
    application.setStyleSheet(STYLE)
    window = ControlStudio(ApiClient(api_url, bearer_token=bearer_token))
    window.show()
    try:
        return int(application.exec())
    finally:
        if server is not None:
            server.shutdown()
            server.server_close()


__all__ = ["run_gui"]
