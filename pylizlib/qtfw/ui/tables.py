"""Column-weighted tables based on PySide6-Fluent-Widgets."""

from collections.abc import Sequence

from PySide6.QtWidgets import QWidget
from qfluentwidgets import TableView, TableWidget

from pylizlib.qt.widget.table import ColumnWeightedTableMixin


class FluentColumnWeightedTableView(ColumnWeightedTableMixin, TableView):
    """A Fluent model-backed table that sizes columns by relative weights.

    Args:
        parent: Optional parent widget.
        column_weights: Relative widths for columns in model order.
    """

    def __init__(self, parent: QWidget | None = None, *, column_weights: Sequence[float] = ()):
        self._initialize_column_weights(column_weights)
        super().__init__(parent)


class FluentColumnWeightedTableWidget(ColumnWeightedTableMixin, TableWidget):
    """A Fluent item-based table that sizes columns by relative weights.

    Args:
        parent: Optional parent widget.
        column_weights: Relative widths for columns in item order.
    """

    def __init__(self, parent: QWidget | None = None, *, column_weights: Sequence[float] = ()):
        self._initialize_column_weights(column_weights)
        super().__init__(parent)
