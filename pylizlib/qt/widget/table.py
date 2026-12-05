"""Column sizing helpers for Qt item and model tables."""

from collections.abc import Sequence

from PySide6.QtGui import QResizeEvent
from PySide6.QtWidgets import QTableView, QTableWidget


def fit_table_columns(table: QTableView | QTableWidget, weights: Sequence[float]) -> None:
    """Fit visible columns to the viewport using relative width weights.

    Columns without a corresponding weight are left unchanged. Hidden columns
    do not consume viewport width.

    Args:
        table: A Qt item-based or model-backed table.
        weights: Relative widths, in column order.
    """
    width = table.viewport().width()
    visible = [(column, weight) for column, weight in enumerate(weights[: table.horizontalHeader().count()]) if not table.isColumnHidden(column)]
    total = sum(weight for _, weight in visible)
    if width <= 0 or total <= 0 or not visible:
        return

    remaining = width
    for column, weight in visible[:-1]:
        table.setColumnWidth(column, int(width * weight / total))
        remaining -= table.columnWidth(column)
    last_column = visible[-1][0]
    minimum_width = table.horizontalHeader().minimumSectionSize()
    table.setColumnWidth(last_column, max(remaining, minimum_width))


class ColumnWeightedTableMixin:
    """Share column sizing and resize handling with Qt table subclasses.

    Place the mixin before QTableView or QTableWidget in the inheritance list.
    """

    def _initialize_column_weights(self, weights: Sequence[float]) -> None:
        self._column_weights = tuple(weights)

    def set_column_weights(self, weights: Sequence[float]) -> None:
        """Replace the relative column widths and apply them immediately."""
        self._column_weights = tuple(weights)
        self.fit_columns()

    def fit_columns(self) -> None:
        """Fit configured visible columns to the current viewport."""
        fit_table_columns(self, self._column_weights)

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self.fit_columns()


class ColumnWeightedTableView(ColumnWeightedTableMixin, QTableView):
    """A model-backed Qt table that sizes columns by relative weights.

    Args:
        parent: Optional parent widget.
        column_weights: Relative widths for columns in model order.
    """

    def __init__(self, parent=None, *, column_weights: Sequence[float] = ()):
        self._initialize_column_weights(column_weights)
        super().__init__(parent)


class ColumnWeightedTableWidget(ColumnWeightedTableMixin, QTableWidget):
    """An item-based Qt table that sizes columns by relative weights.

    Args:
        parent: Optional parent widget.
        column_weights: Relative widths for columns in item order.
    """

    def __init__(self, parent=None, *, column_weights: Sequence[float] = ()):
        self._initialize_column_weights(column_weights)
        super().__init__(parent)
