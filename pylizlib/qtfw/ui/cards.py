"""Selectable Fluent cards with accessible exclusive radio groups."""

from collections.abc import Iterable
from dataclasses import dataclass

from PySide6.QtCore import QEvent, Qt, Signal
from PySide6.QtGui import QPainter, QPen
from PySide6.QtWidgets import (
    QButtonGroup,
    QGraphicsOpacityEffect,
    QGridLayout,
    QHBoxLayout,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import (
    CaptionLabel,
    CardWidget,
    FluentIcon,
    IconWidget,
    RadioButton,
    StrongBodyLabel,
    themeColor,
)


@dataclass(frozen=True)
class CardOption:
    key: str
    title: str
    icon: FluentIcon
    description: str = ""


class ChoiceCard(CardWidget):
    """Make the icon, label and empty space part of a single radio choice."""

    def __init__(self, option: CardOption, parent: QWidget):
        super().__init__(parent)
        self.setClickEnabled(True)
        self.setBorderRadius(8)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Minimum)

        row = QHBoxLayout(self)
        row.setContentsMargins(14, 11, 12, 11)
        row.setSpacing(12)
        icon = IconWidget(option.icon, self)
        icon.setFixedSize(20, 20)
        icon.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        row.addWidget(icon)

        labels = QVBoxLayout()
        labels.setSpacing(3)
        title = StrongBodyLabel(option.title, self)
        title.setWordWrap(True)
        title.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        labels.addWidget(title)
        if option.description:
            description = CaptionLabel(option.description, self)
            description.setWordWrap(True)
            description.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
            labels.addWidget(description)
        row.addLayout(labels, 1)

        self.radio = RadioButton(self)
        self.radio.setAccessibleName(option.title)
        self.radio.setAccessibleDescription(option.description)
        self.radio.setFixedSize(23, 24)
        row.addWidget(self.radio)
        self.clicked.connect(self._select)
        self.radio.toggled.connect(self.update)

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.Type.EnabledChange:
            enabled = self.isEnabled()
            self.setCursor(
                Qt.CursorShape.PointingHandCursor if enabled else Qt.CursorShape.ArrowCursor
            )
            effect = self.graphicsEffect()
            if not enabled and effect is None:
                opacity = QGraphicsOpacityEffect(self)
                opacity.setOpacity(0.45)
                self.setGraphicsEffect(opacity)
            elif effect is not None:
                effect.setEnabled(not enabled)

    def _select(self):
        self.radio.setFocus(Qt.FocusReason.MouseFocusReason)
        self.radio.click()

    def mouseReleaseEvent(self, e):
        if e.button() == Qt.MouseButton.LeftButton:
            super().mouseReleaseEvent(e)
        else:
            e.ignore()

    def paintEvent(self, e):
        super().paintEvent(e)
        if not self.radio.isChecked():
            return

        accent = themeColor()
        fill = themeColor()
        fill.setAlpha(23)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QPen(accent, 1.5))
        painter.setBrush(fill)
        painter.drawRoundedRect(self.rect().adjusted(1, 1, -2, -2), 8, 8)


class CardChoices(QWidget):
    """An exclusive set of choices with native radio-button keyboard behaviour."""

    changed = Signal(str)

    def __init__(self, options: Iterable[CardOption], parent: QWidget, *, columns: int = 1):
        super().__init__(parent)
        self.cards: dict[str, ChoiceCard] = {}
        self.group = QButtonGroup(self)
        layout = QGridLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        for i, option in enumerate(options):
            card = ChoiceCard(option, self)
            self.cards[option.key] = card
            self.group.addButton(card.radio, i)
            card.radio.toggled.connect(
                lambda checked, key=option.key: self.changed.emit(key) if checked else None
            )
            layout.addWidget(card, i // columns, i % columns)
        for index in range(columns):
            layout.setColumnStretch(index, 1)

    def value(self) -> str:
        return next((key for key, card in self.cards.items() if card.radio.isChecked()), "")

    def select(self, key: str):
        self.cards[key].radio.setChecked(True)
