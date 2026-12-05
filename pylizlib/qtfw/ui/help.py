"""Reusable Fluent cards and dialogs for help topics."""

from collections.abc import Callable

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QMouseEvent
from PySide6.QtWidgets import QDialog, QVBoxLayout, QWidget
from qfluentwidgets import (
    BodyLabel,
    CaptionLabel,
    FluentIcon,
    FluentStyleSheet,
    IconWidget,
    PrimaryPushButton,
    SimpleCardWidget,
    SingleDirectionScrollArea,
    StrongBodyLabel,
)


class HelpTopicCard(SimpleCardWidget):
    """A clickable card that emits the identifier of its help topic."""

    signal_clicked = Signal(str)

    def __init__(
        self,
        topic_id: str,
        icon: FluentIcon,
        title: str,
        subtitle: str,
        content: str,
        parent: QWidget | None = None,
    ):
        """Create a topic card.

        Args:
            topic_id: Stable identifier emitted when the card is clicked.
            icon: Fluent icon displayed by the card.
            title: Topic title.
            subtitle: Short context displayed below the title.
            content: Short topic summary.
            parent: Optional parent widget.
        """
        super().__init__(parent)
        self.topic_id = topic_id
        self.setMinimumHeight(220)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(8)

        icon_widget = IconWidget(icon, self)
        icon_widget.setFixedSize(20, 20)
        title_label = StrongBodyLabel(title, self)
        subtitle_label = CaptionLabel(subtitle, self)
        subtitle_label.setWordWrap(True)
        subtitle_label.setTextColor("#707070", "#b0b0b0")
        content_label = BodyLabel(content, self)
        content_label.setWordWrap(True)

        layout.addWidget(icon_widget)
        layout.addWidget(title_label)
        layout.addWidget(subtitle_label)
        layout.addWidget(content_label)
        layout.addStretch(1)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.signal_clicked.emit(self.topic_id)
        super().mousePressEvent(event)


class HelpDetailsDialog(QDialog):
    """Show plain help details in a scrollable Fluent dialog."""

    def __init__(
        self,
        title: str,
        subtitle: str,
        details: str,
        parent: QWidget | None = None,
        *,
        translate: Callable[[str], str] = str,
    ):
        """Create a scrollable details dialog.

        Args:
            title: Dialog heading and window title.
            subtitle: Short context below the heading.
            details: Full help text.
            parent: Optional parent widget.
            translate: Translator for the close button label.
        """
        super().__init__(parent)
        self.setWindowTitle(title)
        self.resize(860, 620)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 18, 18, 18)
        layout.setSpacing(12)

        title_label = StrongBodyLabel(title, self)
        subtitle_label = CaptionLabel(subtitle, self)
        subtitle_label.setWordWrap(True)
        subtitle_label.setTextColor("#606060", "#c5c5c5")

        scroll = SingleDirectionScrollArea(orient=Qt.Orientation.Vertical, parent=self)
        scroll.setWidgetResizable(True)
        content_widget = QWidget(scroll)
        content_layout = QVBoxLayout(content_widget)
        content_layout.setContentsMargins(6, 6, 6, 6)
        details_label = BodyLabel(details, content_widget)
        details_label.setWordWrap(True)
        content_layout.addWidget(details_label)
        content_layout.addStretch(1)
        scroll.setWidget(content_widget)
        scroll.enableTransparentBackground()

        close_button = PrimaryPushButton(translate("Close"), self)
        close_button.clicked.connect(self.accept)
        layout.addWidget(title_label)
        layout.addWidget(subtitle_label)
        layout.addWidget(scroll, 1)
        layout.addWidget(close_button)
        FluentStyleSheet.DIALOG.apply(self)
