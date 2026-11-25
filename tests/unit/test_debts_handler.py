"""Unit tests for src.bot.handlers.debts (/debts command).

Mock pattern follows tests/unit/test_admin_periods_handlers.py: MagicMock(spec=Update)
with AsyncMock reply_text, patching names at the module the handler reads them from.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from telegram import Message, Update
from telegram import User as TgUser

from src.bot.handlers.debts import handle_debts_command
from src.models.account import Account, AccountType
from src.services.locale_service import format_currency
from src.services.localizer import t


@pytest.fixture
def mock_update():
    """Create a mock Update object for testing."""
    update = MagicMock(spec=Update)
    update.message = MagicMock(spec=Message)
    update.message.from_user = MagicMock(spec=TgUser)
    update.message.from_user.id = 123456789
    update.message.reply_text = AsyncMock()
    update.callback_query = None
    return update


@pytest.fixture
def mock_context():
    """Create a mock Context object for testing."""
    from telegram.ext import ContextTypes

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


def make_user(**roles):
    user = MagicMock()
    user.id = 7
    user.telegram_id = 123456789
    user.is_active = True
    user.is_administrator = False
    user.is_owner = False
    user.is_staff = False
    user.representative_id = None
    for flag, value in roles.items():
        setattr(user, flag, value)
    return user


def make_account(account_id, account_type, user=None):
    account = MagicMock(spec=Account)
    account.id = account_id
    account.name = f"account {account_id}"
    account.account_type = account_type
    account.user = user
    return account


def owner_user(name):
    user = MagicMock()
    user.name = name
    return user


def set_account_rows(session, accounts):
    scalars = MagicMock()
    scalars.all.return_value = accounts
    result = MagicMock()
    result.scalars.return_value = scalars
    session.execute = AsyncMock(return_value=result)


def set_balances(session, balances_by_account_id):
    """Patch BalanceCalculationService to return fixed balances per account id."""

    balance_service = MagicMock()
    balance_service.calculate_account_balance_with_display = AsyncMock(
        side_effect=lambda account_id: SimpleNamespace(
            balance=balances_by_account_id[account_id],
            invert_for_display=False,
        )
    )
    return patch(
        "src.bot.handlers.debts.BalanceCalculationService",
        return_value=balance_service,
    )


def auth_patches(user):
    """Patch auth so that `user` is authenticated and authorized."""
    return [
        patch(
            "src.bot.handlers.debts.get_authenticated_user",
            new=AsyncMock(return_value=user),
        ),
        patch(
            "src.bot.handlers.debts.authorize_role_access",
            new=AsyncMock(return_value=user),
        ),
    ]


# --- authorization ---


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "role",
    ["is_administrator", "is_owner", "is_staff"],
)
async def test_debts_lists_for_each_allowed_role(mock_update, mock_context, mock_session, role):
    """Admin, owner and staff each get the debt list."""
    user = make_user(**{role: True})
    accounts = [make_account(10, AccountType.OWNER, owner_user("Alice"))]
    set_account_rows(mock_session, accounts)

    with patch("src.bot.handlers.debts.AsyncSessionLocal", return_value=mock_session):
        for p in auth_patches(user):
            p.start()
        with set_balances(mock_session, {10: 500.0}):
            await handle_debts_command(mock_update, mock_context)
        for p in auth_patches(user):
            p.stop()

    text = mock_update.message.reply_text.call_args[0][0]
    assert t("msg_debts_title") in text
    assert "Alice" in text
    assert format_currency(500.0) in text


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["is_administrator", "is_owner", "is_staff"])
async def test_debts_passes_expected_roles_to_authorize(
    mock_update, mock_context, mock_session, role
):
    """The handler calls authorize_role_access with the documented role set."""
    user = make_user(**{role: True})
    set_account_rows(mock_session, [])
    authorize = AsyncMock(return_value=user)

    with patch("src.bot.handlers.debts.AsyncSessionLocal", return_value=mock_session):
        with patch(
            "src.bot.handlers.debts.get_authenticated_user",
            new=AsyncMock(return_value=user),
        ):
            with patch("src.bot.handlers.debts.authorize_role_access", new=authorize):
                await handle_debts_command(mock_update, mock_context)

    authorize.assert_awaited_once()
    args = authorize.await_args[0]
    assert args[0] is mock_session
    assert args[1] is user
    assert args[2] == ["is_administrator", "is_owner", "is_staff"]


@pytest.mark.asyncio
async def test_debts_unauthorized_user_gets_generic_error(mock_update, mock_context, mock_session):
    """Active user without any of the roles -> generic error, no debt list."""
    user = make_user()
    set_account_rows(mock_session, [make_account(10, AccountType.OWNER, owner_user("Alice"))])

    with patch("src.bot.handlers.debts.AsyncSessionLocal", return_value=mock_session):
        with patch(
            "src.bot.handlers.debts.get_authenticated_user",
            new=AsyncMock(return_value=user),
        ):
            with patch(
                "src.bot.handlers.debts.authorize_role_access",
                new=AsyncMock(side_effect=HTTPException(status_code=401, detail="NOT_AUTHORIZED")),
            ):
                await handle_debts_command(mock_update, mock_context)

    mock_update.message.reply_text.assert_called_once_with(t("err_processing"))
    sent = mock_update.message.reply_text.call_args[0][0]
    assert t("msg_debts_title") not in sent


@pytest.mark.asyncio
async def test_debts_no_message_returns_silently(mock_update, mock_context):
    mock_update.message = None
    await handle_debts_command(mock_update, mock_context)
    assert mock_update.message is None


# --- account selection / balances ---


@pytest.mark.asyncio
async def test_debts_ignores_organization_accounts(mock_update, mock_context, mock_session):
    """Only OWNER accounts are considered, even with a positive balance.

    The mock session returns whatever the emulated DB would yield, so the
    account_type filter is asserted separately in
    test_debts_query_filters_owner_accounts; here the org row is absent from
    the result set and must not appear in the output.
    """
    user = make_user(is_administrator=True)
    owner = make_account(10, AccountType.OWNER, owner_user("Alice"))
    set_account_rows(mock_session, [owner])

    with patch("src.bot.handlers.debts.AsyncSessionLocal", return_value=mock_session):
        for p in auth_patches(user):
            p.start()
        with set_balances(mock_session, {10: 100.0, 20: 999.0}):
            await handle_debts_command(mock_update, mock_context)
        for p in auth_patches(user):
            p.stop()

    # The org account must not reach the balance service nor the output.
    text = mock_update.message.reply_text.call_args[0][0]
    assert "Dues" not in text
    assert t("msg_debts_title") in text


@pytest.mark.asyncio
async def test_debts_query_filters_owner_accounts(mock_update, mock_context, mock_session):
    """The emitted SELECT filters on account_type == OWNER."""
    user = make_user(is_administrator=True)
    set_account_rows(mock_session, [])

    with patch("src.bot.handlers.debts.AsyncSessionLocal", return_value=mock_session):
        for p in auth_patches(user):
            p.start()
        with set_balances(mock_session, {}):
            await handle_debts_command(mock_update, mock_context)
        for p in auth_patches(user):
            p.stop()

    stmt = mock_session.execute.await_args[0][0]
    whereclause = str(stmt.whereclause.compile(compile_kwargs={"literal_binds": True}))
    # The persisted enum value is "owner" (AccountType is a str enum).
    assert "accounts.account_type = 'owner'" in whereclause


@pytest.mark.asyncio
async def test_debts_lists_only_positive_balances(mock_update, mock_context, mock_session):
    """Zero and negative raw balances are excluded; positive ones are listed."""
    user = make_user(is_owner=True)
    accounts = [
        make_account(1, AccountType.OWNER, owner_user("Positive")),
        make_account(2, AccountType.OWNER, owner_user("Zero")),
        make_account(3, AccountType.OWNER, owner_user("Negative")),
    ]
    set_account_rows(mock_session, accounts)

    with patch("src.bot.handlers.debts.AsyncSessionLocal", return_value=mock_session):
        for p in auth_patches(user):
            p.start()
        with set_balances(mock_session, {1: 250.0, 2: 0.0, 3: -400.0}):
            await handle_debts_command(mock_update, mock_context)
        for p in auth_patches(user):
            p.stop()

    text = mock_update.message.reply_text.call_args[0][0]
    assert "Positive" in text
    assert "Zero" not in text
    assert "Negative" not in text
    assert format_currency(250.0) in text


@pytest.mark.asyncio
async def test_debts_ordered_largest_first(mock_update, mock_context, mock_session):
    user = make_user(is_administrator=True)
    accounts = [
        make_account(1, AccountType.OWNER, owner_user("Small")),
        make_account(2, AccountType.OWNER, owner_user("Huge")),
        make_account(3, AccountType.OWNER, owner_user("Middle")),
    ]
    set_account_rows(mock_session, accounts)

    with patch("src.bot.handlers.debts.AsyncSessionLocal", return_value=mock_session):
        for p in auth_patches(user):
            p.start()
        with set_balances(mock_session, {1: 100.0, 2: 9000.0, 3: 400.0}):
            await handle_debts_command(mock_update, mock_context)
        for p in auth_patches(user):
            p.stop()

    lines = mock_update.message.reply_text.call_args[0][0].splitlines()
    numbered = [line for line in lines if line[:1].isdigit()]
    assert len(numbered) == 3
    assert "Huge" in numbered[0]
    assert "Middle" in numbered[1]
    assert "Small" in numbered[2]


@pytest.mark.asyncio
async def test_debts_total_line_carries_sum(mock_update, mock_context, mock_session):
    user = make_user(is_staff=True)
    accounts = [
        make_account(1, AccountType.OWNER, owner_user("Alice")),
        make_account(2, AccountType.OWNER, owner_user("Bob")),
        make_account(3, AccountType.OWNER, owner_user("Excluded")),
    ]
    set_account_rows(mock_session, accounts)

    with patch("src.bot.handlers.debts.AsyncSessionLocal", return_value=mock_session):
        for p in auth_patches(user):
            p.start()
        with set_balances(mock_session, {1: 100.0, 2: 250.0, 3: -10.0}):
            await handle_debts_command(mock_update, mock_context)
        for p in auth_patches(user):
            p.stop()

    text = mock_update.message.reply_text.call_args[0][0]
    expected_total_line = t("msg_debts_total", total=format_currency(350.0))
    assert expected_total_line in text
    # Sum covers listed debts only (excluded negative balance not netted in).
    assert format_currency(90.0) not in text


@pytest.mark.asyncio
async def test_debts_empty_when_no_accounts(mock_update, mock_context, mock_session):
    user = make_user(is_administrator=True)
    set_account_rows(mock_session, [])

    with patch("src.bot.handlers.debts.AsyncSessionLocal", return_value=mock_session):
        for p in auth_patches(user):
            p.start()
        with set_balances(mock_session, {}):
            await handle_debts_command(mock_update, mock_context)
        for p in auth_patches(user):
            p.stop()

    mock_update.message.reply_text.assert_called_once_with(t("msg_debts_empty"))


@pytest.mark.asyncio
async def test_debts_empty_when_all_balances_non_positive(mock_update, mock_context, mock_session):
    user = make_user(is_administrator=True)
    accounts = [
        make_account(1, AccountType.OWNER, owner_user("Alice")),
        make_account(2, AccountType.OWNER, owner_user("Bob")),
    ]
    set_account_rows(mock_session, accounts)

    with patch("src.bot.handlers.debts.AsyncSessionLocal", return_value=mock_session):
        for p in auth_patches(user):
            p.start()
        with set_balances(mock_session, {1: 0.0, 2: -5.0}):
            await handle_debts_command(mock_update, mock_context)
        for p in auth_patches(user):
            p.stop()

    mock_update.message.reply_text.assert_called_once_with(t("msg_debts_empty"))


# --- owner name fallback ---


@pytest.mark.asyncio
async def test_debts_owner_name_falls_back_to_account_id(mock_update, mock_context, mock_session):
    """Account without a linked user is shown as 'account {id}'."""
    user = make_user(is_administrator=True)
    accounts = [make_account(42, AccountType.OWNER, None)]
    set_account_rows(mock_session, accounts)

    with patch("src.bot.handlers.debts.AsyncSessionLocal", return_value=mock_session):
        for p in auth_patches(user):
            p.start()
        with set_balances(mock_session, {42: 700.0}):
            await handle_debts_command(mock_update, mock_context)
        for p in auth_patches(user):
            p.stop()

    text = mock_update.message.reply_text.call_args[0][0]
    assert "account 42" in text
    assert format_currency(700.0) in text


# --- error handling ---


@pytest.mark.asyncio
async def test_debts_swallows_exception_with_generic_error(mock_update, mock_context, mock_session):
    user = make_user(is_administrator=True)
    mock_session.execute = AsyncMock(side_effect=Exception("Database error"))

    with patch("src.bot.handlers.debts.AsyncSessionLocal", return_value=mock_session):
        for p in auth_patches(user):
            p.start()
        await handle_debts_command(mock_update, mock_context)
        for p in auth_patches(user):
            p.stop()

    mock_update.message.reply_text.assert_called_once_with(t("err_processing"))
