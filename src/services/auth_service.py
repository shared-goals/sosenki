"""Authorization service for Mini App endpoints.

Provides unified helpers for:
- Telegram authentication (signature verification, telegram_id extraction)
- User validation and resolution (authenticated, represented, admin-switched)
- Account access authorization (admin override, owner/staff checking)
"""

import json
import logging
import os
from dataclasses import dataclass
from typing import Any

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.account import Account, AccountType
from src.models.user import User
from src.services.user_service import UserService, UserStatusService

logger = logging.getLogger(__name__)


def _has_any_role(user: User, role_flags: list[str]) -> bool:
    return any(getattr(user, role_flag, False) for role_flag in role_flags)


async def _get_account_or_404(session: AsyncSession, account_id: int) -> Account:
    # Validate account_id
    if not account_id or account_id <= 0:
        raise HTTPException(status_code=400, detail="Valid account_id required")

    stmt = select(Account).where(Account.id == account_id)
    result = await session.execute(stmt)
    account = result.scalar_one_or_none()
    if not account:
        raise HTTPException(status_code=404, detail="Account not found")

    return account


@dataclass
class AuthorizedUser:
    """Encapsulates authorization context for a request."""

    authenticated_user: User
    """The user who is making the request (from Telegram ID)."""

    target_user: User
    """The user whose data is being accessed (may differ if admin/representation)."""

    is_admin: bool
    """True if authenticated user is an administrator."""

    switched_context: bool
    """True if target_user != authenticated_user (admin switch or representation)."""


def _extract_init_data(
    authorization: str | None,
    x_telegram_init_data: str | None,
    body: dict[str, Any] | None,
) -> str | None:
    """Extract raw init data from multiple transport options.

    Priority:
    1) Authorization: "tma <raw>"
    2) X-Telegram-Init-Data header
    3) JSON body fields: initDataRaw | initData | init_data_raw | init_data

    Args:
        authorization: Authorization header (may contain "tma <raw>")
        x_telegram_init_data: X-Telegram-Init-Data header
        body: Request body (may contain init data fields)

    Returns:
        Raw init data string or None if not found
    """
    # 1) Authorization: tma <raw>
    if authorization:
        auth = authorization.strip()
        if auth.lower().startswith("tma "):
            return auth[4:].strip()

    # 2) Custom header
    if x_telegram_init_data:
        return x_telegram_init_data

    # 3) JSON body (POST)
    if body and isinstance(body, dict):
        for key in ("initDataRaw", "initData", "init_data_raw", "init_data"):
            raw = body.get(key)
            if isinstance(raw, str) and raw.strip():
                return raw.strip()

    return None


async def verify_telegram_auth(
    session: AsyncSession,
    authorization: str | None = None,
    x_telegram_init_data: str | None = None,
    body: dict[str, Any] | None = None,
) -> int:
    """Verify Telegram init data signature and extract telegram_id.

    Handles extraction from multiple transport options and validates signature.

    Args:
        session: Database session
        authorization: Authorization header (may contain "tma <raw>")
        x_telegram_init_data: X-Telegram-Init-Data header
        body: Request body (may contain init data fields)

    Returns:
        Verified telegram_id

    Raises:
        HTTPException 401: Missing init data or invalid signature
    """
    # Extract raw init data from supported transports
    raw_init = _extract_init_data(authorization, x_telegram_init_data, body)

    if not raw_init:
        logger.warning("No Telegram init data provided")
        raise HTTPException(status_code=401, detail="NOT_AUTHORIZED")

    # Verify Telegram signature
    bot_token = os.getenv("TELEGRAM_BOT_TOKEN")
    if not bot_token:
        logger.error("TELEGRAM_BOT_TOKEN is not set")
        raise HTTPException(status_code=500, detail="Server error")

    parsed_data = UserService.verify_telegram_webapp_signature(
        init_data=raw_init,
        bot_token=bot_token,
    )

    if not parsed_data:
        logger.warning("Invalid Telegram signature")
        raise HTTPException(status_code=401, detail="NOT_AUTHORIZED")

    # Extract user info from parsed data
    user_data = json.loads(parsed_data.get("user", "{}"))
    telegram_id = int(user_data.get("id", 0))

    if not telegram_id:
        raise HTTPException(status_code=401, detail="NOT_AUTHORIZED")

    return telegram_id


async def get_authenticated_user(session: AsyncSession, telegram_id: int) -> User:
    """Get and validate authenticated user.

    Args:
        session: Database session
        telegram_id: Telegram ID to look up

    Returns:
        User object if active and registered

    Raises:
        HTTPException 401: User not found or inactive
    """
    user_service = UserService(session)
    user = await user_service.get_by_telegram_id(telegram_id)

    if not user or not user.is_active:
        logger.warning(f"Inactive or unregistered user: telegram_id={telegram_id}")
        raise HTTPException(status_code=401, detail="NOT_AUTHORIZED")

    return user


