"""Configurable table templates based on PySide6-Fluent-Widgets."""

from collections.abc import Sequence
from dataclasses import dataclass, replace

from PySide6.QtWidgets import QAbstractItemView, QHeaderView, QWidget
from qfluentwidgets import TableView, TableWidget

from pylizlib.qt.widget.table import ColumnWeightedTableMixin


@dataclass(frozen=True, slots=True)
class FluentTableOptions:
    """Appearance and interaction settings shared by Fluent table templates.

    ``column_weights`` are relative widths in logical column order. Set a
    ``vertical_header_resize_mode`` or ``stretch_last_section`` only when that
    behavior should be overridden from the Fluent widget's own default.
    """

    column_weights: tuple[float, ...] = ()
    fit_columns_on_resize: bool = True
    border_visible: bool = True
    border_radius: int = 8
    word_wrap: bool = False
    horizontal_header_visible: bool = True
    vertical_header_visible: bool = False
    selection_behavior: QAbstractItemView.SelectionBehavior = QAbstractItemView.SelectionBehavior.SelectRows
    selection_mode: QAbstractItemView.SelectionMode = QAbstractItemView.SelectionMode.SingleSelection
    edit_triggers: QAbstractItemView.EditTrigger = QAbstractItemView.EditTrigger.NoEditTriggers
    horizontal_header_resize_mode: QHeaderView.ResizeMode = QHeaderView.ResizeMode.Interactive
    vertical_header_resize_mode: QHeaderView.ResizeMode | None = None
    columns_movable: bool = True
    first_column_movable: bool = True
    stretch_last_section: bool | None = None
    minimum_section_size: int | None = None
    sorting_enabled: bool = False
    alternating_row_colors: bool = False
    show_grid: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "column_weights", tuple(self.column_weights))


def _resolve_options(
    options: FluentTableOptions | None,
    column_weights: Sequence[float] | None,
) -> FluentTableOptions:
    """Combine the options object with the backwards-compatible weights arg."""
    if options is None:
        return FluentTableOptions(column_weights=tuple(column_weights or ()))
    if column_weights is not None:
        return replace(options, column_weights=tuple(column_weights))
    return options


class _FluentTableConfigurationMixin:
    """Apply common settings and expose a small runtime customization API."""

    _table_options: FluentTableOptions

    @property
    def table_options(self) -> FluentTableOptions:
        """Return the immutable options currently applied to this table."""
        return self._table_options

    def set_table_options(self, options: FluentTableOptions) -> None:
        """Apply a complete table configuration after construction."""
        self._table_options = options
        self._initialize_column_weights(
            options.column_weights,
            fit_columns_on_resize=options.fit_columns_on_resize,
        )
        self._apply_table_options(options)
        self.fit_columns()

    def set_column_weights(self, weights: Sequence[float]) -> None:
        """Replace relative column widths without changing other options."""
        self.set_table_options(replace(self._table_options, column_weights=tuple(weights)))

    def _apply_table_options(self, options: FluentTableOptions) -> None:
        self.setBorderVisible(options.border_visible)
        self.setBorderRadius(options.border_radius)
        self.setWordWrap(options.word_wrap)
        self.setSelectionBehavior(options.selection_behavior)
        self.setSelectionMode(options.selection_mode)
        self.setEditTriggers(options.edit_triggers)
        self.setSortingEnabled(options.sorting_enabled)
        self.setAlternatingRowColors(options.alternating_row_colors)
        self.setShowGrid(options.show_grid)

        horizontal_header = self.horizontalHeader()
        horizontal_header.setVisible(options.horizontal_header_visible)
        horizontal_header.setSectionResizeMode(options.horizontal_header_resize_mode)
        horizontal_header.setSectionsMovable(options.columns_movable)
        horizontal_header.setFirstSectionMovable(options.first_column_movable)
        if options.stretch_last_section is not None:
            horizontal_header.setStretchLastSection(options.stretch_last_section)
        if options.minimum_section_size is not None:
            horizontal_header.setMinimumSectionSize(options.minimum_section_size)

        vertical_header = self.verticalHeader()
        vertical_header.setVisible(options.vertical_header_visible)
        if options.vertical_header_resize_mode is not None:
            vertical_header.setSectionResizeMode(options.vertical_header_resize_mode)


class FluentColumnWeightedTableView(
    _FluentTableConfigurationMixin,
    ColumnWeightedTableMixin,
    TableView,
):
    """A configurable Fluent table backed by a Qt item model.

    Args:
        parent: Optional parent widget.
        column_weights: Relative widths in model column order. This remains a
            convenience argument for existing callers; ``options`` can also
            hold the weights alongside the other table settings.
        options: Shared appearance, interaction, and sizing configuration.
    """

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        column_weights: Sequence[float] | None = None,
        options: FluentTableOptions | None = None,
    ):
        resolved_options = _resolve_options(options, column_weights)
        self._initialize_column_weights(
            resolved_options.column_weights,
            fit_columns_on_resize=resolved_options.fit_columns_on_resize,
        )
        super().__init__(parent)
        self.horizontalHeader().sectionCountChanged.connect(self._on_section_count_changed)
        self.set_table_options(resolved_options)


class FluentColumnWeightedTableWidget(
    _FluentTableConfigurationMixin,
    ColumnWeightedTableMixin,
    TableWidget,
):
    """A configurable Fluent item-based table.

    Args:
        parent: Optional parent widget.
        column_weights: Relative widths in item column order. This remains a
            convenience argument for existing callers; ``options`` can also
            hold the weights alongside the other table settings.
        options: Shared appearance, interaction, and sizing configuration.
    """

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        column_weights: Sequence[float] | None = None,
        options: FluentTableOptions | None = None,
    ):
        resolved_options = _resolve_options(options, column_weights)
        self._initialize_column_weights(
            resolved_options.column_weights,
            fit_columns_on_resize=resolved_options.fit_columns_on_resize,
        )
        super().__init__(parent)
        self.horizontalHeader().sectionCountChanged.connect(self._on_section_count_changed)
        self.set_table_options(resolved_options)
