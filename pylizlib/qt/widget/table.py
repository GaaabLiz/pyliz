"""Reusable column layout and ordering helpers for Qt tables."""

from collections.abc import Hashable, Sequence
from typing import TypeVar

from PySide6.QtGui import QResizeEvent
from PySide6.QtWidgets import QTableView, QTableWidget

ColumnKey = TypeVar("ColumnKey", bound=Hashable)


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


def _validated_column_keys(
    table: QTableView | QTableWidget,
    column_keys: Sequence[ColumnKey],
) -> tuple[ColumnKey, ...]:
    """Return keys after checking they map one-to-one to table sections."""
    keys = tuple(column_keys)
    if len(keys) != table.horizontalHeader().count():
        raise ValueError("column_keys must contain one key for each table column")
    if len(set(keys)) != len(keys):
        raise ValueError("column_keys must be unique")
    return keys


def restore_column_order(
    table: QTableView | QTableWidget,
    column_keys: Sequence[ColumnKey],
    saved_order: Sequence[ColumnKey],
) -> tuple[ColumnKey, ...]:
    """Restore visual order from stable keys and return the resulting order.

    Unknown and repeated saved keys are ignored. Columns added since the order
    was saved are appended in their current logical order. The header's signals
    are blocked while sections move, so callers do not persist a partial order.

    Args:
        table: The table whose horizontal header should be reordered.
        column_keys: Unique stable keys in the table model's logical order.
        saved_order: Previously saved stable keys in visual order.

    Returns:
        The complete visual order after restoring the saved order.

    Raises:
        ValueError: If keys do not map one-to-one to the table columns.
    """
    keys = _validated_column_keys(table, column_keys)
    key_to_logical_index = {key: index for index, key in enumerate(keys)}
    desired_order: list[ColumnKey] = []
    for key in saved_order:
        if key in key_to_logical_index and key not in desired_order:
            desired_order.append(key)
    desired_order.extend(key for key in keys if key not in desired_order)

    header = table.horizontalHeader()
    signals_were_blocked = header.blockSignals(True)
    try:
        for target_visual_index, key in enumerate(desired_order):
            logical_index = key_to_logical_index[key]
            current_visual_index = header.visualIndex(logical_index)
            if current_visual_index != target_visual_index:
                header.moveSection(current_visual_index, target_visual_index)
    finally:
        header.blockSignals(signals_were_blocked)

    return tuple(desired_order)


def current_column_order(
    table: QTableView | QTableWidget,
    column_keys: Sequence[ColumnKey],
) -> tuple[ColumnKey, ...]:
    """Return stable column keys in their current visual order."""
    keys = _validated_column_keys(table, column_keys)
    header = table.horizontalHeader()
    return tuple(keys[header.logicalIndex(visual_index)] for visual_index in range(header.count()))


def apply_column_visibility(
    table: QTableView | QTableWidget,
    column_keys: Sequence[ColumnKey],
    hidden_keys: Sequence[ColumnKey],
    *,
    always_visible: Sequence[ColumnKey] = (),
) -> None:
    """Apply hidden-column preferences using stable keys.

    Keys listed in ``always_visible`` remain visible even if they also appear
    in ``hidden_keys``. Weighted tables refit once after the visibility changes.

    Args:
        table: The table whose columns should be shown or hidden.
        column_keys: Unique stable keys in the table model's logical order.
        hidden_keys: Stable keys that should be hidden when present.
        always_visible: Keys that must stay visible.

    Raises:
        ValueError: If keys do not map one-to-one to the table columns.
    """
    keys = _validated_column_keys(table, column_keys)
    hidden = set(hidden_keys)
    required = set(always_visible)
    for logical_index, key in enumerate(keys):
        table.setColumnHidden(logical_index, key not in required and key in hidden)

    fit_columns = getattr(table, "fit_columns", None)
    if callable(fit_columns):
        fit_columns()


class ColumnWeightedTableMixin:
    """Share column sizing and resize handling with Qt table subclasses.

    Place the mixin before QTableView or QTableWidget in the inheritance list.
    """

    def _initialize_column_weights(
        self,
        weights: Sequence[float],
        *,
        fit_columns_on_resize: bool = True,
    ) -> None:
        self._column_weights = tuple(weights)
        self._fit_columns_on_resize = fit_columns_on_resize

    def set_column_weights(self, weights: Sequence[float]) -> None:
        """Replace the relative column widths and apply them immediately."""
        self._column_weights = tuple(weights)
        self.fit_columns()

    def fit_columns(self) -> None:
        """Fit configured visible columns to the current viewport."""
        fit_table_columns(self, self._column_weights)

    def _on_section_count_changed(self, *_: int) -> None:
        """Refit after a model or item table gains or loses columns."""
        if self._fit_columns_on_resize:
            self.fit_columns()

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        if self._fit_columns_on_resize:
            self.fit_columns()


class ColumnWeightedTableView(ColumnWeightedTableMixin, QTableView):
    """A model-backed Qt table that sizes columns by relative weights.

    Args:
        parent: Optional parent widget.
        column_weights: Relative widths for columns in model order.
    """

    def __init__(
        self,
        parent=None,
        *,
        column_weights: Sequence[float] = (),
        fit_columns_on_resize: bool = True,
    ):
        self._initialize_column_weights(
            column_weights,
            fit_columns_on_resize=fit_columns_on_resize,
        )
        super().__init__(parent)
        self.horizontalHeader().sectionCountChanged.connect(self._on_section_count_changed)


class ColumnWeightedTableWidget(ColumnWeightedTableMixin, QTableWidget):
    """An item-based Qt table that sizes columns by relative weights.

    Args:
        parent: Optional parent widget.
        column_weights: Relative widths for columns in item order.
    """

    def __init__(
        self,
        parent=None,
        *,
        column_weights: Sequence[float] = (),
        fit_columns_on_resize: bool = True,
    ):
        self._initialize_column_weights(
            column_weights,
            fit_columns_on_resize=fit_columns_on_resize,
        )
        super().__init__(parent)
        self.horizontalHeader().sectionCountChanged.connect(self._on_section_count_changed)
