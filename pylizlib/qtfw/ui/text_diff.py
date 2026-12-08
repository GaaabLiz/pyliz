"""Reusable Fluent window for displaying aligned text differences."""

from collections.abc import Callable, Iterable
from itertools import zip_longest
from typing import TypeAlias

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFontDatabase, QTextBlockFormat, QTextCursor, QTextFormat
from PySide6.QtWidgets import QMainWindow, QPlainTextEdit, QProgressBar, QSplitter, QTextEdit, QVBoxLayout, QWidget
from qfluentwidgets import (
    BodyLabel,
    PlainTextEdit,
    PushButton,
    SubtitleLabel,
    TitleLabel,
    isDarkTheme,
)

# Each row contains its text, or ``None`` for a gap, and whether to highlight it.
AlignedTextDiffLine: TypeAlias = tuple[str | None, bool]


class AlignedTextDiffWindow(QMainWindow):
    """Show two already-aligned text versions in a resizable window.

    The window displays rows supplied by the caller. It does not calculate the
    diff, so applications can use their own comparison rules and pass the
    resulting rows here. Large documents can be rendered in chunks so the
    dialog remains responsive while Qt builds its text documents.
    """

    _RENDER_CHUNK_ROWS = 300
    closed = Signal()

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
        load_incrementally: bool = False,
        delete_on_close: bool = False,
    ):
        """Create a resizable side-by-side viewer for previously aligned rows.

        Args:
            heading: File name or other title shown above both panes.
            parent: Parent widget for the dialog.
            left_lines: Rows for the left pane. Use ``None`` for an empty row.
            right_lines: Rows for the right pane, aligned with ``left_lines``.
            left_heading: Label for the left pane.
            right_heading: Label for the right pane.
            window_title: Native window title.
            close_text: Label for the close button.
            translate: Translator for UI labels.
            size: Initial window width and height in pixels.
            highlight_colors: Optional background colors for changed rows in
                the left and right panes. Theme-aware defaults are used when
                omitted.
            load_incrementally: Populate both panes in short UI-thread batches.
            delete_on_close: Delete the dialog and its text documents when closed.

        Raises:
            ValueError: If either dimension in ``size`` is not positive.
        """
        if size[0] <= 0 or size[1] <= 0:
            raise ValueError("Window dimensions must be positive.")

        super().__init__(parent, Qt.WindowType.Window)
        self.setWindowModality(Qt.WindowModality.NonModal)
        self.setWindowFlag(Qt.WindowType.WindowMinimizeButtonHint, True)
        self.setWindowFlag(Qt.WindowType.WindowMaximizeButtonHint, True)
        self.setWindowFlag(Qt.WindowType.WindowCloseButtonHint, True)
        if delete_on_close:
            self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        self.setWindowTitle(translate(window_title))
        self.resize(*size)

        content = QWidget(self)
        self.setCentralWidget(content)
        layout = QVBoxLayout(content)
        layout.setContentsMargins(20, 18, 20, 18)
        title = TitleLabel(heading, content)
        title.setTextFormat(Qt.TextFormat.PlainText)
        title.setWordWrap(True)
        layout.addWidget(title)

        self._loading_widget = QWidget(content)
        loading_layout = QVBoxLayout(self._loading_widget)
        loading_layout.setContentsMargins(0, 0, 0, 0)
        loading_layout.addWidget(BodyLabel(translate("Loading file differences…"), self._loading_widget))
        self._loading_progress = QProgressBar(self._loading_widget)
        self._loading_progress.setRange(0, 0)
        self._loading_progress.setTextVisible(False)
        self._loading_progress.setMaximumHeight(8)
        loading_layout.addWidget(self._loading_progress)
        self._loading_widget.setVisible(load_incrementally)
        layout.addWidget(self._loading_widget)

        splitter = QSplitter(Qt.Orientation.Horizontal, content)
        self._highlight_colors = highlight_colors or self._default_highlight_colors()
        if load_incrementally:
            left_pane = self._create_empty_pane(splitter, translate(left_heading))
            right_pane = self._create_empty_pane(splitter, translate(right_heading))
            self._line_pairs = iter(zip_longest(left_lines, right_lines, fillvalue=(None, False)))
            self._line_numbers = [0, 0]
            self._has_rendered_rows = [False, False]
        else:
            left_pane = self._add_pane(splitter, translate(left_heading), left_lines, self._highlight_colors[0])
            right_pane = self._add_pane(splitter, translate(right_heading), right_lines, self._highlight_colors[1])
            self._line_pairs = None
        if load_incrementally:
            self._left_editor = left_pane
            self._right_editor = right_pane
        left_pane.verticalScrollBar().valueChanged.connect(right_pane.verticalScrollBar().setValue)
        right_pane.verticalScrollBar().valueChanged.connect(left_pane.verticalScrollBar().setValue)
        splitter.setChildrenCollapsible(False)
        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([500, 500])
        layout.addWidget(splitter, 1)

        close_button = PushButton(translate(close_text), content)
        close_button.clicked.connect(self.close)
        close_button.setDefault(True)
        layout.addWidget(close_button, alignment=Qt.AlignmentFlag.AlignRight)

        self._render_timer = QTimer(self)
        self._render_timer.setSingleShot(True)
        self._render_timer.timeout.connect(self._render_next_chunk)
        if load_incrementally:
            self._render_timer.start(0)

    @staticmethod
    def _create_empty_pane(splitter: QSplitter, heading: str) -> PlainTextEdit:
        pane = QWidget(splitter)
        layout = QVBoxLayout(pane)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(SubtitleLabel(heading, pane))

        editor = PlainTextEdit(pane)
        editor.setReadOnly(True)
        editor.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        editor.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
        editor.setAccessibleName(heading)
        editor.document().setUndoRedoEnabled(False)
        layout.addWidget(editor, 1)
        splitter.addWidget(pane)
        return editor

    def _render_next_chunk(self) -> None:
        """Append a bounded set of aligned rows without monopolizing the UI thread."""
        if self._line_pairs is None:
            return

        rendered = [[], []]
        changed_rows = [[], []]
        for _ in range(self._RENDER_CHUNK_ROWS):
            try:
                left, right = next(self._line_pairs)
            except StopIteration:
                self._line_pairs = None
                break

            for side, (text, changed) in enumerate((left, right)):
                if text is None:
                    rendered[side].append("")
                    continue
                self._line_numbers[side] += 1
                rendered[side].append(f"{self._line_numbers[side]:>4}  {text}")
                if changed:
                    changed_rows[side].append(len(rendered[side]) - 1)

        if rendered[0]:
            for side, editor in enumerate((self._left_editor, self._right_editor)):
                self._append_chunk(editor, side, rendered[side], changed_rows[side])

        if self._line_pairs is None:
            self._loading_widget.hide()
            return
        self._render_timer.start(1)

    def _append_chunk(
        self,
        editor: PlainTextEdit,
        side: int,
        lines: list[str],
        changed_rows: list[int],
    ) -> None:
        """Insert a chunk and format changed blocks without retaining selection lists."""
        document = editor.document()
        cursor = QTextCursor(document)
        cursor.movePosition(QTextCursor.MoveOperation.End)
        if self._has_rendered_rows[side]:
            cursor.insertBlock()
        first_block = document.blockCount() - 1
        cursor.insertText("\n".join(lines))

        block_format = QTextBlockFormat()
        block_format.setBackground(self._highlight_colors[side])
        for offset in changed_rows:
            block = document.findBlockByNumber(first_block + offset)
            if block.isValid():
                QTextCursor(block).setBlockFormat(block_format)
        self._has_rendered_rows[side] = True

    def closeEvent(self, event) -> None:
        """Release pending rows when the user closes the window."""
        self._render_timer.stop()
        self._line_pairs = None
        self.closed.emit()
        super().closeEvent(event)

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


__all__ = ["AlignedTextDiffLine", "AlignedTextDiffWindow"]
