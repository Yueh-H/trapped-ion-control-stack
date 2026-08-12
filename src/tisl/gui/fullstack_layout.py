"""Widget composition for the Quantum Fullstack workspace."""

from __future__ import annotations

from PyQt6.QtWidgets import (
    QComboBox,
    QHBoxLayout,
    QLabel,
    QScrollArea,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from .defaults import DEFAULT_QASM
from .fullstack_sections import FullstackSectionBuilder


class FullstackLayoutMixin:
    """Build pages while leaving request and domain state to controller mixins."""
    def _build(self) -> None:
        root = QVBoxLayout(self)
        self._section_builder = FullstackSectionBuilder(
            self,
            default_qasm=DEFAULT_QASM,
        )
        context = QHBoxLayout()
        context.addWidget(QLabel("Device profile"))
        self.profile = QComboBox()
        self.profile.currentIndexChanged.connect(self._profile_changed)
        context.addWidget(self.profile, 1)
        self.profile_notice = QLabel("Synthetic reference context")
        self.profile_notice.setWordWrap(True)
        context.addWidget(self.profile_notice, 2)
        root.addLayout(context)

        backend_row = QHBoxLayout()
        backend_row.addWidget(QLabel("Execution backend"))
        self.backend = QComboBox()
        self.backend.setAccessibleName("Execution backend for SUBMIT CIRCUIT")
        self.backend.currentIndexChanged.connect(self._backend_changed)
        backend_row.addWidget(self.backend, 1)
        self.backend_notice = QLabel("Loading execution backends…")
        self.backend_notice.setWordWrap(True)
        backend_row.addWidget(self.backend_notice, 2)
        root.addLayout(backend_row)

        self.sections = QTabWidget()
        self.circuit_page = self._circuit_page()
        self.input_parameters_page = self._input_parameters_page()
        self.optimization_page = self._optimization_page()
        self.registry_page = self._registry_page()
        self.sections.addTab(self.input_parameters_page, "Input Parameters")
        self.sections.addTab(self.circuit_page, "Circuit")
        self.sections.addTab(self.optimization_page, "Optimization")
        self.sections.addTab(self.registry_page, "Device registry")
        self.sections.setCurrentWidget(self.input_parameters_page)
        # These pages are built by the same API-backed controller but mounted by
        # ControlStudio as first-class workspace tabs.
        self.automation_page = self._automation_page()
        self.automation_page.setObjectName("automationWorkspace")
        self.autocal_page = self._autocalibration_page()
        self.autocal_page.setObjectName("autocalWorkspace")
        self.sections_scroll = QScrollArea()
        self.sections_scroll.setObjectName("fullstackSectionsScroll")
        self.sections_scroll.setWidgetResizable(True)
        self.sections_scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        self.sections_scroll.setWidget(self.sections)
        self.sections_scroll.setMinimumHeight(300)
        root.addWidget(self.sections_scroll, 1)

    def _registry_page(self) -> QWidget:
        return self._section_builder.registry_page()

    def _input_parameters_page(self) -> QWidget:
        return self._section_builder.input_parameters_page()

    def _circuit_page(self) -> QWidget:
        return self._section_builder.circuit_page()

    def _optimization_page(self) -> QWidget:
        return self._section_builder.optimization_page()

    def _automation_page(self) -> QWidget:
        workspace = self._section_builder.automation_page()
        input_page = workspace.input_page
        self.automation_sections = workspace.sections
        self.automation_sections.setObjectName("automationSections")
        self.automation_sections.insertTab(0, input_page, "Input Parameters")
        self.automation_sections.setTabText(1, "Profile Plan")
        self.automation_input_page = input_page
        self.automation_sections.setCurrentWidget(input_page)
        return workspace.page

    def _autocalibration_page(self) -> QWidget:
        workspace = self._section_builder.autocalibration_page()
        input_page = workspace.input_page
        self.autocal_sections = workspace.sections
        self.autocal_sections.setObjectName("autocalSections")
        self.autocal_sections.insertTab(0, input_page, "Input Parameters")
        self.autocal_input_page = input_page
        self.autocal_sections.setCurrentWidget(input_page)
        return workspace.page


__all__ = ["FullstackLayoutMixin"]
