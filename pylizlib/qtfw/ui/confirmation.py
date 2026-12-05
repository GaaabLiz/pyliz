"""Fluent confirmation for operations with a scrollable summary."""

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QSizePolicy, QVBoxLayout, QWidget
from qfluentwidgets import (
    BodyLabel,
    MessageBoxBase,
    SingleDirectionScrollArea,
    StrongBodyLabel,
    SubtitleLabel,
)


@dataclass(frozen=True)
class ConfirmationSection:
    """One action and the items it affects, in display order."""

    title: str
    entries: Sequence[Path | str] = ()
    description: str = ""


class OperationConfirmationDialog(MessageBoxBase):
    """Keep the request and its buttons visible above a compact, scrollable summary."""

    def __init__(
        self,
        sections: Sequence[ConfirmationSection],
        title: str,
        description: str,
        action: str,
        parent: QWidget,
        *,
        cancel_text: str = "Cancel",
    ):
        super().__init__(parent)
        width = min(520, max(280, parent.width() - 32))
        self.widget.setFixedWidth(width)
        self.viewLayout.addWidget(SubtitleLabel(title, self))
        self.viewLayout.addWidget(self._body_label(description, self))

        self.summary = SingleDirectionScrollArea(self)
        self.summary.setWidgetResizable(True)
        self.summary.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        content = QWidget(self.summary)
        layout = QVBoxLayout(content)
        layout.setContentsMargins(0, 0, 14, 0)
        layout.setSpacing(10)
        for section in sections:
            layout.addWidget(self._section(section, content))

        self.summary.setWidget(content)
        self.summary.enableTransparentBackground()
        margins = self.viewLayout.contentsMargins()
        available_width = width - margins.left() - margins.right()
        max_height = max(72, min(210, parent.height() - 220))
        self.summary.setFixedHeight(min(max_height, layout.totalHeightForWidth(available_width)))
        self.viewLayout.addWidget(self.summary)

        self.yesButton.setText(action)
        self.yesButton.setAutoDefault(False)
        self.cancelButton.setText(cancel_text)
        self.cancelButton.setDefault(True)
        self.cancelButton.setFocus()

    @staticmethod
    def _body_label(text: str, parent: QWidget) -> BodyLabel:
        label = BodyLabel(text, parent)
        label.setTextFormat(Qt.TextFormat.PlainText)
        label.setWordWrap(True)
        return label

    def _section(self, section: ConfirmationSection, parent: QWidget) -> QWidget:
        group = QWidget(parent)
        layout = QVBoxLayout(group)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(3)
        heading = StrongBodyLabel(section.title, group)
        heading.setTextFormat(Qt.TextFormat.PlainText)
        heading.setWordWrap(True)
        layout.addWidget(heading)

        if section.description:
            layout.addWidget(self._body_label(section.description, group))

        for entry in section.entries:
            label = self._body_label(str(entry), group)
            label.setIndent(8)
            label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            layout.addWidget(label)
        return group
