"""Unit tests for the /accounts "list" action with balances (admin_accounts.py).

Covers the `action == "list"` branch of _dispatch_accounts_action, driven via
handle_accounts_action_selection with cq.data == "accounts_action:list".
Expected line format (user-specified): "• 20: Взносы (12 345 ₽)".
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from telegram import CallbackQuery, Message, Update
from telegram.ext import ContextTypes

from src.bot.handlers.admin_accounts import (
    States,
    handle_accounts_action_selection,
)
from src.models.account import Account, AccountType
from src.services.locale_service import format_currency
from src.services.localizer import t


@pytest.fixture
def mock_context():
    context = MagicMock(spec=ContextTypes.DEFAULT_TYPE)
    context.user_data = {}
    return context


@pytest.fixture
def mock_session():
    """Async context manager standing in for AsyncSessionLocal()."""
    session = MagicMock()
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=None)
    session.execute = AsyncMock()
    return session


def make_account(account_id, name):
    account = MagicMock(spec=Account)
    account.id = account_id
    account.name = name
    account.account_type = AccountType.ORGANIZATION
    return account


def callback_update(data):
    """Build a mock Update carrying a callback_query with the given data."""
    update = MagicMock(spec=Update)
    update.message = None
    update.callback_query = MagicMock(spec=CallbackQuery)
    update.callback_query.answer = AsyncMock()
    update.callback_query.data = data
    update.callback_query.message = MagicMock(spec=Message)
    update.callback_query.message.reply_text = AsyncMock()
    update.callback_query.edit_message_text = AsyncMock()
    return update


def set_org_accounts(session, accounts):
    scalars = MagicMock()
    scalars.all.return_value = accounts
    result = MagicMock()
    result.scalars.return_value = scalars
    session.execute = AsyncMock(return_value=result)


def set_balances(balances_by_account_id):
    """Patch BalanceCalculationService as read by admin_accounts."""
    balance_service = MagicMock()
    balance_service.calculate_account_balance_with_display = AsyncMock(
        side_effect=lambda account_id: SimpleNamespace(
            balance=balances_by_account_id[account_id],
            invert_for_display=False,
        )
    )
    return patch(
        "src.bot.handlers.admin_accounts.BalanceCalculationService",
        return_value=balance_service,
    )


# --- list action with balances ---


@pytest.mark.asyncio
async def test_list_line_includes_formatted_balance(mock_context, mock_session):
    update = callback_update("accounts_action:list")
    set_org_accounts(mock_session, [make_account(20, "Взносы")])

    with patch("src.bot.handlers.admin_accounts.AsyncSessionLocal", return_value=mock_session):
        with set_balances({20: 12345.0}):
            state = await handle_accounts_action_selection(update, mock_context)

    assert state == States.END
    text = update.callback_query.edit_message_text.call_args[0][0]
    assert f"• 20: Взносы ({format_currency(12345.0)})" in text
    assert t("msg_accounts_list_title") in text


@pytest.mark.asyncio
async def test_list_multiple_accounts_one_line_each(mock_context, mock_session):
    update = callback_update("accounts_action:list")
    accounts = [make_account(21, "Абонентская плата"), make_account(22, "Ремонт фонда")]
    set_org_accounts(mock_session, accounts)

    with patch("src.bot.handlers.admin_accounts.AsyncSessionLocal", return_value=mock_session):
        with set_balances({21: 1000.0, 22: 250.0}):
            state = await handle_accounts_action_selection(update, mock_context)

    assert state == States.END
    text = update.callback_query.edit_message_text.call_args[0][0]
    lines = text.splitlines()
    account_lines = [line for line in lines if line.startswith("• ")]
    assert account_lines == [
        f"• 21: Абонентская плата ({format_currency(1000.0)})",
        f"• 22: Ремонт фонда ({format_currency(250.0)})",
    ]


@pytest.mark.asyncio
async def test_list_balance_query_uses_each_account_id(mock_context, mock_session):
    update = callback_update("accounts_action:list")
    set_org_accounts(mock_session, [make_account(21, "A"), make_account(22, "B")])

    balance_service = MagicMock()
    balance_service.calculate_account_balance_with_display = AsyncMock(
        side_effect=lambda account_id: SimpleNamespace(balance=10.0, invert_for_display=False)
    )

    with patch("src.bot.handlers.admin_accounts.AsyncSessionLocal", return_value=mock_session):
        with patch(
            "src.bot.handlers.admin_accounts.BalanceCalculationService",
            return_value=balance_service,
        ):
            await handle_accounts_action_selection(update, mock_context)

    called_ids = [
        c[0][0] for c in balance_service.calculate_account_balance_with_display.await_args_list
    ]
    assert called_ids == [21, 22]


@pytest.mark.asyncio
async def test_list_negative_balance_displayed_as_is(mock_context, mock_session):
    """Negative balances are shown as-is, minus sign included, no special casing."""
    update = callback_update("accounts_action:list")
    set_org_accounts(mock_session, [make_account(20, "Взносы")])

    with patch("src.bot.handlers.admin_accounts.AsyncSessionLocal", return_value=mock_session):
        with set_balances({20: -1234.56}):
            state = await handle_accounts_action_selection(update, mock_context)

    assert state == States.END
    text = update.callback_query.edit_message_text.call_args[0][0]
    assert f"• 20: Взносы ({format_currency(-1234.56)})" in text
    assert "-" in text


@pytest.mark.asyncio
async def test_list_zero_balance_shown(mock_context, mock_session):
    update = callback_update("accounts_action:list")
    set_org_accounts(mock_session, [make_account(20, "Взносы")])

    with patch("src.bot.handlers.admin_accounts.AsyncSessionLocal", return_value=mock_session):
        with set_balances({20: 0.0}):
            state = await handle_accounts_action_selection(update, mock_context)

    assert state == States.END
    text = update.callback_query.edit_message_text.call_args[0][0]
    assert f"• 20: Взносы ({format_currency(0.0)})" in text


@pytest.mark.asyncio
async def test_list_invoices_display_only_balance(mock_context, mock_session):
    """INVOICES display mode is never set for ORGANIZATION accounts; the raw
    balance is shown without inversion."""
    update = callback_update("accounts_action:list")
    set_org_accounts(mock_session, [make_account(20, "Взносы")])

    with patch("src.bot.handlers.admin_accounts.AsyncSessionLocal", return_value=mock_session):
        with set_balances({20: -500.0}):
            await handle_accounts_action_selection(update, mock_context)

    text = update.callback_query.edit_message_text.call_args[0][0]
    assert f"• 20: Взносы ({format_currency(-500.0)})" in text


# --- empty list ---


@pytest.mark.asyncio
async def test_list_empty_accounts_message_unchanged(mock_context, mock_session):
    update = callback_update("accounts_action:list")
    set_org_accounts(mock_session, [])

    with patch("src.bot.handlers.admin_accounts.AsyncSessionLocal", return_value=mock_session):
        with set_balances({}):
            state = await handle_accounts_action_selection(update, mock_context)

    assert state == States.END
    update.callback_query.edit_message_text.assert_called_once_with(t("msg_accounts_empty"))


# --- other action branches untouched ---


@pytest.mark.asyncio
async def test_create_branch_unchanged(mock_context, mock_session):
    update = callback_update("accounts_action:create")

    with patch("src.bot.handlers.admin_accounts.AsyncSessionLocal", return_value=mock_session):
        state = await handle_accounts_action_selection(update, mock_context)

    assert state == States.INPUT_CREATE_NAME
    update.callback_query.edit_message_text.assert_called_once_with(
        t("prompt_accounts_create_name")
    )


@pytest.mark.asyncio
async def test_update_branch_unchanged(mock_context, mock_session):
    update = callback_update("accounts_action:update")
    set_org_accounts(mock_session, [make_account(20, "Взносы")])

    with patch("src.bot.handlers.admin_accounts.AsyncSessionLocal", return_value=mock_session):
        state = await handle_accounts_action_selection(update, mock_context)

    assert state == States.SELECT_ACCOUNT_FOR_UPDATE
    call = update.callback_query.edit_message_text.call_args
    assert call[0][0] == t("prompt_accounts_update_select")
    assert call.kwargs.get("reply_markup") is not None


@pytest.mark.asyncio
async def test_delete_branch_unchanged(mock_context, mock_session):
    update = callback_update("accounts_action:delete")
    set_org_accounts(mock_session, [make_account(20, "Взносы")])

    with patch("src.bot.handlers.admin_accounts.AsyncSessionLocal", return_value=mock_session):
        state = await handle_accounts_action_selection(update, mock_context)

    assert state == States.SELECT_ACCOUNT_FOR_DELETE
    call = update.callback_query.edit_message_text.call_args
    assert call[0][0] == t("prompt_accounts_delete_select")
    assert call.kwargs.get("reply_markup") is not None


@pytest.mark.asyncio
async def test_unknown_action_unchanged(mock_context, mock_session):
    update = callback_update("accounts_action:unknown")

    with patch("src.bot.handlers.admin_accounts.AsyncSessionLocal", return_value=mock_session):
        state = await handle_accounts_action_selection(update, mock_context)

    assert state == States.END
    update.callback_query.edit_message_text.assert_called_once_with(t("err_unknown_action"))
