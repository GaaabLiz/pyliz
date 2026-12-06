"""Errors from edits to structured text documents."""


class StructuredTextError(ValueError):
    """Describe a failed edit with a message template and its formatting values."""

    def __init__(self, template: str, **values: str):
        self.template = template
        self.values = values
        super().__init__(template.format(**values))
