"""Shared context-data cleanup helper for bot handlers.

Conversation handlers keep workflow state in ``context.user_data``. When a
workflow ends (cancel, completion, error) every key it touched must be
dropped so stale state cannot leak into the next run. Each handler module
owns its own ``_*_KEYS`` list and its own ``_clear_*_context`` wrapper;
this module owns the loop that pops them.
"""

from telegram.ext import ContextTypes


def clear_user_data_keys(context: ContextTypes.DEFAULT_TYPE, keys: list[str]) -> None:
    """Remove the given keys from ``context.user_data``.

    No-op when ``context.user_data`` is None (e.g. conversations started
    before persistence was available) — handlers must not crash on cleanup.

    Args:
        context: The PTB context whose user_data should be cleaned
        keys: Context data keys to remove (missing keys are ignored)
    """
    if context.user_data is None:
        return
    for key in keys:
        context.user_data.pop(key, None)
