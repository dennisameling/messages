"""JMAP accounts: one per mailbox the user can access (RFC 8620 §1.6.2).

A user signing in sees their own mailbox as their personal account, and every
mailbox shared with them (a team address, a colleague's delegated mailbox) as
an account of its own, so each keeps its own folders, read state and identity.
"""

import hashlib
import uuid
from dataclasses import dataclass

from core import enums, models
from core.mda.addresses import normalize_address

from .errors import AccountNotFoundError

MAIL = "urn:ietf:params:jmap:mail"
SUBMISSION = "urn:ietf:params:jmap:submission"

MAIL_CAPABILITY = {
    "maxMailboxesPerEmail": None,
    "maxMailboxDepth": None,
    "maxSizeMailboxName": 255,
    "maxSizeAttachmentsPerEmail": 50000000,
    "emailQuerySortOptions": ["receivedAt", "sentAt", "size", "subject"],
    "mayCreateTopLevelMailbox": False,
}

SUBMISSION_CAPABILITY = {"maxDelayedSend": 0, "submissionExtensions": {}}


@dataclass(frozen=True)
class Account:
    """A mailbox as one user reaches it, with that user's role on it."""

    mailbox: models.Mailbox
    role: int

    @property
    def id(self) -> str:
        """The account id: the mailbox id."""
        return str(self.mailbox.id)

    @property
    def address(self) -> str:
        """The mailbox's email address."""
        return str(self.mailbox)

    @property
    def can_edit(self) -> bool:
        """Whether the user may change shared state: folders, labels, drafts."""
        return self.role in enums.MAILBOX_ROLES_CAN_EDIT

    @property
    def can_send(self) -> bool:
        """Whether the user may send as this mailbox."""
        return self.role in enums.MAILBOX_ROLES_CAN_SEND

    def is_personal(self, user) -> bool:
        """Whether this is the user's own mailbox, at the user's own address."""
        return self.mailbox.is_identity and normalize_address(
            self.address
        ) == normalize_address(user.email or "")

    def to_session(self, user) -> dict:
        """The account as the session lists it."""
        capabilities = {MAIL: MAIL_CAPABILITY}
        if self.can_send:
            capabilities[SUBMISSION] = SUBMISSION_CAPABILITY
        return {
            "name": self.address,
            "isPersonal": self.is_personal(user),
            # Viewers may still mark mail read or flagged, so no account is
            # read-only as a whole: myRights says what each mailbox allows.
            "isReadOnly": False,
            "accountCapabilities": capabilities,
        }


def _accesses(user):
    return (
        models.MailboxAccess.objects.filter(user=user)
        .select_related("mailbox__domain", "mailbox__contact")
        .order_by("mailbox__created_at")
    )


def user_accounts(user) -> list[Account]:
    """Every account the user can open, oldest mailbox first."""
    return [Account(access.mailbox, access.role) for access in _accesses(user)]


def get_account(user, account_id) -> Account:
    """The account `account_id` names, if the user can open it."""
    try:
        mailbox_id = uuid.UUID(str(account_id))
    except ValueError as e:
        raise AccountNotFoundError(f"Unknown account: {account_id}") from e
    access = _accesses(user).filter(mailbox_id=mailbox_id).first()
    if access is None:
        raise AccountNotFoundError(f"Unknown account: {account_id}")
    return Account(access.mailbox, access.role)


def session_state(accounts: list[Account]) -> str:
    """The session's state: it changes when the user's accounts or roles do."""
    listing = ",".join(f"{account.id}:{account.role}" for account in accounts)
    return hashlib.sha256(listing.encode()).hexdigest()[:16]


def primary_accounts(user, accounts: list[Account]) -> dict:
    """The account to use by default per capability: the user's own, if any."""
    primary = {}
    ranked = sorted(accounts, key=lambda account: not account.is_personal(user))
    if ranked:
        primary[MAIL] = ranked[0].id
    senders = [account for account in ranked if account.can_send]
    if senders:
        primary[SUBMISSION] = senders[0].id
    return primary
