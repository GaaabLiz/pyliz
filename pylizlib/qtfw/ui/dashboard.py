"""Compact, responsive Fluent components for dashboards."""

from collections.abc import Sequence

from PySide6.QtCore import QPointF, Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import (
    QApplication,
    QBoxLayout,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import (
    CaptionLabel,
    FluentIcon,
    FluentIconBase,
    SimpleCardWidget,
    StrongBodyLabel,
    TitleLabel,
    ToolButton,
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


class EndpointStatusCard(SimpleCardWidget):
    """Show a service status and a copyable endpoint in a responsive card."""

    endpoint_copied = Signal(str)

    def __init__(
        self,
        service_name: str,
        endpoint_caption: str,
        parent: QWidget | None = None,
        *,
        icon: FluentIconBase = FluentIcon.LINK,
        icon_colors: ThemeColors | None = None,
        copy_label: str = "Copy endpoint",
        compact_breakpoint: int = 720,
    ):
        """Create a service and endpoint card.

        Args:
            service_name: Name shown beside the service icon.
            endpoint_caption: Caption above the endpoint URL.
            parent: Optional Qt parent widget.
            icon: Fluent icon for the service.
            icon_colors: Optional light and dark icon colors.
            copy_label: Tooltip and accessible name for the copy button.
            compact_breakpoint: Width below which the card stacks vertically.
        """
        super().__init__(parent)
        self.setBorderRadius(12)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self._endpoint = ""
        self._compact_breakpoint = compact_breakpoint
        self._compact: bool | None = None

        self.content_layout = QBoxLayout(QBoxLayout.Direction.LeftToRight, self)
        self.content_layout.setContentsMargins(16, 14, 16, 14)
        self.content_layout.setSpacing(14)

        self.service_section = QWidget(self)
        service_layout = QHBoxLayout(self.service_section)
        service_layout.setContentsMargins(0, 0, 0, 0)
        service_layout.setSpacing(12)
        service_layout.addWidget(AccentIcon(icon, self.service_section, colors=icon_colors, size=24))
        service_labels = QVBoxLayout()
        service_labels.setContentsMargins(0, 0, 0, 0)
        service_labels.setSpacing(4)
        self.service_label = StrongBodyLabel(service_name, self.service_section)
        self.service_label.setWordWrap(True)
        self.service_label.setMinimumWidth(0)
        self.service_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.status_label = StrongBodyLabel(self.service_section)
        self.status_label.setWordWrap(True)
        self.status_label.setMinimumWidth(0)
        self.status_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        service_labels.addWidget(self.service_label)
        service_labels.addWidget(self.status_label)
        service_layout.addLayout(service_labels, 1)
        self.content_layout.addWidget(self.service_section)

        self.separator = QFrame(self)
        self.separator.setFrameShadow(QFrame.Shadow.Sunken)
        self.separator.setLineWidth(1)
        self.content_layout.addWidget(self.separator)

        self.endpoint_section = QWidget(self)
        endpoint_layout = QHBoxLayout(self.endpoint_section)
        endpoint_layout.setContentsMargins(0, 0, 0, 0)
        endpoint_layout.setSpacing(20)
        endpoint_labels = QVBoxLayout()
        endpoint_labels.setContentsMargins(0, 0, 0, 0)
        endpoint_labels.setSpacing(4)
        self.endpoint_caption = CaptionLabel(endpoint_caption, self.endpoint_section)
        self.endpoint_label = StrongBodyLabel(self.endpoint_section)
        self.endpoint_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.endpoint_label.setWordWrap(True)
        self.endpoint_label.setMinimumWidth(0)
        self.endpoint_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        endpoint_labels.addWidget(self.endpoint_caption)
        endpoint_labels.addWidget(self.endpoint_label)
        endpoint_layout.addLayout(endpoint_labels, 1)
        self.copy_button = ToolButton(FluentIcon.COPY, self.endpoint_section)
        self.copy_button.setFixedSize(32, 32)
        self.copy_button.setToolTip(copy_label)
        self.copy_button.setAccessibleName(copy_label)
        self.copy_button.clicked.connect(lambda: self._copy_endpoint())
        endpoint_layout.addWidget(self.copy_button, alignment=Qt.AlignmentFlag.AlignVCenter)
        self.content_layout.addWidget(self.endpoint_section, 1)
        self._set_compact(self.width() < self._compact_breakpoint)

    def set_status(self, status: str, colors: ThemeColors) -> None:
        """Set the status text and its light and dark theme colors."""
        self.status_label.setText(f"● {status}" if status else "")
        self.status_label.setTextColor(*colors)

    def set_endpoint(self, endpoint: str) -> None:
        """Set the endpoint text and the exact value copied to the clipboard."""
        self._endpoint = endpoint
        self.endpoint_label.setText(endpoint)
        self.endpoint_label.setToolTip(endpoint)

    def _copy_endpoint(self) -> None:
        QApplication.clipboard().setText(self._endpoint)
        self.endpoint_copied.emit(self._endpoint)

    def _set_compact(self, compact: bool) -> None:
        if self._compact == compact:
            return
        self._compact = compact
        if compact:
            self.content_layout.setDirection(QBoxLayout.Direction.TopToBottom)
            self.separator.setFrameShape(QFrame.Shape.HLine)
            self.separator.setMinimumWidth(0)
            self.separator.setMaximumWidth(16777215)
            self.separator.setFixedHeight(1)
            self.separator.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        else:
            self.content_layout.setDirection(QBoxLayout.Direction.LeftToRight)
            self.separator.setFrameShape(QFrame.Shape.VLine)
            self.separator.setFixedSize(1, 58)
            self.separator.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._set_compact(event.size().width() < self._compact_breakpoint)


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
