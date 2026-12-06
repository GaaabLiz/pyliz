"""Compact, responsive Fluent components for dashboards."""

from collections.abc import Sequence

from PySide6.QtCore import QPointF, Qt
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import QGridLayout, QHBoxLayout, QSizePolicy, QVBoxLayout, QWidget
from qfluentwidgets import (
    CaptionLabel,
    FluentIconBase,
    SimpleCardWidget,
    StrongBodyLabel,
    TitleLabel,
    isDarkTheme,
    qconfig,
    setFont,
    themeColor,
)

type ThemeColors = tuple[QColor, QColor]


class AccentIcon(QWidget):
    """Render a Fluent icon with independently configurable light and dark accents."""

    def __init__(
        self,
        icon: FluentIconBase,
        parent: QWidget,
        *,
        colors: ThemeColors | None = None,
        background: ThemeColors | None = None,
        size: int = 18,
    ):
        super().__init__(parent=parent)
        self._icon = icon
        self._colors = colors
        self._background = background
        self._glyph_size = min(size, 24)
        self.setFixedSize(size, size)
        qconfig.themeChanged.connect(self._apply_theme)
        qconfig.themeColorChanged.connect(self._apply_theme)
        self._apply_theme()

    def _apply_theme(self):
        dark = isDarkTheme()
        color = self._colors[dark] if self._colors else themeColor()
        self._rendered_icon = self._icon.icon(color=color)
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        if self._background:
            painter.setBrush(self._background[isDarkTheme()])
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawRoundedRect(self.rect(), 10, 10)
        side = self._glyph_size
        self._rendered_icon.paint(painter, (self.width() - side) // 2, (self.height() - side) // 2, side, side)


class DashboardCard(SimpleCardWidget):
    """A compact card surface with an optional icon and heading."""

    def __init__(
        self,
        title: str = "",
        parent: QWidget | None = None,
        *,
        icon: FluentIconBase | None = None,
        colors: ThemeColors | None = None,
    ):
        super().__init__(parent)
        self.setBorderRadius(12)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self.body = QVBoxLayout(self)
        self.body.setContentsMargins(15, 13, 15, 13)
        self.body.setSpacing(8)
        if title:
            header = QHBoxLayout()
            header.setSpacing(8)
            if icon is not None:
                header.addWidget(AccentIcon(icon, self, colors=colors))
            label = StrongBodyLabel(title, self)
            label.setWordWrap(True)
            label.setMinimumWidth(0)
            label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            header.addWidget(label, 1)
            self.body.addLayout(header)


class DashboardMetric(QWidget):
    """An accessible label and value that can live inside any dashboard surface."""

    def __init__(
        self,
        title: str,
        parent: QWidget,
        *,
        value_size: int = 23,
        value: str = "—",
    ):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(3)
        if title:
            label = CaptionLabel(title, self)
            label.setWordWrap(True)
            layout.addWidget(label)
        self.value_label = TitleLabel(value, self)
        setFont(self.value_label, value_size)
        self.value_label.setTextFormat(Qt.TextFormat.PlainText)
        self.value_label.setMinimumWidth(0)
        self.value_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.value_label.setWordWrap(True)
        layout.addWidget(self.value_label)

    def set_value(self, value: str):
        self.value_label.setText(value)


class DashboardMetricCard(DashboardCard):
    """Display a prominently sized value inside a titled Fluent card."""

    def __init__(
        self,
        title: str,
        parent: QWidget | None = None,
        *,
        icon: FluentIconBase | None = None,
        colors: ThemeColors | None = None,
    ):
        super().__init__(title, parent, icon=icon, colors=colors)
        self.metric_content = DashboardMetric("", self, value_size=29)
        self.body.addWidget(self.metric_content)

    def set_value(self, value: str):
        self.metric_content.set_value(value)


class ResponsiveGrid(QWidget):
    """Reflow a stable sequence of widgets at explicit width breakpoints."""

    def __init__(
        self,
        widgets: Sequence[QWidget],
        parent: QWidget | None = None,
        *,
        breakpoints: Sequence[tuple[int, int]] = ((440, 2), (880, 4)),
        spacing: int = 12,
    ):
        super().__init__(parent)
        self._widgets = tuple(widgets)
        self._breakpoints = tuple(sorted(breakpoints, reverse=True))
        self._columns = 0
        self._grid = QGridLayout(self)
        self._grid.setContentsMargins(0, 0, 0, 0)
        self._grid.setSpacing(spacing)
        self._reflow(1)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        width = event.size().width()
        self._reflow(next((columns for threshold, columns in self._breakpoints if width >= threshold), 1))

    def _reflow(self, columns: int):
        if columns == self._columns:
            return
        for widget in self._widgets:
            self._grid.removeWidget(widget)
        for column in range(max(self._columns, columns)):
            self._grid.setColumnStretch(column, int(column < columns))
        for index, widget in enumerate(self._widgets):
            self._grid.addWidget(widget, *divmod(index, columns))
        self._columns = columns


class DashboardTimeline(QWidget):
    """A compact visual connector for an interval with a first and latest endpoint."""

    def __init__(self, parent: QWidget, *, colors: ThemeColors | None = None):
        super().__init__(parent)
        self._colors = colors
        self.setFixedHeight(24)
        qconfig.themeChanged.connect(self.update)
        qconfig.themeColorChanged.connect(self.update)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        y = self.height() / 2
        left, right = QPointF(6, y), QPointF(self.width() - 6, y)
        neutral = QColor(self.palette().mid().color())
        neutral.setAlpha(110)
        accent = self._colors[isDarkTheme()] if self._colors else themeColor()
        painter.setPen(QPen(neutral, 2))
        painter.drawLine(left, right)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(neutral)
        painter.drawEllipse(left, 4, 4)
        painter.setBrush(accent)
        painter.drawEllipse(right, 5, 5)
