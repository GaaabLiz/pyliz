"""Fluent notifications with configurable position and lifetime."""

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QWidget
from qfluentwidgets import InfoBar, InfoBarIcon, InfoBarPosition


def notify(
    parent: QWidget,
    icon: InfoBarIcon,
    title: str,
    message: str,
    *,
    duration: int,
    position: InfoBarPosition = InfoBarPosition.TOP_RIGHT,
) -> InfoBar:
    """Display a notification with literal title and body text."""
    bar = InfoBar(
        icon,
        title,
        message,
        orient=Qt.Orientation.Vertical,
        isClosable=True,
        duration=duration,
        position=position,
        parent=parent,
    )
    bar.titleLabel.setTextFormat(Qt.TextFormat.PlainText)
    bar.contentLabel.setTextFormat(Qt.TextFormat.PlainText)
    bar.show()
    return bar
