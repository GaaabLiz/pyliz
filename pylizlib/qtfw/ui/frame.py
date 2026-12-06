"""Reusable scrollable Fluent page frame with an updating state."""

from collections.abc import Callable

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QFrame, QVBoxLayout, QWidget
from qfluentwidgets import (
    BodyLabel,
    CaptionLabel,
    IndeterminateProgressBar,
    ProgressBar,
    PushButton,
    SingleDirectionScrollArea,
    SubtitleLabel,
    setFont,
)

from pylizlib.qt.domain.view import UiWidgetMode


class StatefulScrollFrame(QFrame):
    """A Fluent page container with scrollable content and progress states.

    The frame supplies a title area, a scroll layout, and a separate updating
    view with determinate or indeterminate progress. Applications provide
    translated default labels through translate.
    """

    update_cancel_requested = Signal()

    def __init__(
        self,
        name: str,
        parent: QWidget | None = None,
        subtitle: str = "",
        *,
        translate: Callable[[str], str] = str,
    ):
        """Create a frame with content, progress, and cancellation areas.

        Args:
            name: View title and base object name.
            parent: Optional parent widget.
            subtitle: Optional text shown below the title.
            translate: Translator for the frame's default progress labels.
        """
        super().__init__(parent=parent)
        self.setObjectName(name.replace(" ", "-"))
        self.window_name = name
        self.window_subtitle = subtitle

        self._top_level_layout = QVBoxLayout(self)
        self._top_level_layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        self._top_level_layout.setContentsMargins(0, 0, 0, 0)

        self.__updating_widget = QWidget(self)
        updating_layout = QVBoxLayout(self.__updating_widget)
        updating_layout.setContentsMargins(0, 0, 0, 0)

        self.__determinate_bar = ProgressBar(self.__updating_widget)
        self.__determinate_bar.setRange(0, 100)
        self.__determinate_bar.setValue(0)
        self.__indeterminate_bar = IndeterminateProgressBar(self.__updating_widget, start=False)
        self.__indeterminate_bar.hide()
        self.__cancel_button = PushButton(translate("Cancel wait"), self.__updating_widget)
        self.__cancel_button.clicked.connect(self.update_cancel_requested.emit)
        self.__cancel_button.hide()

        self.__updating_label = BodyLabel(translate("Updating, please wait"), self.__updating_widget)
        self.__updating_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.__detail_label = CaptionLabel("", self.__updating_widget)
        self.__detail_label.setAlignment(Qt.AlignmentFlag.AlignCenter)

        updating_layout.addWidget(self.__determinate_bar)
        updating_layout.addWidget(self.__indeterminate_bar)
        updating_layout.addStretch()
        updating_layout.addWidget(self.__updating_label)
        updating_layout.addWidget(self.__detail_label)
        updating_layout.addWidget(self.__cancel_button, alignment=Qt.AlignmentFlag.AlignHCenter)
        updating_layout.addStretch()
        self._top_level_layout.addWidget(self.__updating_widget)

        self.__main_content_widget = QWidget(self)
        self._top_level_layout.addWidget(self.__main_content_widget)
        self.master_layout = QVBoxLayout(self.__main_content_widget)
        self.master_layout.setAlignment(Qt.AlignmentFlag.AlignTop)

        self.__scroll_area = SingleDirectionScrollArea(orient=Qt.Orientation.Vertical, parent=self.__main_content_widget)
        self.__scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.__scroll_area.setWidgetResizable(True)
        self.__scroll_area.hide()
        self.__scroll_view = QWidget(self.__scroll_area)
        self.scroll_layout = QVBoxLayout(self.__scroll_view)

        self.set_state(UiWidgetMode.DISPLAYING)

    def get_scroll_layout(self) -> QVBoxLayout:
        """Return the layout where a page adds its scrollable content."""
        return self.scroll_layout

    def install_scroll_on(self, layout: QVBoxLayout) -> None:
        """Install the scroll area in a layout after its content is built."""
        self.__scroll_area.setWidget(self.__scroll_view)
        self.__scroll_area.enableTransparentBackground()
        layout.addWidget(self.__scroll_area)
        self.__scroll_area.show()

    def set_state(self, mode: UiWidgetMode) -> None:
        """Show either page content or the updating view."""
        if mode == UiWidgetMode.UPDATING:
            self.__updating_widget.show()
            self.__main_content_widget.hide()
        elif mode == UiWidgetMode.DISPLAYING:
            self.__indeterminate_bar.stop()
            self.__indeterminate_bar.hide()
            self.set_wait_cancel_enabled(False)
            self.__updating_widget.hide()
            self.__main_content_widget.show()

    def install_label_title(self) -> None:
        """Add the centered title and optional subtitle to the page."""
        title_label = SubtitleLabel(self.window_name, self)
        setFont(title_label, 24)
        title_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.master_layout.addWidget(title_label)

        if self.window_subtitle:
            subtitle_label = CaptionLabel(self.window_subtitle, self)
            subtitle_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
            subtitle_label.setWordWrap(True)
            subtitle_label.setTextColor("#606060", "#c5c5c5")
            self.master_layout.addWidget(subtitle_label)

    def set_updating_progress(self, progress: int | None) -> None:
        """Show a percentage or an indeterminate progress animation."""
        self.__determinate_bar.setVisible(progress is not None)
        if progress is None:
            if self.__indeterminate_bar.isHidden():
                self.__indeterminate_bar.start()
                self.__indeterminate_bar.show()
        else:
            self.__indeterminate_bar.stop()
            self.__indeterminate_bar.hide()
            self.__determinate_bar.setValue(progress)

    def set_wait_cancel_enabled(self, enabled: bool) -> None:
        """Show or hide the action that cancels a pending wait."""
        self.__cancel_button.setVisible(enabled)

    def set_updating_text(self, text: str) -> None:
        """Set the main text displayed during an update."""
        self.__updating_label.setText(text)

    def set_updating_detail_text(self, text: str) -> None:
        """Set the detail text displayed during an update."""
        self.__detail_label.setText(text)
