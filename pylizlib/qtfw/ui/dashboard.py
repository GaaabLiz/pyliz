"""Compact, responsive Fluent components for dashboards."""

from collections.abc import Sequence

from PySide6.QtCore import QEvent, QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import (
    QApplication,
    QBoxLayout,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QSizePolicy,
    QSpacerItem,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import (
    BodyLabel,
    CaptionLabel,
    FluentIcon,
    FluentIconBase,
    SimpleCardWidget,
    StrongBodyLabel,
    TitleLabel,
    TransparentToolButton,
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


class _ServerRackIcon(QWidget):
    """Paint the small Fluent-style server glyph used by endpoint status cards."""

    def __init__(self, parent: QWidget, colors: ThemeColors | None = None):
        super().__init__(parent)
        self._colors = colors
        self.setFixedSize(20, 20)
        qconfig.themeChanged.connect(self.update)
        qconfig.themeColorChanged.connect(self.update)

    def paintEvent(self, event):
        color = self._colors[isDarkTheme()] if self._colors else themeColor()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QPen(color, 1.5))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(QRectF(1.5, 2.0, 17.0, 6.5), 1.5, 1.5)
        painter.drawRoundedRect(QRectF(1.5, 11.5, 17.0, 6.5), 1.5, 1.5)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(color)
        painter.drawEllipse(QRectF(4.0, 4.5, 1.5, 1.5))
        painter.drawEllipse(QRectF(4.0, 14.0, 1.5, 1.5))


class EndpointStatusCard(SimpleCardWidget):
    """Show a compact service status and a copyable endpoint in Fluent style."""

    endpoint_copied = Signal(str)

    def __init__(
        self,
        service_name: str,
        endpoint_caption: str,
        parent: QWidget | None = None,
        *,
        icon: FluentIconBase | None = None,
        icon_colors: ThemeColors | None = None,
        copy_label: str = "Copy endpoint",
        compact_breakpoint: int = 440,
    ):
        """Create a centered, content-sized service and endpoint card.

        Args:
            service_name: Name shown beside the service icon.
            endpoint_caption: Caption above the endpoint URL.
            parent: Optional Qt parent widget.
            icon: Optional Fluent icon replacing the built-in server glyph.
            icon_colors: Optional light and dark icon colors.
            copy_label: Tooltip and accessible name for the copy button.
            compact_breakpoint: Width below which the card stacks vertically.
        """
        super().__init__(parent)
        self.setBorderRadius(12)
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)
        self._endpoint = ""
        self._compact_breakpoint = compact_breakpoint
        self._compact: bool | None = None
        self._responsive_update = False
        self._layout_refresh_scheduled = False

        self.content_layout = QBoxLayout(QBoxLayout.Direction.LeftToRight, self)
        self.content_layout.setContentsMargins(14, 12, 30, 12)
        self.content_layout.setSpacing(14)

        self.service_section = QWidget(self)
        service_layout = QHBoxLayout(self.service_section)
        service_layout.setContentsMargins(0, 0, 0, 0)
        service_layout.setSpacing(10)
        service_icon = (
            AccentIcon(icon, self.service_section, colors=icon_colors, size=20)
            if icon is not None
            else _ServerRackIcon(self.service_section, colors=icon_colors)
        )
        service_layout.addWidget(service_icon, alignment=Qt.AlignmentFlag.AlignVCenter)
        service_labels = QVBoxLayout()
        service_labels.setContentsMargins(0, 0, 0, 0)
        service_labels.setSpacing(2)
        self.service_label = BodyLabel(service_name, self.service_section)
        self.service_label.setWordWrap(True)
        self.service_label.setMinimumWidth(0)
        service_labels.addWidget(self.service_label)

        status_row = QHBoxLayout()
        status_row.setContentsMargins(0, 0, 0, 0)
        status_row.setSpacing(5)
        self.status_indicator = CaptionLabel("●", self.service_section)
        setFont(self.status_indicator, 8)
        self.status_indicator.setVisible(False)
        self.status_label = BodyLabel(self.service_section)
        self.status_label.setWordWrap(True)
        self.status_label.setMinimumWidth(0)
        self.status_label.setVisible(False)
        status_row.addWidget(self.status_indicator, alignment=Qt.AlignmentFlag.AlignVCenter)
        status_row.addWidget(self.status_label)
        service_labels.addLayout(status_row)
        service_layout.addLayout(service_labels)
        self.content_layout.addWidget(self.service_section)

        self.separator = QFrame(self)
        self.separator.setFrameShadow(QFrame.Shadow.Sunken)
        self.separator.setLineWidth(1)
        self.content_layout.addWidget(self.separator)

        self.endpoint_section = QWidget(self)
        endpoint_layout = QHBoxLayout(self.endpoint_section)
        endpoint_layout.setContentsMargins(0, 0, 0, 0)
        endpoint_layout.setSpacing(14)
        endpoint_labels = QVBoxLayout()
        endpoint_labels.setContentsMargins(0, 0, 0, 0)
        endpoint_labels.setSpacing(2)
        self.endpoint_caption = BodyLabel(endpoint_caption, self.endpoint_section)
        self.endpoint_caption.setTextColor(QColor(105, 105, 105), QColor(185, 181, 176))
        self.endpoint_caption.setWordWrap(True)
        self.endpoint_label = BodyLabel(self.endpoint_section)
        self.endpoint_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.endpoint_label.setWordWrap(True)
        self.endpoint_label.setMinimumWidth(0)
        endpoint_labels.addWidget(self.endpoint_caption)
        endpoint_labels.addWidget(self.endpoint_label)
        endpoint_layout.addLayout(endpoint_labels, 1)
        endpoint_layout.addItem(
            QSpacerItem(52, 0, QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Fixed)
        )
        self.copy_button = TransparentToolButton(FluentIcon.COPY, self.endpoint_section)
        self.copy_button.setFixedSize(32, 32)
        self.copy_button.setToolTip(copy_label)
        self.copy_button.setAccessibleName(copy_label)
        self.copy_button.clicked.connect(lambda: self._copy_endpoint())
        endpoint_layout.addWidget(self.copy_button, alignment=Qt.AlignmentFlag.AlignVCenter)
        self.content_layout.addWidget(self.endpoint_section, 1)
        if parent is not None:
            parent.installEventFilter(self)
        self._set_compact(False)

    def set_status(self, status: str, colors: ThemeColors) -> None:
        """Set the status text and its light and dark theme colors."""
        self.status_label.setText(status)
        self.status_indicator.setTextColor(*colors)
        self.status_label.setTextColor(*colors)
        self.status_indicator.setVisible(bool(status))
        self.status_label.setVisible(bool(status))
        self.updateGeometry()
        self._update_responsive_layout()
        self._schedule_parent_layout_refresh()

    def set_endpoint(self, endpoint: str, *, display_endpoint: str | None = None) -> None:
        """Set the endpoint text and the exact value copied to the clipboard.

        Args:
            endpoint: Full endpoint copied by the card's action.
            display_endpoint: Optional shorter text shown in the card.
        """
        self._endpoint = endpoint
        self.endpoint_label.setText(display_endpoint if display_endpoint is not None else endpoint)
        self.endpoint_label.setToolTip(endpoint)
        self.updateGeometry()
        self._update_responsive_layout()
        self._schedule_parent_layout_refresh()

    def _copy_endpoint(self) -> None:
        QApplication.clipboard().setText(self._endpoint)
        self.endpoint_copied.emit(self._endpoint)

    def _update_responsive_layout(self, parent_width: int | None = None) -> None:
        if self._responsive_update:
            return
        parent = self.parentWidget()
        if parent is None:
            return
        parent_width = parent.contentsRect().width() if parent_width is None else parent_width
        if parent_width <= 0:
            return

        self._responsive_update = True
        try:
            available_width = max(0, parent_width - 32)
            self._set_compact(False)
            self.endpoint_label.setWordWrap(False)
            natural_width = self.sizeHint().width()
            self.setMaximumWidth(available_width)
            self._set_compact(available_width < self._compact_breakpoint)
            self.endpoint_label.setWordWrap(available_width < natural_width)
        finally:
            self._responsive_update = False

    def _schedule_parent_layout_refresh(self) -> None:
        if self._layout_refresh_scheduled:
            return
        self._layout_refresh_scheduled = True
        QTimer.singleShot(0, self._refresh_parent_layout)

    def _refresh_parent_layout(self) -> None:
        self._layout_refresh_scheduled = False
        parent = self.parentWidget()
        layout = parent.layout() if parent is not None else None
        if layout is not None:
            layout.invalidate()
            layout.activate()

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
            self.separator.setFixedSize(1, 50)
            self.separator.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)

    def eventFilter(self, watched, event):
        if watched is self.parentWidget() and event.type() == QEvent.Type.Resize:
            self._update_responsive_layout(event.size().width())
        return super().eventFilter(watched, event)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._update_responsive_layout()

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
