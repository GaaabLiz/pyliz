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
| `ui/` | Reusable Fluent forms, selectors, confirmations, notifications, wizards, and choice cards |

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