async def resolve_target_user(
    session: AsyncSession,
    authenticated_user: User,
    selected_user_id: int | None = None,
) -> tuple[User, bool]:
    """Resolve the target user for data access.

    Applies authorization rules:
    1. If admin AND selected_user_id provided → use selected user (context switch)
    2. Else if user has representative_id → use represented user (delegation)
    3. Else → use authenticated user

    Args:
        session: Database session
        authenticated_user: The user making the request
        selected_user_id: User ID selected by admin (for context switching)

    Returns:
        Tuple of (target_user, switched) where switched indicates context change

    Raises:
        HTTPException 404: Selected user not found (admin context switch)
    """
    target_user = authenticated_user
    switched = False

    # Admin override: context switch to selected user
    if selected_user_id is not None and authenticated_user.is_administrator:
        selected_user = await session.get(User, selected_user_id)
        if not selected_user:
            logger.warning(
                f"Admin {authenticated_user.id} requested invalid user_id: {selected_user_id}"
            )
            raise HTTPException(status_code=404, detail="Selected user not found")
        target_user = selected_user
        switched = True
    # Representation fallback: use represented user if no admin context switch
    elif authenticated_user.representative_id:
        user_status_service = UserStatusService(session)
        represented_user = await user_status_service.get_represented_user(authenticated_user.id)
        if represented_user:
            target_user = represented_user
            switched = True

    return target_user, switched


async def authorize_user_context_access(
    session: AsyncSession,
    authenticated_user: User,
    required_role: str | None = None,
    required_roles_any: list[str] | None = None,
    selected_user_id: int | None = None,
) -> AuthorizedUser:
    """Authorize user context access (for /init, /user-context, /properties endpoints).

    Verifies authenticated user is active, optionally checks role, resolves target user,
    and returns unified AuthorizedUser context.

    Args:
        session: Database session
        authenticated_user: The authenticated user making the request
        required_role: Optional role flag to check (e.g., 'is_owner', 'is_administrator')
        required_roles_any: Optional list of role flags where at least one must be True
            (e.g., ['is_administrator', 'is_staff']).
        selected_user_id: For admins only - user ID to switch to (context switching)

    Returns:
        AuthorizedUser with authenticated and target users

    Raises:
        HTTPException 401: Insufficient permissions or role not met
        HTTPException 404: Selected user not found (admin context switch)
    """
    # Check required role if specified
    if required_role == "is_owner" and not authenticated_user.is_owner:
        logger.warning(f"Non-owner attempted restricted access: user_id={authenticated_user.id}")
        raise HTTPException(status_code=401, detail="NOT_AUTHORIZED")

    if required_role == "is_administrator" and not authenticated_user.is_administrator:
        logger.warning(f"Non-admin attempted restricted access: user_id={authenticated_user.id}")
        raise HTTPException(status_code=401, detail="NOT_AUTHORIZED")

    # Check any-of roles if specified
    if required_roles_any:
        has_any_role = _has_any_role(authenticated_user, required_roles_any)
        if not has_any_role:
            logger.warning(
                "User lacks required role: user_id=%s, required_roles_any=%s",
                authenticated_user.id,
                required_roles_any,
            )
            raise HTTPException(status_code=401, detail="NOT_AUTHORIZED")

    # Resolve target user (context switching or representation)
    target_user, switched = await resolve_target_user(session, authenticated_user, selected_user_id)

    return AuthorizedUser(
        authenticated_user=authenticated_user,
        target_user=target_user,
        is_admin=authenticated_user.is_administrator,
        switched_context=switched,
    )


async def _verify_bot_user_roles(
    telegram_id: int,
    *,
    required_roles_any: list[str],
) -> User | None:
    """Verify Telegram bot user has at least one of the required roles.

    This is a bot-facing helper that manages its own DB session and converts
    auth_service HTTPExceptions into a simple None return, matching bot handler needs.

    Args:
        telegram_id: Telegram user ID.
        required_roles_any: List of role flags (e.g. ['is_administrator', 'is_staff']).

    Returns:
        User if authorized, else None.
    """
    # Deferred import to avoid import-order issues during bot startup.
    from src.services import AsyncSessionLocal

    async with AsyncSessionLocal() as async_session:
        try:
            user = await get_authenticated_user(async_session, telegram_id)

            has_any_role = _has_any_role(user, required_roles_any)
            if not has_any_role:
                logger.warning(
                    "Unauthorized bot operation: user_id=%s, telegram_id=%s, required_roles_any=%s",
                    user.id,
                    telegram_id,
                    required_roles_any,
                )
                return None

            return user

        except HTTPException as e:
            logger.warning("Bot authorization failed for telegram_id=%s: %s", telegram_id, e.detail)
            return None
        except Exception as e:
            logger.error("Error verifying bot authorization: %s", e, exc_info=True)
            return None


async def verify_bot_admin_authorization(telegram_id: int) -> User | None:
    """Verify bot user is an active administrator."""
    return await _verify_bot_user_roles(telegram_id, required_roles_any=["is_administrator"])


async def verify_bot_admin_or_staff_authorization(telegram_id: int) -> User | None:
    """Verify bot user is an active administrator or staff."""
    return await _verify_bot_user_roles(
        telegram_id,
        required_roles_any=["is_administrator", "is_staff"],
    )


