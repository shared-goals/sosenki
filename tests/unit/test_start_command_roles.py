"""Unit tests for /start command role-based command advertisement (common.py).

The role chain used to be if/elif, so a user holding both is_staff and is_owner
only saw one of /meter and /debts. These tests pin the union behaviour and that
/debts is advertised to owners and staff (who are entitled to it by /debts auth).
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from telegram import Message, Update
from telegram import User as TgUser
from telegram.ext import ContextTypes

from src.bot.handlers.common import handle_start_command


@pytest.fixture
def mock_update():
    update = MagicMock(spec=Update)
    update.message = MagicMock(spec=Message)
    update.message.from_user = MagicMock(spec=TgUser)
    update.message.from_user.id = 123456789
    update.message.reply_text = AsyncMock()
    update.callback_query = None
    return update


@pytest.fixture
def mock_context():
    context = MagicMock(spec=ContextTypes.DEFAULT_TYPE)
    context.user_data = {}
    return context


def make_user(**flags):
    user = MagicMock()
    user.id = 7
    user.telegram_id = 123456789
    user.is_active = True
    user.is_administrator = False
    user.is_owner = False
    user.is_staff = False
    for name, value in flags.items():
        setattr(user, name, value)
    return user


def run_start(update, context, user):
    """Run handle_start_command with /ask disabled and UserService stubbed."""
    user_service = MagicMock()
    user_service.get_by_telegram_id = AsyncMock(return_value=user)
    return [
        patch("src.bot.handlers.common.is_llm_enabled", return_value=False),
        patch("src.bot.handlers.common.UserService", return_value=user_service),
    ]


def advertised(update):
    text = update.message.reply_text.call_args[0][0]
    return {line.lstrip("• ").strip() for line in text.splitlines() if line.startswith("• ")}


@pytest.mark.asyncio
async def test_start_no_message_returns_silently(mock_update, mock_context):
    mock_update.message = None
    await handle_start_command(mock_update, mock_context)
    assert mock_update.message is None


@pytest.mark.asyncio
async def test_start_unknown_user_gets_minimal_list(mock_update, mock_context):
    """No user record -> welcome text, /request only."""
    patches = run_start(mock_update, mock_context, None)
    for p in patches:
        p.start()
    try:
        await handle_start_command(mock_update, mock_context)
    finally:
        for p in patches:
            p.stop()

    commands = advertised(mock_update)
    assert commands == {"/request"}


@pytest.mark.asyncio
async def test_start_admin_full_list_including_debts(mock_update, mock_context):
    """Admin list is unchanged from today's behaviour."""
    user = make_user(is_administrator=True)
    patches = run_start(mock_update, mock_context, user)
    for p in patches:
        p.start()
    try:
        await handle_start_command(mock_update, mock_context)
    finally:
        for p in patches:
            p.stop()

    commands = advertised(mock_update)
    assert commands == {
        "/request",
        "/bills",
        "/periods",
        "/payout",
        "/meter",
        "/accounts",
        "/debts",
    }


@pytest.mark.asyncio
async def test_start_owner_sees_request_and_debts(mock_update, mock_context):
    """Owners are entitled to /debts but currently get nothing advertised."""
    user = make_user(is_owner=True)
    patches = run_start(mock_update, mock_context, user)
    for p in patches:
        p.start()
    try:
        await handle_start_command(mock_update, mock_context)
    finally:
        for p in patches:
            p.stop()

    commands = advertised(mock_update)
    assert commands == {"/request", "/debts"}
    assert "/meter" not in commands
    assert "/accounts" not in commands


@pytest.mark.asyncio
async def test_start_staff_sees_meter_and_debts(mock_update, mock_context):
    user = make_user(is_staff=True)
    patches = run_start(mock_update, mock_context, user)
    for p in patches:
        p.start()
    try:
        await handle_start_command(mock_update, mock_context)
    finally:
        for p in patches:
            p.stop()

    commands = advertised(mock_update)
    assert commands == {"/request", "/meter", "/debts"}
    assert "/accounts" not in commands


@pytest.mark.asyncio
async def test_start_owner_and_staff_gets_union(mock_update, mock_context):
    """Multi-role user must see BOTH /meter and /debts (if/elif dropped one)."""
    user = make_user(is_owner=True, is_staff=True)
    patches = run_start(mock_update, mock_context, user)
    for p in patches:
        p.start()
    try:
        await handle_start_command(mock_update, mock_context)
    finally:
        for p in patches:
            p.stop()

    commands = advertised(mock_update)
    assert commands == {"/request", "/meter", "/debts"}


@pytest.mark.asyncio
async def test_start_admin_and_staff_list_not_duplicated(mock_update, mock_context):
    """Admin already contains /meter and /debts — no duplicates in the output."""
    user = make_user(is_administrator=True, is_staff=True, is_owner=True)
    patches = run_start(mock_update, mock_context, user)
    for p in patches:
        p.start()
    try:
        await handle_start_command(mock_update, mock_context)
    finally:
        for p in patches:
            p.stop()

    text = mock_update.message.reply_text.call_args[0][0]
    assert text.count("/debts") == 1
    assert text.count("/meter") == 1


@pytest.mark.asyncio
async def test_start_inactive_user_sees_neither_debts_nor_meter(mock_update, mock_context):
    user = make_user(is_active=False, is_administrator=True, is_owner=True, is_staff=True)
    patches = run_start(mock_update, mock_context, user)
    for p in patches:
        p.start()
    try:
        await handle_start_command(mock_update, mock_context)
    finally:
        for p in patches:
            p.stop()

    commands = advertised(mock_update)
    assert "/debts" not in commands
    assert "/meter" not in commands
    assert commands == {"/request"}


@pytest.mark.asyncio
async def test_start_plain_user_sees_only_request(mock_update, mock_context):
    user = make_user()
    patches = run_start(mock_update, mock_context, user)
    for p in patches:
        p.start()
    try:
        await handle_start_command(mock_update, mock_context)
    finally:
        for p in patches:
            p.stop()

    assert advertised(mock_update) == {"/request"}


@pytest.mark.asyncio
async def test_start_ask_ignored_here(mock_update, mock_context):
    """/ask handling is out of scope: with is_llm_enabled False it stays hidden."""
    user = make_user(is_owner=True)
    patches = run_start(mock_update, mock_context, user)
    for p in patches:
        p.start()
    try:
        await handle_start_command(mock_update, mock_context)
    finally:
        for p in patches:
            p.stop()

    assert "/ask" not in advertised(mock_update)
