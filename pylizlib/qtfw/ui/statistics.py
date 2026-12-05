"""Reusable Fluent cards for displaying a single statistic."""

from PySide6.QtWidgets import QHBoxLayout, QVBoxLayout, QWidget
from qfluentwidgets import (
    CaptionLabel,
    ElevatedCardWidget,
    FluentIcon,
    IconWidget,
    TitleLabel,
    ToolTipFilter,
    setFont,
)


class StatisticCard(ElevatedCardWidget):
    """Display a labeled value with an icon and optional supporting text."""

    def __init__(
        self,
        icon: FluentIcon,
        title: str,
        tooltip_text: str = "",
        value: str = "—",
        subtitle: str = "",
        parent: QWidget | None = None,
        *,
        minimum_width: int = 200,
        fixed_height: int = 140,
        tooltip_delay: int = 1500,
    ):
        """Create a statistic card with optional tooltip and subtitle.

        Args:
            icon: Fluent icon displayed beside the title.
            title: Name of the statistic.
            tooltip_text: Optional tooltip for the whole card.
            value: Initial primary value.
            subtitle: Initial supporting text.
            parent: Optional parent widget.
            minimum_width: Minimum card width in pixels.
            fixed_height: Card height in pixels.
            tooltip_delay: Delay before showing the tooltip, in milliseconds.
        """
        super().__init__(parent)
        self.setFixedHeight(fixed_height)
        self.setMinimumWidth(minimum_width)
        self.setBorderRadius(8)

        if tooltip_text:
            self.setToolTip(tooltip_text)
            self.installEventFilter(ToolTipFilter(self, showDelay=tooltip_delay))

        self.icon_widget = IconWidget(icon, self)
        self.icon_widget.setFixedSize(32, 32)
        self.title_label = CaptionLabel(title, self)
        self.title_label.setTextColor("#606060", "#d2d2d2")
        self.value_label = TitleLabel(value, self)
        setFont(self.value_label, 22)
        self.subtitle_label = CaptionLabel(subtitle, self)
        self.subtitle_label.setTextColor("#909090", "#a0a0a0")

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 16, 20, 16)
        layout.setSpacing(4)
        header = QHBoxLayout()
        header.setSpacing(10)
        header.addWidget(self.icon_widget)
        header.addWidget(self.title_label, 0)
        header.addStretch(1)
        layout.addLayout(header)
        layout.addStretch(1)
        layout.addWidget(self.value_label)
        layout.addWidget(self.subtitle_label)

    def update_value(self, value: str, subtitle: str = "") -> None:
        """Update the displayed value and subtitle."""
        self.value_label.setText(value)
        self.subtitle_label.setText(subtitle)
