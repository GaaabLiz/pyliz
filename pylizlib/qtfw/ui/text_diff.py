"""Reusable Fluent dialog for displaying aligned text differences."""

from collections.abc import Callable, Iterable
from typing import TypeAlias

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QFontDatabase, QTextCursor, QTextFormat
from PySide6.QtWidgets import QDialog, QPlainTextEdit, QSplitter, QTextEdit, QVBoxLayout, QWidget
from qfluentwidgets import (
    FluentStyleSheet,
    PlainTextEdit,
    PushButton,
    SubtitleLabel,
    TitleLabel,
    isDarkTheme,
)

# Each row contains its text, or ``None`` for a gap, and whether to highlight it.
AlignedTextDiffLine: TypeAlias = tuple[str | None, bool]


class AlignedTextDiffDialog(QDialog):
    """Show two already-aligned text versions in synchronized panes.

    The dialog displays rows supplied by the caller. It does not calculate the
    diff, so applications can use their own comparison rules and pass the
    resulting rows here.
    """

    def __init__(
        self,
        heading: str,
        parent: QWidget,
        *,
        left_lines: Iterable[AlignedTextDiffLine],
        right_lines: Iterable[AlignedTextDiffLine],
        left_heading: str = "Original",
        right_heading: str = "Changed",
        window_title: str = "File comparison",
        close_text: str = "Close",
        translate: Callable[[str], str] = str,
        size: tuple[int, int] = (1060, 650),
        highlight_colors: tuple[QColor, QColor] | None = None,
    ):
        """Create a side-by-side viewer for previously aligned rows.

        Args:
            heading: File name or other title shown above both panes.
            parent: Parent widget for the dialog.
            left_lines: Rows for the left pane. Use ``None`` for an empty row.
            right_lines: Rows for the right pane, aligned with ``left_lines``.
            left_heading: Label for the left pane.
            right_heading: Label for the right pane.
            window_title: Native dialog title.
            close_text: Label for the close button.
            translate: Translator for UI labels.
            size: Initial dialog width and height in pixels.
            highlight_colors: Optional background colors for changed rows in
                the left and right panes. Theme-aware defaults are used when
                omitted.

        Raises:
            ValueError: If either dimension in ``size`` is not positive.
        """
        if size[0] <= 0 or size[1] <= 0:
            raise ValueError("Dialog dimensions must be positive.")

        super().__init__(parent)
        self.setWindowTitle(translate(window_title))
        self.resize(*size)
        FluentStyleSheet.DIALOG.apply(self)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 18)
        title = TitleLabel(heading, self)
        title.setTextFormat(Qt.TextFormat.PlainText)
        title.setWordWrap(True)
        layout.addWidget(title)

        splitter = QSplitter(Qt.Orientation.Horizontal, self)
        left_color, right_color = highlight_colors or self._default_highlight_colors()
        left_pane = self._add_pane(splitter, translate(left_heading), left_lines, left_color)
        right_pane = self._add_pane(splitter, translate(right_heading), right_lines, right_color)
        left_pane.verticalScrollBar().valueChanged.connect(right_pane.verticalScrollBar().setValue)
        right_pane.verticalScrollBar().valueChanged.connect(left_pane.verticalScrollBar().setValue)
        splitter.setChildrenCollapsible(False)
        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([500, 500])
        layout.addWidget(splitter, 1)

        close_button = PushButton(translate(close_text), self)
        close_button.clicked.connect(self.accept)
        close_button.setDefault(True)
        layout.addWidget(close_button, alignment=Qt.AlignmentFlag.AlignRight)

    @staticmethod
    def _default_highlight_colors() -> tuple[QColor, QColor]:
        if isDarkTheme():
            return QColor("#5b3038"), QColor("#254c3c")
        return QColor("#ffe3e6"), QColor("#d7f4e3")

    @staticmethod
    def _add_pane(
        splitter: QSplitter,
        heading: str,
        lines: Iterable[AlignedTextDiffLine],
        highlight: QColor,
    ) -> PlainTextEdit:
        pane = QWidget(splitter)
        layout = QVBoxLayout(pane)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(SubtitleLabel(heading, pane))

        editor = PlainTextEdit(pane)
        editor.setReadOnly(True)
        editor.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        editor.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
        editor.setAccessibleName(heading)

        rendered: list[str] = []
        changed_rows: list[int] = []
        line_number = 0
        for row, (text, changed) in enumerate(lines):
            if text is None:
                rendered.append("")
                continue

            line_number += 1
            rendered.append(f"{line_number:>4}  {text}")
            if changed:
                changed_rows.append(row)

        editor.setPlainText("\n".join(rendered))
        selections = []
        for row in changed_rows:
            selection = QTextEdit.ExtraSelection()
            selection.cursor = QTextCursor(editor.document().findBlockByNumber(row))
            selection.format.setBackground(highlight)
            selection.format.setProperty(QTextFormat.Property.FullWidthSelection, True)
            selections.append(selection)
        editor.setExtraSelections(selections)
        layout.addWidget(editor, 1)
        splitter.addWidget(pane)
        return editor


__all__ = ["AlignedTextDiffDialog", "AlignedTextDiffLine"]
