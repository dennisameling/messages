"""JMAP Mailboxes of an account (RFC 8621 §2): its folders, and its labels.

Messages has no folders as objects: a message is in the inbox, sent, drafts,
archive, spam or trash by its flags, as Thread.update_stats files threads for
the web app. Each folder is a Mailbox with that role, and its role as id.
Labels are Mailboxes too, by their id, nested by the "/" in their name.
"""

import uuid
from dataclasses import dataclass

from django.db.models import Q

from core import models

from .accounts import Account


@dataclass(frozen=True)
class Folder:
    """A folder: its id (also its role), name, and the flags of the mail in it."""

    id: str
    name: str
    flags: dict[str, bool]

    def holds(self, message: models.Message) -> bool:
        """Whether the message's flags place it in this folder."""
        return all(
            getattr(message, flag) == value for flag, value in self.flags.items()
        )


FOLDERS = [
    Folder(
        "inbox",
        "Inbox",
        {
            "is_sender": False,
            "is_draft": False,
            "is_trashed": False,
            "is_spam": False,
            "is_archived": False,
        },
    ),
    Folder("drafts", "Drafts", {"is_draft": True, "is_trashed": False}),
    Folder(
        "sent",
        "Sent",
        {"is_sender": True, "is_draft": False, "is_trashed": False, "is_spam": False},
    ),
    Folder(
        "archive",
        "Archive",
        {"is_archived": True, "is_trashed": False, "is_spam": False},
    ),
    Folder("junk", "Spam", {"is_spam": True, "is_trashed": False}),
    Folder("trash", "Trash", {"is_trashed": True}),
]
FOLDERS_BY_ID = {folder.id: folder for folder in FOLDERS}


def account_messages(account: Account):
    """Every message of the account: those of the threads its mailbox holds."""
    return models.Message.objects.filter(thread__accesses__mailbox=account.mailbox)


def folder_ids(message: models.Message) -> list[str]:
    """The folders a message is in, by its flags."""
    return [folder.id for folder in FOLDERS if folder.holds(message)]


def labels_by_thread(account: Account, thread_ids) -> dict:
    """The account's label ids on each of `thread_ids`."""
    labels: dict = {}
    for thread_id, label_id in models.Label.threads.through.objects.filter(
        label__mailbox=account.mailbox, thread_id__in=thread_ids
    ).values_list("thread_id", "label_id"):
        labels.setdefault(thread_id, []).append(str(label_id))
    return labels


def mailbox_q(account: Account, mailbox_id: str) -> Q | None:
    """The messages in one of the account's Mailboxes, or None if it has none by that id."""
    if mailbox_id in FOLDERS_BY_ID:
        return Q(**FOLDERS_BY_ID[mailbox_id].flags)
    try:
        label_id = uuid.UUID(str(mailbox_id))
    except ValueError:
        return None
    if models.Label.objects.filter(mailbox=account.mailbox, id=label_id).exists():
        return Q(thread__labels__id=label_id)
    return None


def _counts(account: Account, query: Q) -> dict:
    messages = account_messages(account).filter(query).order_by()
    unread = messages.with_read_state(account.mailbox.id).filter(_is_unread=True)
    return {
        "totalEmails": messages.count(),
        "unreadEmails": unread.count(),
        "totalThreads": messages.values("thread_id").distinct().count(),
        "unreadThreads": unread.values("thread_id").distinct().count(),
    }


def _rights(account: Account) -> dict:
    # Read and starred state are the user's own, so a viewer may set them
    # (as the flag endpoint allows); moving mail changes it for everyone.
    return {
        "mayReadItems": True,
        "mayAddItems": account.can_edit,
        "mayRemoveItems": account.can_edit,
        "maySetSeen": True,
        "maySetKeywords": True,
        "mayCreateChild": False,
        "mayRename": False,
        "mayDelete": False,
        "maySubmit": account.can_send,
    }


def account_mailboxes(account: Account) -> list[dict]:
    """The account's Mailboxes: its folders, then its labels."""
    rights = _rights(account)
    mailboxes = [
        {
            "id": folder.id,
            "name": folder.name,
            "parentId": None,
            "role": folder.id,
            "sortOrder": position,
            **_counts(account, Q(**folder.flags)),
            "myRights": rights,
            "isSubscribed": True,
        }
        for position, folder in enumerate(FOLDERS)
    ]
    labels = list(models.Label.objects.filter(mailbox=account.mailbox))
    ids_by_name = {label.name: str(label.id) for label in labels}
    for label in labels:
        parent, _, name = label.name.rpartition("/")
        mailboxes.append(
            {
                "id": str(label.id),
                "name": name,
                "parentId": ids_by_name.get(parent),
                "role": None,
                "sortOrder": len(FOLDERS),
                **_counts(account, Q(thread__labels=label)),
                "myRights": rights,
                "isSubscribed": True,
            }
        )
    return mailboxes
