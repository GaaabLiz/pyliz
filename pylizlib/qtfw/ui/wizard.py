"""Reusable multi-step dialogs for Fluent interfaces."""

from collections.abc import Callable, Sequence

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QHBoxLayout, QStackedWidget, QVBoxLayout, QWidget
from qfluentwidgets import (
    MessageBoxBase,
    ProgressBar,
    PushButton,
    SingleDirectionScrollArea,
    StrongBodyLabel,
    SubtitleLabel,
)

from .forms import ValidationMessage, paragraph


class WizardDialog(MessageBoxBase):
    """Base dialog for multi-step Fluent forms.

    Subclasses own their page-specific widgets and collected data. Add one
    page per step with add_step_page, call start after building the pages,
    and implement validate_step to validate each page or prepare the final
    result. Use error for shared validation feedback and step_changed for
    focus or other page-specific updates.

    Args:
        title: Dialog heading.
        steps: Ordered labels shown in the progress header.
        parent: Parent widget for the dialog.
        translate: Translator for the heading, step labels, and buttons.
        next_text: Label for advancing to another page.
        finish_text: Label for accepting the final page.
        back_text: Label for returning to the previous page.
        cancel_text: Label for dismissing the dialog.
        size: Optional fixed width and height in pixels.
    """

    def __init__(
        self,
        title: str,
        steps: Sequence[str],
        parent: QWidget,
        *,
        translate: Callable[[str], str] = str,
        next_text: str = "Next",
        finish_text: str = "Finish",
        back_text: str = "Back",
        cancel_text: str = "Cancel",
        size: tuple[int, int] | None = None,
    ):
        if not steps:
            raise ValueError("A wizard must have at least one step.")
        if size is not None and (size[0] <= 0 or size[1] <= 0):
            raise ValueError("Wizard dimensions must be positive.")

        super().__init__(parent)
        self._translate = translate
        self._steps = tuple(steps)
        self._next_text = next_text
        self._finish_text = finish_text
        self._current_step: int | None = None

        if size is not None:
            self.widget.setFixedSize(*size)
        self.viewLayout.setContentsMargins(26, 22, 26, 10)
        self.viewLayout.setSpacing(12)
        self.viewLayout.addWidget(SubtitleLabel(translate(title), self))
        self._build_progress()
        self.viewLayout.addSpacing(12)

        self.stack = QStackedWidget(self)
        self.viewLayout.addWidget(self.stack, 1)
        self.error = ValidationMessage(self.widget)
        self.viewLayout.addWidget(self.error)
        self._build_footer(back_text, cancel_text)

    @property
    def current_step(self) -> int | None:
        """Return the active step index, or None before start."""
        return self._current_step

    def add_step_page(
        self, title: str, description: str = ""
    ) -> tuple[QWidget, QVBoxLayout]:
        """Create a scrollable page and return its content widget and layout.

        Add pages in the same order as the step labels passed to the constructor.
        Translate the page title and description in the caller. The dialog
        requires exactly one page per step before start.

        Args:
            title: Heading shown at the top of the page.
            description: Optional explanatory text below the heading.

        Returns:
            The page content widget and its vertical layout.

        Raises:
            ValueError: If pages have already been added for all steps.
        """
        if self.stack.count() >= len(self._steps):
            raise ValueError("The wizard already has a page for every step.")

        scroll = SingleDirectionScrollArea(self.stack)
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        page = QWidget(scroll)
        body = QVBoxLayout(page)
        body.setContentsMargins(0, 4, 12, 8)
        body.setSpacing(9)
        body.setAlignment(Qt.AlignmentFlag.AlignTop)
        body.addWidget(SubtitleLabel(title, page))
        if description:
            body.addWidget(paragraph(description, page))
            body.addSpacing(6)
        scroll.setWidget(page)
        scroll.enableTransparentBackground()
        self.stack.addWidget(scroll)
        return page, body

    def start(self) -> None:
        """Show the first page after all step pages have been added."""
        if self.stack.count() != len(self._steps):
            raise ValueError("Add exactly one page for each wizard step before starting.")
        self.set_step(0)

    def set_step(self, step: int) -> None:
        """Show a step and update progress, navigation, and scroll position."""
        if not 0 <= step < len(self._steps):
            raise IndexError(f"Wizard step index out of range: {step}")
        if self.stack.count() != len(self._steps):
            raise RuntimeError("The wizard must have one page for each step.")

        self._current_step = step
        self.stack.setCurrentIndex(step)
        page = self.stack.currentWidget()
        if isinstance(page, SingleDirectionScrollArea):
            page.verticalScrollBar().setValue(0)
        self.progress.setValue(step + 1)
        for index, label in enumerate(self.step_labels):
            prefix = "✓" if index < step else str(index + 1)
            label.setText(f"{prefix}  {self._translate(self._steps[index])}")
            label.setEnabled(index <= step)
        self.back.setEnabled(step > 0)
        final_step = step == len(self._steps) - 1
        button_text = self._finish_text if final_step else self._next_text
        self.yesButton.setText(self._translate(button_text))
        self.yesButton.setDefault(True)
        self.error.show_message("")
        self.step_changed(step)

    def validate_step(self, step: int) -> bool:
        """Validate a page and prepare any data needed to advance.

        Return False to keep the current page open. On the final page,
        return True after preparing the value the caller needs.
        """
        return True

    def step_changed(self, step: int) -> None:
        """Handle page-specific UI updates after navigation."""
        pass

    def validate(self) -> bool:
        """Validate the active page, advance, or accept the finished dialog."""
        if self._current_step is None:
            return False
        if not self.validate_step(self._current_step):
            return False
        if self._current_step < len(self._steps) - 1:
            self.set_step(self._current_step + 1)
            return False
        return True

    def _build_progress(self) -> None:
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        self.step_labels = []
        for index, title in enumerate(self._steps):
            if index:
                row.addStretch(1)
            label = StrongBodyLabel(self._translate(title), self)
            self.step_labels.append(label)
            row.addWidget(label)
        self.viewLayout.addLayout(row)
        self.progress = ProgressBar(self)
        self.progress.setRange(0, len(self._steps))
        self.progress.setFixedHeight(4)
        self.viewLayout.addWidget(self.progress)

    def _build_footer(self, back_text: str, cancel_text: str) -> None:
        self.buttonLayout.removeWidget(self.yesButton)
        self.buttonLayout.removeWidget(self.cancelButton)
        self.buttonLayout.setContentsMargins(26, 12, 26, 12)
        self.buttonGroup.setFixedHeight(62)
        self.back = PushButton(self._translate(back_text), self.buttonGroup)
        self.back.clicked.connect(self._go_back)
        self.buttonLayout.addWidget(self.back)
        self.buttonLayout.addStretch()
        self.cancelButton.setText(self._translate(cancel_text))
        self.buttonLayout.addWidget(self.cancelButton)
        self.buttonLayout.addWidget(self.yesButton)
        for button in (self.back, self.cancelButton, self.yesButton):
            button.setMinimumWidth(92)

    def _go_back(self) -> None:
        if self._current_step is not None and self._current_step > 0:
            self.set_step(self._current_step - 1)
