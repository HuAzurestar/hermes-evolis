"""Hermes plugin entry for the Evolis installer (no hooks or tools in PR02)."""


def register(ctx):
    """Allow Hermes to load the entry; hook and tool registration land separately."""
