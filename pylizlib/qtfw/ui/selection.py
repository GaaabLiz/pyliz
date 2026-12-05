"""Searchable pickers for keyed references."""

from collections.abc import Callable, Iterable

from PySide6.QtCore import QSortFilterProxyModel, Qt, Signal
from PySide6.QtGui import QStandardItem, QStandardItemModel
from PySide6.QtWidgets import QSizePolicy, QWidget
from qfluentwidgets import FluentIcon, ListView, PushButton, SearchLineEdit

from pylizlib.qtfw.ui.forms import FormDialog


class ReferenceDialog(FormDialog):
    """Filter potentially large collections using a model-backed list."""

    def __init__(
        self,
        title: str,
        items: Iterable[tuple[str, str]],
        parent: QWidget,
        *,
        checked: tuple[str, ...] | None = None,
        translate: Callable[[str], str] = str,
    ):
        super().__init__(title, parent, translate=translate)
        self.widget.setFixedWidth(min(540, max(320, parent.width() - 48)))
        self.yesButton.setText(translate("Select"))
        self.yesButton.setEnabled(False)
        self.selected: str | None = None
        self.checked = checked
        if checked is not None:
            self.yesButton.setEnabled(True)

        self.search = SearchLineEdit(self)
        self.search.setPlaceholderText(translate("Filter options…"))
        self.list = ListView(self)
        self.list.setMinimumHeight(216)
        self.model = QStandardItemModel(self)
        for key, label in items:
            row = QStandardItem(label)
            row.setEditable(False)
            row.setToolTip(label)
            row.setData(key, Qt.ItemDataRole.UserRole)
            if checked is not None:
                row.setCheckable(True)
                row.setCheckState(Qt.CheckState.Checked if key in checked else Qt.CheckState.Unchecked)
            self.model.appendRow(row)
        self.filtered = QSortFilterProxyModel(self)
        self.filtered.setSourceModel(self.model)
        self.filtered.setFilterCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        self.list.setModel(self.filtered)
        form = self.form()
        form.addRow(self.search)
        form.addRow(self.list)

        self.search.textChanged.connect(self._filter)
        self.search.returnPressed.connect(self.yesButton.click)
        if checked is None:
            self.list.doubleClicked.connect(lambda _index: self.yesButton.click())
            self.list.selectionModel().currentChanged.connect(self._selection_changed)

    def showEvent(self, e):
        super().showEvent(e)
        self.search.setFocus()

    def _filter(self, value: str):
        self.filtered.setFilterFixedString(value)
        self.list.setCurrentIndex(self.filtered.index(0, 0))

    def _selection_changed(self, current, _previous):
        self.yesButton.setEnabled(current.isValid())

    def validate(self) -> bool:
        if self.checked is not None:
            self.checked = tuple(item.data(Qt.ItemDataRole.UserRole) for row in range(self.model.rowCount()) if (item := self.model.item(row)).checkState() == Qt.CheckState.Checked)
            return True
        index = self.list.currentIndex()
        if not index.isValid():
            return False
        self.selected = index.data(Qt.ItemDataRole.UserRole)
        return True


class ReferencePicker(PushButton):
    """Open a searchable picker for keyed items."""

    changed = Signal()

    def __init__(
        self,
        title: str,
        placeholder: str,
        dialog_parent: QWidget,
        parent: QWidget,
        *,
        translate: Callable[[str], str] = str,
    ):
        super().__init__(parent=parent)
        self.setIcon(FluentIcon.SEARCH)
        self.translate = translate
        self.title = title
        self.placeholder = placeholder
        self.dialog_parent = dialog_parent
        self.options: dict[str, str] = {}
        self.value: str | None = None
        self._unavailable = ""
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.clicked.connect(self._choose)
        self._update_text()

    def set_options(self, options: Iterable[tuple[str, str]], *, single_default: bool = False):
        self.options = dict(options)
        value = self.value if self.value in self.options else None
        if value is None and single_default and len(self.options) == 1:
            value = next(iter(self.options))
        self.select(value)

    def select(self, key: str | None, *, unavailable: str = ""):
        previous = self.value
        self.value = key
        self._unavailable = unavailable
        self._update_text()
        if key != previous:
            self.changed.emit()

    def label(self) -> str:
        if self.value is None:
            return ""
        return self.options.get(self.value, self._unavailable)

    def _update_text(self):
        label = self.label()
        self.setText(label or self.placeholder)
        self.setAccessibleName(self.title)
        self.setToolTip(label or self.placeholder)
        self.setEnabled(bool(self.options))

    def _choose(self):
        dialog = ReferenceDialog(self.title, self.options.items(), self.dialog_parent, translate=self.translate)
        if dialog.exec() and dialog.selected is not None:
            self.select(dialog.selected)
