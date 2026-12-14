"""Initial desktop shell for DexScript AI."""
from __future__ import annotations

import os
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QAction, QFont
from PySide6.QtWidgets import (
    QComboBox, QFileDialog, QFormLayout, QFrame, QHBoxLayout, QLabel,
    QLineEdit, QMainWindow, QMessageBox, QPushButton, QPlainTextEdit,
    QListWidget, QTabWidget, QVBoxLayout, QWidget, QInputDialog,
)

from ..hardware import detect_hardware
from ..local_ai import LocalAIError, OllamaClient
from ..storage import ProjectStore, data_directory
from ..translation import TranslationUnavailable, available_languages, translate_text


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("DexScript AI")
        self.resize(1180, 780)
        self.hardware = detect_hardware()
        self.ai = OllamaClient()
        self.store = ProjectStore()
        self._build_ui()
        self._apply_theme()
        self.refresh_models()
        self.refresh_projects()

    def _build_ui(self):
        central = QWidget()
        root = QVBoxLayout(central)
        header = QHBoxLayout()
        brand = QLabel("DexScript AI")
        brand.setObjectName("brand")
        subtitle = QLabel("Offline-first code studio & language translator")
        subtitle.setObjectName("muted")
        header.addWidget(brand)
        header.addWidget(subtitle)
        header.addStretch()
        self.status = QLabel("LOCAL MODE")
        self.status.setObjectName("status")
        header.addWidget(self.status)
        root.addLayout(header)

        self.tabs = QTabWidget()
        self.tabs.addTab(self._dashboard_tab(), "Dashboard")
        self.tabs.addTab(self._code_tab(), "Code Studio")
        self.tabs.addTab(self._translator_tab(), "Translator")
        self.tabs.addTab(self._projects_tab(), "Projects")
        self.tabs.addTab(self._settings_tab(), "Settings")
        root.addWidget(self.tabs)
        self.setCentralWidget(central)

        file_menu = self.menuBar().addMenu("File")
        save_action = QAction("Export current code…", self)
        save_action.triggered.connect(self.export_code)
        file_menu.addAction(save_action)
        exit_action = QAction("Exit", self)
        exit_action.triggered.connect(self.close)
        file_menu.addAction(exit_action)

    def _panel(self, title: str, description: str = ""):
        panel = QFrame()
        panel.setObjectName("panel")
        layout = QVBoxLayout(panel)
        heading = QLabel(title)
        heading.setObjectName("heading")
        layout.addWidget(heading)
        if description:
            desc = QLabel(description)
            desc.setObjectName("muted")
            desc.setWordWrap(True)
            layout.addWidget(desc)
        return panel, layout

    def _dashboard_tab(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        panel, inner = self._panel("Welcome to DexScript AI", "Your workspace stays on this computer. Cloud services are not required.")
        inner.addWidget(QLabel("Choose Code Studio to work with scripts, or Translator for offline language translation."))
        layout.addWidget(panel)
        hardware = self.hardware
        panel, inner = self._panel("Hardware profile", "Detected automatically at startup.")
        rows = [
            ("Operating system", f"{hardware.os_name} {hardware.architecture}"),
            ("Processor", hardware.cpu),
            ("Logical processors", str(hardware.logical_cores)),
            ("Installed memory", f"{hardware.ram_gb} GB"),
            ("Free disk space", f"{hardware.free_disk_gb} GB"),
            ("Graphics", hardware.gpu),
            ("Adaptive profile", hardware.profile),
        ]
        for key, value in rows:
            line = QLabel(f"<b>{key}:</b> {value}")
            line.setTextFormat(Qt.TextFormat.RichText)
            inner.addWidget(line)
        note = QLabel(hardware.model_guidance)
        note.setObjectName("muted")
        note.setWordWrap(True)
        inner.addWidget(note)
        layout.addWidget(panel)
        layout.addStretch()
        return page

    def _code_tab(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        prompt_panel, prompt_layout = self._panel(
            "Describe what you want to build",
            "Generation uses a model running locally on this computer. No automatic cloud fallback.",
        )
        self.code_prompt = QPlainTextEdit()
        self.code_prompt.setPlaceholderText("Example: Create a PowerShell 5.1 script that checks domain computers for a specific application and exports the results to CSV.")
        self.code_prompt.setMaximumHeight(115)
        prompt_layout.addWidget(self.code_prompt)
        actions = QHBoxLayout()
        self.code_model = QComboBox()
        self.code_model.setMinimumWidth(220)
        actions.addWidget(QLabel("Local model"))
        actions.addWidget(self.code_model)
        generate = QPushButton("Generate locally")
        generate.clicked.connect(self.generate_code)
        actions.addWidget(generate)
        actions.addStretch()
        prompt_layout.addLayout(actions)
        layout.addWidget(prompt_panel)

        editor_panel, editor_layout = self._panel("Code workspace", "Generated code is never executed automatically.")
        self.code_editor = QPlainTextEdit()
        self.code_editor.setPlaceholderText("# Your code will appear here…")
        self.code_editor.setFont(QFont("Consolas", 10))
        editor_layout.addWidget(self.code_editor)
        bottom = QHBoxLayout()
        save_button = QPushButton("Save project")
        save_button.clicked.connect(self.save_project)
        bottom.addWidget(save_button)
        export_button = QPushButton("Export…")
        export_button.clicked.connect(self.export_code)
        bottom.addWidget(export_button)
        clear_button = QPushButton("Clear")
        clear_button.clicked.connect(self.clear_code)
        bottom.addWidget(clear_button)
        bottom.addStretch()
        editor_layout.addLayout(bottom)
        layout.addWidget(editor_panel, 1)
        return page

    def _translator_tab(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        panel, inner = self._panel("Offline Translator", "Translation runs locally when the required language packages are installed.")
        form = QFormLayout()
        self.source_lang = QComboBox()
        self.target_lang = QComboBox()
        langs = available_languages()
        if langs:
            for code in langs:
                self.source_lang.addItem(code.upper(), code)
                self.target_lang.addItem(code.upper(), code)
        else:
            self.source_lang.addItem("English (en)", "en")
            self.target_lang.addItem("Spanish (es)", "es")
        self.target_lang.setCurrentIndex(min(1, self.target_lang.count() - 1))
        form.addRow("From", self.source_lang)
        form.addRow("To", self.target_lang)
        inner.addLayout(form)
        self.translation_input = QPlainTextEdit()
        self.translation_input.setPlaceholderText("Enter text to translate…")
        self.translation_output = QPlainTextEdit()
        self.translation_output.setReadOnly(True)
        self.translation_output.setPlaceholderText("Translation appears here…")
        inner.addWidget(self.translation_input)
        translate_button = QPushButton("Translate offline")
        translate_button.clicked.connect(self.run_translation)
        inner.addWidget(translate_button)
        inner.addWidget(self.translation_output)
        layout.addWidget(panel, 1)
        return page

    def _projects_tab(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        panel, inner = self._panel("Local projects", "Projects are stored in a local SQLite database on this computer.")
        self.project_list = QListWidget()
        inner.addWidget(self.project_list)
        buttons = QHBoxLayout()
        refresh = QPushButton("Refresh")
        refresh.clicked.connect(self.refresh_projects)
        buttons.addWidget(refresh)
        open_button = QPushButton("Open selected")
        open_button.clicked.connect(self.open_project)
        buttons.addWidget(open_button)
        buttons.addStretch()
        inner.addLayout(buttons)
        open_folder = QPushButton("Open DexScript data folder")
        open_folder.clicked.connect(self.open_data_folder)
        inner.addWidget(open_folder)
        layout.addWidget(panel, 1)
        return page

    def _settings_tab(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        panel, inner = self._panel("Local AI settings", "Connect to an Ollama instance running on this computer. The default address is local-only.")
        form = QFormLayout()
        self.endpoint = QLineEdit("http://127.0.0.1:11434")
        form.addRow("Local endpoint", self.endpoint)
        inner.addLayout(form)
        refresh = QPushButton("Detect local models")
        refresh.clicked.connect(self.refresh_models)
        inner.addWidget(refresh)
        self.model_status = QLabel("Model status has not been checked.")
        self.model_status.setObjectName("muted")
        inner.addWidget(self.model_status)
        inner.addWidget(QLabel("For offline use, install the local model and its files before disconnecting from the internet."))
        layout.addWidget(panel)
        layout.addStretch()
        return page

    def refresh_models(self):
        self.ai = OllamaClient(self.endpoint.text().strip() if hasattr(self, "endpoint") else "http://127.0.0.1:11434")
        try:
            models = self.ai.models()
            self.code_model.clear()
            self.code_model.addItems(models)
            self.model_status.setText(f"Local AI available. {len(models)} model(s) detected.")
            self.status.setText("LOCAL AI READY")
        except LocalAIError as exc:
            self.code_model.clear()
            self.model_status.setText(str(exc))
            self.status.setText("LOCAL AI NOT DETECTED")

    def generate_code(self):
        prompt = self.code_prompt.toPlainText().strip()
        model = self.code_model.currentText().strip()
        if not prompt:
            QMessageBox.information(self, "DexScript AI", "Describe the script you want to create first.")
            return
        try:
            self.ai = OllamaClient(self.endpoint.text().strip())
            result = self.ai.generate(
                model,
                prompt,
                "You are DexScript AI, a careful programming assistant. Prefer Windows PowerShell 5.1 compatibility when the user asks for PowerShell unless another version is specified. Explain assumptions briefly. Never claim code was executed or tested unless it actually was.",
            )
            self.code_editor.setPlainText(result)
        except LocalAIError as exc:
            QMessageBox.warning(self, "Local AI unavailable", str(exc))

    def run_translation(self):
        try:
            result = translate_text(
                self.translation_input.toPlainText(),
                self.source_lang.currentData(),
                self.target_lang.currentData(),
            )
            self.translation_output.setPlainText(result)
        except TranslationUnavailable as exc:
            QMessageBox.information(self, "Offline translation unavailable", str(exc))

    def save_project(self):
        content = self.code_editor.toPlainText()
        if not content.strip():
            QMessageBox.information(self, "DexScript AI", "There is no code to save yet.")
            return
        name, accepted = QInputDialog.getText(self, "Save project", "Project name:")
        if accepted:
            project_id = self.store.save(name or "Untitled", "code", content)
            self.refresh_projects()
            QMessageBox.information(self, "Project saved", f"Saved local project #{project_id}.")

    def refresh_projects(self):
        if not hasattr(self, "project_list"):
            return
        self.project_list.clear()
        for project in self.store.list_projects():
            self.project_list.addItem(f"{project['id']} | {project['name']} | {project['kind']} | {project['updated_at']}")

    def open_project(self):
        item = self.project_list.currentItem()
        if item is None:
            return
        try:
            project_id = int(item.text().split("|", 1)[0].strip())
        except ValueError:
            return
        project = self.store.get(project_id)
        if project:
            self.code_editor.setPlainText(project["content"])
            self.tabs.setCurrentIndex(1)

    def export_code(self):
        path, _ = QFileDialog.getSaveFileName(
            self, "Export code", str(Path.home() / "script.ps1"),
            "PowerShell (*.ps1);;Python (*.py);;Batch (*.bat);;JavaScript (*.js);;All files (*.*)",
        )
        if path:
            Path(path).write_text(self.code_editor.toPlainText(), encoding="utf-8")
            QMessageBox.information(self, "Export complete", f"Saved to:\n{path}")

    def clear_code(self):
        self.code_editor.clear()

    def open_data_folder(self):
        folder = data_directory()
        if os.name == "nt":
            os.startfile(str(folder))
        else:
            QMessageBox.information(self, "Data folder", str(folder))

    def _apply_theme(self):
        self.setStyleSheet("""
            QMainWindow, QWidget { background: #111827; color: #e5e7eb; font-size: 10pt; }
            QMenuBar, QMenu { background: #172033; color: #e5e7eb; }
            QTabWidget::pane { border: 1px solid #263449; border-radius: 8px; }
            QTabBar::tab { background: #1b2638; padding: 11px 18px; margin: 3px; border-radius: 6px; }
            QTabBar::tab:selected { background: #334766; color: white; }
            QFrame#panel { background: #172033; border: 1px solid #263449; border-radius: 10px; padding: 10px; }
            QLabel#brand { font-size: 21pt; font-weight: 700; color: #ffffff; }
            QLabel#heading { font-size: 14pt; font-weight: 650; color: #ffffff; }
            QLabel#muted { color: #9ca3af; }
            QLabel#status { color: #86efac; font-weight: 700; padding: 7px; }
            QPlainTextEdit, QLineEdit, QComboBox, QListWidget { background: #0b1220; border: 1px solid #34445c; border-radius: 6px; padding: 8px; selection-background-color: #365a88; }
            QPushButton { background: #315d91; border: 0; border-radius: 6px; padding: 9px 14px; color: white; font-weight: 600; }
            QPushButton:hover { background: #3e73ad; }
            QPushButton:pressed { background: #24466e; }
        """)