async def authorize_account_access(
    session: AsyncSession,
    authenticated_user: User,
    account_id: int,
) -> Account:
    """Authorize account data access (for /transactions, /bills, /account endpoints).

    Verifies:
    1. Account exists
    2. User is admin or staff, OR
    3. Account belongs to user (OWNER/STAFF), OR
    4. Account is ORGANIZATION and user is OWNER, OR
    5. User represents the account owner (authenticated_user.representative_id == account.user_id)

    Args:
        session: Database session
        authenticated_user: The authenticated user making the request
        account_id: Account to access

    Returns:
        Account object if authorized

    Raises:
        HTTPException 400: Invalid account_id
        HTTPException 401: User not authorized to access account
        HTTPException 404: Account not found
    """
    account = await _get_account_or_404(session, account_id)

    # Authorization: Admin and Staff can access any account
    if authenticated_user.is_administrator or authenticated_user.is_staff:
        return account

    # Authorization: User can access their own personal account (OWNER/STAFF)
    if account.user_id == authenticated_user.id:
        return account

    # Authorization: Owner can access ORGANIZATION or STAFF accounts (shared funds)
    if (
        account.account_type in (AccountType.ORGANIZATION, AccountType.STAFF)
        and authenticated_user.is_owner
    ):
        return account

    # Authorization: Representative can access the account of the user they represent
    # If authenticated_user.representative_id == account.user_id, then authenticated user represents the account owner
    if account.user_id and authenticated_user.representative_id == account.user_id:
        return account

    # Authorization failed
    logger.warning(
        f"User {authenticated_user.id} attempted unauthorized access to account {account_id}"
    )
    raise HTTPException(status_code=401, detail="NOT_AUTHORIZED")


async def authorize_account_access_for_roles(
    session: AsyncSession,
    authenticated_user: User,
    account_id: int,
    allowed_roles: list[str],
) -> Account:
    """Authorize account data access with role restrictions.

    Verifies account exists and user has one of the allowed roles.
    If user is admin, authorization is automatic (admin always allowed).

    Args:
        session: Database session
        authenticated_user: The authenticated user making the request
        account_id: Account to access
        allowed_roles: List of role flags that grant access (e.g., ['is_owner', 'is_administrator', 'is_staff'])

    Returns:
        Account object if authorized

    Raises:
        HTTPException 400: Invalid account_id
        HTTPException 401: User does not have required role or not authorized to access account
        HTTPException 404: Account not found
    """
    account = await _get_account_or_404(session, account_id)

    # Check role authorization (admin always allowed)
    has_role = _has_any_role(authenticated_user, allowed_roles)

    # If user doesn't have role directly, check if they represent someone who does
    if not has_role and authenticated_user.representative_id:
        # Fetch the user being represented
        stmt = select(User).where(User.id == authenticated_user.representative_id)
        result = await session.execute(stmt)
        represented_user = result.scalar_one_or_none()

        if represented_user:
            has_role = _has_any_role(represented_user, allowed_roles)

    if not has_role:
        logger.warning(f"User {authenticated_user.id} lacks required role for account access")
        raise HTTPException(status_code=401, detail="NOT_AUTHORIZED")

    return account


async def authorize_role_access(
    session: AsyncSession,
    authenticated_user: User,
    allowed_roles: list[str],
) -> User:
    """Authorize access based on role flags only (no account lookup).

    Mirrors the role semantics of authorize_account_access_for_roles without
    requiring a dummy account_id: callers that only need a role gate do not
    depend on some account row still existing.

    Authorization rules:
    1. User holds one of allowed_roles -> allowed
    2. Else, if user has representative_id and the represented user holds one
       of allowed_roles -> allowed (representation fallback)
    3. Else -> 401

    Args:
        session: Database session (only used for the representation lookup)
        authenticated_user: The authenticated user making the request
        allowed_roles: List of role flags that grant access
            (e.g., ['is_owner', 'is_administrator', 'is_staff'])

    Returns:
        The authenticated user if authorized

    Raises:
        HTTPException 401: User does not have any of the required roles
    """
    has_role = _has_any_role(authenticated_user, allowed_roles)

    # If user doesn't have role directly, check if they represent someone who does
    if not has_role and authenticated_user.representative_id:
        stmt = select(User).where(User.id == authenticated_user.representative_id)
        result = await session.execute(stmt)
        represented_user = result.scalar_one_or_none()

        if represented_user:
            has_role = _has_any_role(represented_user, allowed_roles)

    if not has_role:
        logger.warning(f"User {authenticated_user.id} lacks required role for access")
        raise HTTPException(status_code=401, detail="NOT_AUTHORIZED")

    return authenticated_user


__all__ = [
    "AuthorizedUser",
    "verify_telegram_auth",
    "get_authenticated_user",
    "resolve_target_user",
    "authorize_user_context_access",
    "authorize_account_access",
    "authorize_account_access_for_roles",
    "authorize_role_access",
    "verify_bot_admin_authorization",
    "verify_bot_admin_or_staff_authorization",
]
