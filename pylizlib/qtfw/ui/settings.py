"""Reusable Fluent setting cards."""

from collections.abc import Callable

from PySide6.QtCore import QSignalBlocker
from qfluentwidgets import ComboBox, FluentIcon, OptionsConfigItem, QConfig, SettingCard


class OptionsComboSettingCard(SettingCard):
    """Edit an options setting through an injected Fluent configuration.

    The card does not access application-global configuration. Callers provide
    the QConfig instance that owns the item.
    """

    def __init__(
        self,
        config: QConfig,
        item: OptionsConfigItem,
        icon: FluentIcon,
        title: str,
        content: str,
        *,
        format_option: Callable[[object], str] = str,
    ):
        """Create a combo card bound to an injected configuration item.

        Args:
            config: The QConfig instance that owns the item.
            item: An OptionsConfigItem whose options populate the combo box.
            icon: Fluent icon shown by the setting card.
            title: Setting title.
            content: Supporting text shown by the setting card.
            format_option: Converts each stored option to its display label.
        """
        super().__init__(icon, title, content)
        self._config = config
        self._item = item
        self.combo_box = ComboBox(self)
        for value in item.options:
            self.combo_box.addItem(format_option(value), userData=value)
        self.hBoxLayout.addWidget(self.combo_box)
        self.hBoxLayout.addSpacing(16)

        self.combo_box.currentIndexChanged.connect(self._save_index)
        item.valueChanged.connect(self.set_value)
        self.set_value(config.get(item))

    def set_value(self, value: object) -> None:
        """Display an externally updated setting without writing it back."""
        with QSignalBlocker(self.combo_box):
            self.combo_box.setCurrentIndex(self.combo_box.findData(value))

    def _save_index(self, index: int) -> None:
        if index >= 0:
            self._config.set(self._item, self.combo_box.itemData(index))
