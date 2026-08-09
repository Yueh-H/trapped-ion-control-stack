"""Layout and splitter persistence for the Scan workspace."""

from __future__ import annotations

from PyQt6.QtWidgets import QVBoxLayout

from .scan_sections import ScanSectionBuilder


class ScanLayoutMixin:
    """Own widget composition without owning experiment or run state."""

    def _build(self) -> None:
        root = QVBoxLayout(self)
        pages = ScanSectionBuilder(self).build()
        input_page = pages.input_page
        evidence_page = pages.evidence_page

        self.input_parameters_page = input_page
        self.run_monitor_page = input_page
        self.evidence_page = evidence_page
        self.sections.addTab(input_page, "Input / Run / LivePoint")
        self.sections.addTab(evidence_page, "Evidence")
        self.sections.setCurrentWidget(input_page)
        root.addWidget(self.sections)
        self._last_profile_width = 320
        self._last_livepoint_width = 610
        self._restore_splitter_sizes()

    def _restore_splitter_sizes(self) -> None:
        self._last_profile_width = self._saved_pane_width(
            "scan/profile_pane_width", self._last_profile_width,
        )
        self._last_livepoint_width = self._saved_pane_width(
            "scan/livepoint_pane_width", self._last_livepoint_width,
        )
        raw = self.settings.value("scan/workspace_splitter_sizes")
        saved_sizes: list[int] = []
        if isinstance(raw, (list, tuple)):
            try:
                saved_sizes = [int(value) for value in raw]
            except (TypeError, ValueError):
                saved_sizes = []
        if len(saved_sizes) == 3:
            if saved_sizes[0] > 0:
                self._last_profile_width = saved_sizes[0]
            if saved_sizes[2] > 0:
                self._last_livepoint_width = saved_sizes[2]
        else:
            saved_sizes = [self._last_profile_width, 900, self._last_livepoint_width]
        self.workspace_splitter.setSizes(saved_sizes)
        self._update_pane_buttons()

    def _saved_pane_width(self, key: str, fallback: int) -> int:
        try:
            width = int(self.settings.value(key, fallback))
        except (TypeError, ValueError):
            return fallback
        return width if width > 0 else fallback

    def _workspace_splitter_moved(self, _position: int, _index: int) -> None:
        sizes = self.workspace_splitter.sizes()
        if sizes[0] > 0:
            self._last_profile_width = sizes[0]
            self.settings.setValue("scan/profile_pane_width", sizes[0])
        if sizes[2] > 0:
            self._last_livepoint_width = sizes[2]
            self.settings.setValue("scan/livepoint_pane_width", sizes[2])
        self._save_splitter_sizes()
        self._update_pane_buttons()

    def _profile_splitter_moved(self, position: int, index: int) -> None:
        self._workspace_splitter_moved(position, index)

    def _save_splitter_sizes(self) -> None:
        self.settings.setValue(
            "scan/workspace_splitter_sizes", self.workspace_splitter.sizes(),
        )

    def _update_pane_buttons(self) -> None:
        sizes = self.workspace_splitter.sizes()
        self.profile_toggle.setText("Hide Setup" if sizes[0] > 0 else "Show Setup")
        self.livepoint_toggle.setText("Hide LivePoint" if sizes[2] > 0 else "Show LivePoint")

    def toggle_profile_pane(self) -> None:
        sizes = self.workspace_splitter.sizes()
        if sizes[0] > 0:
            self._last_profile_width = sizes[0]
            self.settings.setValue("scan/profile_pane_width", sizes[0])
            sizes[1] += sizes[0]
            sizes[0] = 0
        else:
            target = max(260, self._last_profile_width)
            sizes[0] = target
            sizes[1] = max(0, sizes[1] - target)
        self.workspace_splitter.setSizes(sizes)
        self._profile_splitter_moved(0, 0)

    def toggle_livepoint_pane(self) -> None:
        sizes = self.workspace_splitter.sizes()
        if sizes[2] > 0:
            self._last_livepoint_width = sizes[2]
            self.settings.setValue("scan/livepoint_pane_width", sizes[2])
            sizes[1] += sizes[2]
            sizes[2] = 0
        else:
            target = max(310, self._last_livepoint_width)
            sizes[2] = target
            sizes[1] = max(0, sizes[1] - target)
        self.workspace_splitter.setSizes(sizes)
        self._workspace_splitter_moved(0, 2)


__all__ = ["ScanLayoutMixin"]
