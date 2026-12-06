"""Fluent dialog for reviewing a snapshot against local files."""

from collections.abc import Callable
from html import escape
from pathlib import Path

from PySide6.QtCore import QModelIndex, Qt, Signal
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QSizePolicy,
    QStackedWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import (
    BodyLabel,
    FluentStyleSheet,
    MessageBox,
    PlainTextEdit,
    PrimaryPushButton,
    PushButton,
    SegmentedWidget,
    SingleDirectionScrollArea,
    TitleLabel,
)

from pylizlib.core.os.snap import (
    SnapshotComparisonReport,
    SnapshotDiffStatus,
    SnapshotFileComparison,
    SnapshotModifiedFile,
)

from .tables import FluentColumnWeightedTableWidget, FluentTableOptions
from .text_diff import AlignedTextDiffDialog


class SnapshotComparisonDialog(QDialog):
    """Show a comparison report and emit requests to inspect modified files.

    The dialog only presents the report. The application remains responsible
    for preparing comparisons and handling the accepted update action.
    """

    file_diff_requested = Signal(str, object)

    def __init__(
        self,
        report: SnapshotComparisonReport,
        parent: QWidget,
        *,
        snapshot_path: Path,
        translate: Callable[[str], str] = str,
        table_options: FluentTableOptions | None = None,
        table_widget_type: type[FluentColumnWeightedTableWidget] = FluentColumnWeightedTableWidget,
        size: tuple[int, int] = (900, 600),
    ):
        """Build the report view with optional translation and table defaults.

        Args:
            report: File changes prepared by pylizlib's snapshot comparison API.
            parent: Parent widget for the dialog.
            snapshot_path: Location of the stored snapshot shown in the summary.
            translate: Translator for dialog labels and messages.
            table_options: Optional shared table appearance and behavior.
            table_widget_type: Fluent table class used for each change list.
            size: Initial dialog width and height in pixels.

        Raises:
            ValueError: If either dimension in ``size`` is not positive.
        """
        if size[0] <= 0 or size[1] <= 0:
            raise ValueError("Dialog dimensions must be positive.")

        super().__init__(parent)
        self._translate = translate
        self._snapshot_path = snapshot_path
        self._table_options = table_options
        self._table_widget_type = table_widget_type
        self.setWindowTitle(translate("Update / Compare"))
        self.resize(*size)
        FluentStyleSheet.DIALOG.apply(self)

        self._modified_files: list[tuple[str, SnapshotModifiedFile]] = []
        self._diff_loading = False
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 20)
        self._add_summary(layout, report)
        self._add_warnings(layout, report)
        self._add_change_tabs(layout, report)
        self._add_actions(layout)

        self._modified_table.doubleClicked.connect(self._open_file)
        self._modified_table.itemSelectionChanged.connect(self._refresh_details_button)
        self._tabs.currentItemChanged.connect(self._refresh_details_button)
        self._refresh_details_button()

    def _add_summary(self, layout: QVBoxLayout, report: SnapshotComparisonReport) -> None:
        name = TitleLabel(report.snapshot_name, self)
        name.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(name)
        margins = layout.contentsMargins()
        summary_width = self.width() - margins.left() - margins.right()
        layout.addWidget(self._comparison_paths(report, summary_width))

    def _add_warnings(self, layout: QVBoxLayout, report: SnapshotComparisonReport) -> None:
        errors = [f"{folder.local_path}\n{folder.error}" for folder in report.associations if folder.error]
        if errors:
            warning = PlainTextEdit(self)
            warning.setReadOnly(True)
            warning.setMaximumHeight(105)
            warning.setPlainText(self._translate("Some folders could not be compared.") + "\n\n" + "\n\n".join(errors))
            layout.addWidget(warning)

    def _add_change_tabs(self, layout: QVBoxLayout, report: SnapshotComparisonReport) -> None:
        layout.addSpacing(12)
        self._tabs = SegmentedWidget(self)
        pages = QStackedWidget(self)
        pages_by_key: dict[str, QWidget] = {}
        for key, label in (
            ("added", self._translate("Added files")),
            ("modified", self._translate("Modified files")),
            ("removed", self._translate("Removed files")),
        ):
            page = QWidget(pages)
            page_layout = QVBoxLayout(page)
            if key == "modified":
                rows = [(folder, entry) for folder in report.associations for entry in folder.modified]
                self._modified_files = [(folder.folder_id, entry) for folder, entry in rows]
                table = self._table(
                    [
                        (
                            str(folder.local_path),
                            entry.relative_path,
                            f"{entry.snapshot_size_bytes} → {entry.local_size_bytes}",
                        )
                        for folder, entry in rows
                    ],
                    page,
                )
                self._modified_table = table
            else:
                entries = [(str(folder.local_path), entry.relative_path, str(entry.size_bytes)) for folder in report.associations for entry in (folder.added if key == "added" else folder.removed)]
                table = self._table(entries, page)

            page_layout.addWidget(table)
            pages.addWidget(page)
            pages_by_key[key] = page
            self._tabs.addItem(key, f"{label} ({table.rowCount()})")

        self._tabs.currentItemChanged.connect(lambda key: pages.setCurrentWidget(pages_by_key[key]))
        self._tabs.setCurrentItem("added")
        layout.addWidget(self._tabs)
        layout.addWidget(pages, 1)

    def _add_actions(self, layout: QVBoxLayout) -> None:
        buttons = QHBoxLayout()
        buttons.addStretch()
        close = PushButton(self._translate("Close"), self)
        close.clicked.connect(self.reject)
        close.setDefault(True)
        close.setFocus()
        self.details_button = PushButton(self._translate("View file differences"), self)
        self.details_button.setAutoDefault(False)
        self.details_button.clicked.connect(self._open_selected_file)
        self.update_button = PrimaryPushButton(self._translate("Update with local"), self)
        self.update_button.setAutoDefault(False)
        self.update_button.clicked.connect(self.accept)
        buttons.addWidget(close)
        buttons.addWidget(self.details_button)
        buttons.addWidget(self.update_button)
        layout.addLayout(buttons)

    def _comparison_paths(self, report: SnapshotComparisonReport, width: int) -> QWidget:
        translate = self._translate
        lines = [
            translate("The changes below show how the local files differ from the stored snapshot."),
            "",
            *(translate("{path} (local path)").format(path=path) for path in dict.fromkeys(folder.local_path for folder in report.associations)),
            translate("{path} (snapshot path)").format(path=self._snapshot_path),
        ]

        summary = SingleDirectionScrollArea(self)
        summary.setWidgetResizable(True)
        summary.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        body = BodyLabel("\n".join(lines), summary)
        body.setTextFormat(Qt.TextFormat.PlainText)
        body.setWordWrap(True)
        body.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        body.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        body.setContentsMargins(0, 0, 14, 0)
        summary.setWidget(body)
        summary.enableTransparentBackground()
        summary.setFixedHeight(min(126, body.heightForWidth(width)))
        return summary

    def _table(self, rows: list[tuple[str, str, str]], parent: QWidget) -> FluentColumnWeightedTableWidget:
        table = self._table_widget_type(
            parent,
            column_weights=(0.40, 0.44, 0.16),
            options=self._table_options,
        )
        table.setColumnCount(3)
        table.setHorizontalHeaderLabels(
            [
                self._translate("Local folder"),
                self._translate("Relative file path"),
                self._translate("Size (bytes)"),
            ]
        )
        table.setRowCount(len(rows))
        for row, values in enumerate(rows):
            for column, value in enumerate(values):
                item = QTableWidgetItem(value)
                item.setToolTip(f"<qt>{escape(value)}</qt>")
                table.setItem(row, column, item)
        return table

    def _refresh_details_button(self) -> None:
        self.details_button.setEnabled(not self._diff_loading and self._tabs.currentRouteKey() == "modified" and self._modified_table.selectionModel().hasSelection())

    def _open_selected_file(self) -> None:
        selected = self._modified_table.selectionModel().selectedRows()
        if selected:
            self._open_file(selected[0])

    def _open_file(self, index: QModelIndex) -> None:
        if not self._diff_loading and index.isValid():
            folder_id, entry = self._modified_files[index.row()]
            self.file_diff_requested.emit(folder_id, entry)

    def set_file_diff_loading(self, loading: bool) -> None:
        """Disable update while an application prepares the selected file diff."""
        self._diff_loading = loading
        text = "Loading file differences…" if loading else "View file differences"
        self.details_button.setText(self._translate(text))
        self.update_button.setEnabled(not loading)
        self._refresh_details_button()

    def finish_file_diff(self) -> None:
        """Re-enable actions after the application finishes loading a file diff."""
        self.set_file_diff_loading(False)

    def show_file_diff(self, comparison: SnapshotFileComparison) -> None:
        """Show aligned text rows or a message explaining why they are unavailable."""
        if not self.isVisible():
            return
        if comparison.status == SnapshotDiffStatus.TEXT:
            AlignedTextDiffDialog(
                comparison.relative_path,
                self,
                left_lines=((row.snapshot_line, row.changed) for row in comparison.rows),
                right_lines=((row.local_line, row.changed) for row in comparison.rows),
                left_heading="Snapshot version",
                right_heading="Local version",
                window_title="File differences",
                translate=self._translate,
            ).exec()
        else:
            self.show_diff_status(comparison.status)

    def show_diff_status(self, status: SnapshotDiffStatus) -> None:
        """Explain why a text preview is unavailable for the selected file."""
        messages = {
            SnapshotDiffStatus.BINARY: "Viewing differences in binary files is not supported.",
            SnapshotDiffStatus.TOO_LARGE: "The file is too large for a text preview.",
            SnapshotDiffStatus.ENCODING_ONLY: ("The decoded text is the same. Only encoding or line endings differ."),
            SnapshotDiffStatus.UNCHANGED: "The two file versions now have identical contents.",
        }
        message = self._translate(messages.get(status, "Text preview unavailable for this file."))
        dialog = MessageBox(self._translate("File differences"), message, self)
        dialog.cancelButton.hide()
        dialog.exec()


__all__ = ["SnapshotComparisonDialog"]
