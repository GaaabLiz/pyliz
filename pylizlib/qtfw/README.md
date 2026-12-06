# Qt Fluent Widgets

`pylizlib.qtfw` provides components based on PySide6-Fluent-Widgets for settings
and desktop interfaces. It includes configuration models, validators,
reusable widgets, and helpers for composing UIs.

## Main areas

| Package | Contents |
| --- | --- |
| `domain/` | Models for settings and software data |
| `model/` | Validators and helpers for Fluent configuration |
| `widgets/` | Cards, dialogs, inputs, progress indicators, and text elements |
| `util/` | Helpers for layouts and UI operations |
| `ui/` | Reusable Fluent forms, dialogs, tables, settings, cards, and wizards |

## Dependencies and tests

The `qtfw` extra installs PySide6 and PySide6-Fluent-Widgets:

```bash
uv sync --extra qtfw
```

Unit tests are under `test/unit/qtfw/`; tests for composed workflows are under
`test/integration/qtfw/`. For general Qt components, see [qt/README.md](../qt/README.md).

## Multi-step dialogs

WizardDialog handles page navigation, progress, scrollable content, common buttons,
and per-page validation. Subclasses build their own pages and own the data they collect.
The following workspace setup example shows how the template also fits forms unrelated
to Snappy:

    from PySide6.QtWidgets import QLineEdit, QWidget
    from qfluentwidgets import BodyLabel

    from pylizlib.qtfw.ui import WizardDialog
    from pylizlib.qtfw.ui.forms import field


    class WorkspaceWizard(WizardDialog):
        def __init__(self, parent: QWidget):
            super().__init__("New workspace", ("Details", "Review"), parent)
            page, layout = self.add_step_page(
                "Workspace details", "Choose a name for the workspace."
            )
            self.name = QLineEdit(page)
            field(layout, "Workspace name", self.name)
            review, review_layout = self.add_step_page(
                "Review", "Confirm the workspace name."
            )
            self.summary = BodyLabel(review)
            review_layout.addWidget(self.summary)
            self.result: str | None = None
            self.start()

        def validate_step(self, step: int) -> bool:
            name = self.name.text().strip()
            if step == 0:
                if not name:
                    self.error.show_message("Enter a workspace name.")
                    self.name.setFocus()
                    return False
                self.summary.setText(name)
            else:
                self.result = name
            return True

CardChoices and CardOption provide an exclusive, keyboard-accessible set of
Fluent choice cards for the pages a wizard or another form needs.

## Shared view components

StatefulScrollFrame provides a title area, scrollable content layout, and an
updating view with determinate or indeterminate progress. Pass a translator for
the default progress and cancel labels:

    from pylizlib.qtfw.ui import StatefulScrollFrame

    frame = StatefulScrollFrame("Reports", subtitle="Recent activity", translate=translate)
    frame.install_label_title()
    content = frame.get_scroll_layout()
    content.addWidget(report_widget)
    frame.install_scroll_on(frame.master_layout)

FluentColumnWeightedTableView and FluentColumnWeightedTableWidget provide
shared styling, selection and editing behavior, draggable and resizable
headers, and optional weighted column sizing. Configure those defaults with
FluentTableOptions, then override any specific option for an individual table:

    from PySide6.QtWidgets import QAbstractItemView, QHeaderView

    from pylizlib.qtfw.ui import FluentColumnWeightedTableView, FluentTableOptions

    options = FluentTableOptions(
        column_weights=(0.2, 0.3, 0.5),
        selection_mode=QAbstractItemView.SelectionMode.ExtendedSelection,
        horizontal_header_resize_mode=QHeaderView.ResizeMode.Interactive,
        columns_movable=True,
    )
    table = FluentColumnWeightedTableView(parent, options=options)

The legacy ``column_weights`` constructor argument remains available. Call
``set_table_options`` to replace all settings or ``set_column_weights`` to
change only the relative widths after construction. For model-specific column
identifiers, ``pylizlib.qt.widget.table`` also provides helpers to restore and
read a visual order and to apply hidden-column preferences.

OptionsComboSettingCard receives the configuration object and item from the
caller, so it does not depend on process-wide settings:

    from pylizlib.qtfw.ui import OptionsComboSettingCard

    card = OptionsComboSettingCard(
        config, item, FluentIcon.SETTING, "Display mode", "Choose a layout",
        format_option=str.title,
    )

StatisticCard displays a configurable title, value, and subtitle. HelpTopicCard
emits its topic identifier when clicked, and HelpDetailsDialog displays the
corresponding long-form text. Both are independent of any application's help data.

AlignedTextDiffDialog displays two versions of text in synchronized panes. Pass rows that are
already aligned; use ``None`` for a blank side and set the second tuple value to highlight a
changed line. The dialog displays the comparison but leaves diff calculation to the caller:

    from pylizlib.qtfw.ui import AlignedTextDiffDialog

    dialog = AlignedTextDiffDialog(
        "notes.txt",
        parent,
        left_heading="Saved version",
        right_heading="Current version",
        left_lines=(("old line", True), ("same line", False)),
        right_lines=(("new line", True), ("same line", False)),
        translate=translate,
    )
    dialog.exec()

SnapshotComparisonDialog displays a ``SnapshotComparisonReport`` and emits a
``file_diff_requested`` signal for the selected modified file. The application
loads the detailed comparison and passes it back to ``show_file_diff``; the
dialog does not perform snapshot operations itself:

    from pylizlib.qtfw.ui import SnapshotComparisonDialog

    dialog = SnapshotComparisonDialog(
        report,
        parent,
        snapshot_path=snapshot_path,
        translate=translate,
    )
    dialog.file_diff_requested.connect(load_file_diff)
    if dialog.exec():
        apply_local_changes()

Pass ``table_options`` and ``table_widget_type`` when an application needs its
own Fluent table defaults. The default table and action labels can also be
translated through the ``translate`` callback.
