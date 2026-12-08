# Qt

`pylizlib.qt` contains PySide6-based components for desktop interfaces:
configuration and preferences, menus and toolbars, graphical resources,
widgets, and background tasks.

## Main areas

| Package or module | Contents |
| --- | --- |
| `domain/` | Types for configuration, preferences, themes, resources, and menus |
| `handler/` | Configuration, action, toolbar, and concurrent-operation handling |
| `util/` | Action creation and helpers for layouts and preferences |
| `widget/` | Reusable widgets such as path selectors and status bars |
| `scripts.py` | Generation of Qt resources and Python modules from `.qrc` and CSS files |
| `debug/` | Support for inspecting operations during development |

`Operation` and `OperationRunner` organize tasks, signals, progress, cancellation,
and concurrent execution. `ResHandler` and the types in `domain/` handle
graphical resources and themes.

`ShellRunner` waits 0.5 seconds after sending SIGTERM to a cancelled POSIX
command before forcing it down. Configure that interval for a runner with
`ShellRunner(cancellation_grace_period_seconds=2.0)`; zero requests immediate
force termination. The value also remains mutable so an application can update
it when its settings change.

To show the ETA at startup, pass an initial duration in seconds with
`OperationInfo("Search", "Search files", estimated_duration=8.0)`. The estimate
is recalibrated as tasks progress. Without an initial duration, the ETA appears
after two distinct progress updates, so preparation before the first update is
excluded from the work-rate calculation. The `op_eta_update` signal is emitted
whenever the displayed value changes.

## Dependencies and tests

Install the `qt` extra to use these components:

```bash
uv sync --extra qt
```

Unit tests are under `test/unit/qt/`; workflows using real widgets are under
`test/integration/qt/`.

## Weighted table columns

ColumnWeightedTableView and ColumnWeightedTableWidget size configured visible
columns by relative weights and recalculate after the table is resized. They
leave columns without a weight unchanged and refit when a model adds or removes
columns. The helpers in the same module restore a visual order from stable
column keys, read the current order, and apply hidden-column preferences while
keeping required columns visible.

    from pylizlib.qt.widget.table import ColumnWeightedTableView

    table = ColumnWeightedTableView(parent, column_weights=(0.2, 0.3, 0.5))

For a model that exposes stable column identifiers, restore and store the
visual order without coupling it to translated header text:

    from pylizlib.qt.widget.table import (
        apply_column_visibility,
        current_column_order,
        restore_column_order,
    )

    column_keys = model.column_keys()
    restore_column_order(table, column_keys, saved_order)
    apply_column_visibility(table, column_keys, hidden_keys, always_visible=("name",))
    saved_order = current_column_order(table, column_keys)
