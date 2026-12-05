"""Exercise the reusable widgets without importing Snappy."""

import pytest

pytest.importorskip("qfluentwidgets")

from PySide6.QtWidgets import QApplication, QWidget

from pylizlib.qtfw.ui.confirmation import ConfirmationSection, OperationConfirmationDialog
from pylizlib.qtfw.ui.forms import DefinitionsDialog
from pylizlib.qtfw.ui.selection import ReferenceDialog


def test_filter_preserves_checked_references():
    app = QApplication.instance() or QApplication([])
    parent = QWidget()
    dialog = ReferenceDialog("Choose", [("a", "Alpha"), ("b", "Beta")], parent, checked=("a", "b"))
    dialog.search.setText("Beta")
    assert dialog.filtered.rowCount() == 1
    assert dialog.validate()
    assert dialog.checked == ("a", "b")
    assert app is not None


def test_dialog_labels_and_confirmation_defaults():
    app = QApplication.instance() or QApplication([])
    parent = QWidget()
    dialog = DefinitionsDialog("Items", parent, ("x",), str, lambda *_: None, lambda _: None, translate=str.upper)
    assert dialog.yesButton.text() == "SAVE"
    confirmation = OperationConfirmationDialog([ConfirmationSection("Items", ["<literal>"])], "Confirm", "Review", "Delete", parent, cancel_text="Keep")
    assert confirmation.cancelButton.text() == "Keep"
    assert confirmation.cancelButton.isDefault()
    assert not confirmation.yesButton.autoDefault()
    assert app is not None
