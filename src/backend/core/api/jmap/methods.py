"""JMAP method registry and handlers."""

import json
import logging
import uuid
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone
from functools import reduce
from operator import and_, or_
from typing import Any

from django.db import transaction
from django.db.models import OuterRef, Q, Subquery
from django.utils import timezone

from jmap_email import ComposeError
from rest_framework import exceptions as drf_exceptions

from core import enums, models
from core.mda.draft import create_draft
from core.mda.outbound import prepare_outbound_message
from core.mda.outbound_tasks import send_message_task
from core.services.search.tasks import update_threads_mailbox_flags_task
from core.services.throttle import ThrottleLimitExceeded

from . import folders
from .accounts import Account, get_account
from .errors import (
    CannotCalculateChangesError,
    ForbiddenError,
    InvalidArgumentsError,
    InvalidPropertiesError,
    InvalidResultReferenceError,
    JMAPError,
    NotFoundError,
    RateLimitError,
    RequestTooLargeError,
    ServerFailError,
    UnknownMethodError,
    UnsupportedFilterError,
)

logger = logging.getLogger(__name__)

# The most objects one Email/query returns, and the session's maxObjectsInGet.
MAX_OBJECTS = 500


def utc_date(value: datetime | None) -> str | None:
    """Format a datetime as an RFC 8620 UTCDate: UTC, "Z", no zero fraction."""
    if value is None:
        return None
    value = value.astimezone(dt_timezone.utc)
    text = value.strftime("%Y-%m-%dT%H:%M:%S")
    if value.microsecond:
        text += f".{value.microsecond:06d}".rstrip("0")
    return f"{text}Z"


def valid_ids(ids) -> list:
    """The ids that can name an object here (a UUID); no other id names one."""
    valid = []
    for value in ids:
        try:
            uuid.UUID(str(value))
        except ValueError:
            continue
        valid.append(value)
    return valid


def parse_utc_date(value) -> datetime:
    """Parse an RFC 8620 UTCDate argument."""
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError as e:
        raise InvalidArgumentsError(f"Not a UTCDate: {value}") from e


class MethodRegistry:
    """Registry for JMAP method handlers."""

    _methods: dict[str, type["BaseMethod"]] = {}

    @classmethod
    def register(cls, method_name: str):
        """Decorator to register a method handler."""

        def decorator(handler_class: type["BaseMethod"]):
            cls._methods[method_name] = handler_class
            return handler_class

        return decorator

    @classmethod
    def get_handler(cls, method_name: str) -> type["BaseMethod"]:
        """Get a method handler by name."""
        handler = cls._methods.get(method_name)
        if not handler:
            raise UnknownMethodError(f"Unknown method: {method_name}")
        return handler


class JMAPContext:
    """Execution context for JMAP methods."""

    def __init__(self, user, results_by_call_id: dict[str, dict]):
        self.user = user
        self.results_by_call_id = results_by_call_id
        # creation id -> server id of what this request's /set methods created
        self.created_ids: dict[str, str] = {}
        self.implicit_responses: list[list] = []
        self.current_call_id: str = ""


class BaseMethod:
    """Base class for JMAP method handlers."""

    def __init__(self, context: JMAPContext):
        self.context = context

    def execute(self, args: dict) -> dict:
        """Execute the method with the given arguments."""
        raise NotImplementedError

    def _get_state(self) -> str:
        """Get current state string (timestamp-based)."""
        return datetime.now(dt_timezone.utc).isoformat()

    def _get_account(self, args: dict) -> Account:
        """The account accountId names: a mailbox the user can access."""
        account_id = args.get("accountId")
        if account_id is None:
            raise InvalidArgumentsError("Missing required argument: accountId")
        return get_account(self.context.user, account_id)


def _navigate_path(obj: Any, path: str) -> Any:
    """Navigate a JSON Pointer with the "*" wildcard of RFC 8620 §3.7."""
    if path in ("/", ""):
        return obj

    parts = path.strip("/").split("/")
    current = obj

    for i, part in enumerate(parts):
        if part == "*":
            if not isinstance(current, list):
                raise InvalidResultReferenceError(
                    f"Cannot use '*' on non-list: {type(current)}"
                )
            remaining_path = "/" + "/".join(parts[i + 1 :])
            results = []
            for item in current:
                value = _navigate_path(item, remaining_path)
                # Arrays found by the rest of the pointer are concatenated
                if isinstance(value, list):
                    results.extend(value)
                else:
                    results.append(value)
            return results
        if isinstance(current, dict):
            if part not in current:
                raise InvalidResultReferenceError(f"Key not found: {part}")
            current = current[part]
        elif isinstance(current, list):
            try:
                current = current[int(part)]
            except (ValueError, IndexError) as e:
                raise InvalidResultReferenceError(f"Invalid list index: {part}") from e
        else:
            raise InvalidResultReferenceError(f"Cannot navigate into {type(current)}")

    return current


def _resolve_reference(ref: Any, context: JMAPContext) -> Any:
    """Resolve a ResultReference (RFC 8620 §3.7) against the earlier responses."""
    if not isinstance(ref, dict) or "resultOf" not in ref:
        raise InvalidResultReferenceError("Not a ResultReference")
    call_id = ref["resultOf"]
    if call_id not in context.results_by_call_id:
        raise InvalidResultReferenceError(f"Unknown callId: {call_id}")
    return _navigate_path(context.results_by_call_id[call_id], ref.get("path", "/"))


def resolve_args(args: dict, context: JMAPContext) -> dict:
    """Resolve all back-references ("#key" arguments) in method arguments."""
    if not isinstance(args, dict):
        raise InvalidArgumentsError("Method arguments must be an object")
    resolved = {}
    for key, value in args.items():
        if key.startswith("#"):
            resolved[key[1:]] = _resolve_reference(value, context)
        else:
            resolved[key] = value
    return resolved


# ---------- Mailbox Methods ----------


@MethodRegistry.register("Mailbox/query")
class MailboxQuery(BaseMethod):
    """Query the account's Mailboxes: its folders and labels."""

    def execute(self, args: dict) -> dict:
        account = self._get_account(args)
        filter_obj = args.get("filter") or {}
        position = args.get("position", 0)
        limit = args.get("limit")
        if not isinstance(position, int) or position < 0:
            raise InvalidArgumentsError("position must be a non-negative integer")
        if limit is not None and (not isinstance(limit, int) or limit < 0):
            raise InvalidArgumentsError("limit must be a non-negative integer")

        mailboxes = folders.account_mailboxes(account)
        for key, value in filter_obj.items():
            if key == "name":
                mailboxes = [m for m in mailboxes if value.lower() in m["name"].lower()]
            elif key in ("role", "parentId"):
                mailboxes = [m for m in mailboxes if m[key] == value]
            elif key == "hasAnyRole":
                mailboxes = [m for m in mailboxes if (m["role"] is not None) == value]
            else:
                raise UnsupportedFilterError(f"Unsupported Mailbox filter: {key}")

        # total counts every match, before pagination
        ids = [m["id"] for m in mailboxes]
        end = None if limit is None else position + limit

        return {
            "accountId": account.id,
            "queryState": self._get_state(),
            "canCalculateChanges": False,
            "position": position,
            "ids": ids[position:end],
            "total": len(ids),
        }


@MethodRegistry.register("Mailbox/get")
class MailboxGet(BaseMethod):
    """Get the account's Mailboxes by id."""

    def execute(self, args: dict) -> dict:
        account = self._get_account(args)
        ids = args.get("ids")
        properties = args.get("properties")

        mailboxes = folders.account_mailboxes(account)
        if ids is not None:
            mailboxes = [m for m in mailboxes if m["id"] in ids]
        if properties:
            mailboxes = [
                {k: v for k, v in m.items() if k in properties or k == "id"}
                for m in mailboxes
            ]

        found_ids = {m["id"] for m in mailboxes}
        return {
            "accountId": account.id,
            "state": self._get_state(),
            "list": mailboxes,
            "notFound": [mid for mid in (ids or []) if mid not in found_ids],
        }


# ---------- Email Methods ----------


@MethodRegistry.register("Email/query")
class EmailQuery(BaseMethod):
    """Query the account's emails with filters and sorting."""

    def execute(self, args: dict) -> dict:
        account = self._get_account(args)
        filter_obj = args.get("filter") or {}
        sort = args.get("sort", [{"property": "receivedAt", "isAscending": False}])
        collapse_threads = args.get("collapseThreads", False)
        position = args.get("position", 0)
        limit = args.get("limit")
        if not isinstance(position, int) or position < 0:
            raise InvalidArgumentsError("position must be a non-negative integer")
        if limit is not None and (not isinstance(limit, int) or limit < 0):
            raise InvalidArgumentsError("limit must be a non-negative integer")
        limit = min(limit if limit is not None else 50, MAX_OBJECTS)

        messages = folders.account_messages(account).filter(
            self._filter_q(account, filter_obj)
        )

        # Apply sorting
        order_by = self._build_order_by(sort)
        messages = messages.order_by(*order_by)

        # Collapse threads if requested (return only latest email per thread)
        if collapse_threads:
            # Get the ID of the latest filtered message per thread
            latest_filtered_per_thread = (
                messages.filter(thread_id=OuterRef("thread_id"))
                .order_by("-created_at")
                .values("id")[:1]
            )

            # Keep only messages that are the latest filtered message in their thread
            messages = messages.filter(
                id=Subquery(latest_filtered_per_thread)
            ).distinct()

        # Get total before pagination
        total = messages.count()

        # Apply pagination
        message_ids = list(
            messages.values_list("id", flat=True)[position : position + limit]
        )

        return {
            "accountId": account.id,
            "queryState": self._get_state(),
            "canCalculateChanges": False,
            "position": position,
            "limit": limit,
            "ids": [str(mid) for mid in message_ids],
            "total": total,
        }

    def _filter_q(self, account: Account, filter_obj: dict) -> Q:
        """A FilterOperator or FilterCondition (RFC 8620 §5.5) as a Q."""
        nothing = Q(pk__in=[])
        if "operator" in filter_obj:
            conditions = [
                self._filter_q(account, condition)
                for condition in filter_obj.get("conditions", [])
            ]
            operator = filter_obj["operator"]
            if operator == "AND":
                return reduce(and_, conditions, Q())
            if operator == "OR":
                return reduce(or_, conditions, nothing)
            if operator == "NOT":
                return ~reduce(or_, conditions, nothing)
            raise UnsupportedFilterError(f"Unknown filter operator: {operator}")

        query = Q()
        for key, value in filter_obj.items():
            if key == "inMailbox":
                query &= folders.mailbox_q(account, value) or nothing
            elif key == "after":
                query &= Q(created_at__gte=parse_utc_date(value))
            elif key == "before":
                query &= Q(created_at__lt=parse_utc_date(value))
            else:
                raise UnsupportedFilterError(f"Unsupported Email filter: {key}")
        return query

    def _build_order_by(self, sort: list) -> list:
        """Build Django order_by from JMAP sort."""
        property_map = {
            "receivedAt": "created_at",
            "sentAt": "sent_at",
            "size": "blob__size",
            "subject": "subject",
        }

        order_by = []
        for sort_item in sort:
            prop = sort_item.get("property", "receivedAt")
            is_ascending = sort_item.get("isAscending", False)

            django_field = property_map.get(prop, "created_at")
            if not is_ascending:
                django_field = f"-{django_field}"
            order_by.append(django_field)

        # "id" keeps position/limit paging stable when sort keys tie (bulk
        # imports share a created_at)
        return [*(order_by or ["-created_at"]), "id"]


@MethodRegistry.register("Email/get")
class EmailGet(BaseMethod):
    """Get the account's emails by id."""

    def execute(self, args: dict) -> dict:
        account = self._get_account(args)
        ids = args.get("ids")
        properties = args.get("properties")

        if ids is None:
            raise InvalidArgumentsError("ids is required for Email/get")
        if len(ids) > MAX_OBJECTS:
            raise RequestTooLargeError(f"At most {MAX_OBJECTS} ids per call")

        messages = list(
            folders.account_messages(account)
            .filter(id__in=valid_ids(ids))
            .with_read_state(account.mailbox.id)
            .select_related("sender", "thread", "blob")
            .prefetch_related("recipients__contact")
        )

        # Starring lives on the account's ThreadAccess row and applies to the
        # whole thread.
        thread_ids = {message.thread_id for message in messages}
        accesses = {
            access.thread_id: access
            for access in models.ThreadAccess.objects.filter(
                mailbox=account.mailbox, thread_id__in=thread_ids
            )
        }
        labels = folders.labels_by_thread(account, thread_ids)

        result_list = [
            self._serialize_email(
                message,
                accesses.get(message.thread_id),
                labels.get(message.thread_id, []),
                properties,
            )
            for message in messages
        ]

        found_ids = {str(m.id) for m in messages}
        not_found = [mid for mid in ids if mid not in found_ids]

        return {
            "accountId": account.id,
            "state": self._get_state(),
            "list": result_list,
            "notFound": not_found,
        }

    def _serialize_email(
        self,
        message: models.Message,
        access: models.ThreadAccess | None,
        label_ids: list[str],
        properties: list | None,
    ) -> dict:
        """Serialize a message to JMAP Email format."""
        keywords = {}
        if not getattr(message, "_is_unread", True):
            keywords["$seen"] = True
        if access and access.starred_at:
            keywords["$flagged"] = True
        if message.is_draft:
            keywords["$draft"] = True

        # Get recipients by type
        recipients_to = []
        recipients_cc = []
        recipients_bcc = []
        for recipient in message.recipients.all():
            addr = {"name": recipient.contact.name, "email": recipient.contact.email}
            if recipient.type == models.MessageRecipientTypeChoices.TO:
                recipients_to.append(addr)
            elif recipient.type == models.MessageRecipientTypeChoices.CC:
                recipients_cc.append(addr)
            elif recipient.type == models.MessageRecipientTypeChoices.BCC:
                recipients_bcc.append(addr)

        # Get preview from thread snippet or generate one
        preview = message.thread.snippet[:256] if message.thread.snippet else ""

        data = {
            "id": str(message.id),
            "blobId": str(message.blob.id) if message.blob else None,
            "threadId": str(message.thread.id),
            "mailboxIds": dict.fromkeys(folders.folder_ids(message) + label_ids, True),
            "keywords": keywords,
            "size": message.blob.size if message.blob else 0,
            "receivedAt": utc_date(message.created_at),
            "sentAt": utc_date(message.sent_at),
            "from": (
                [{"name": message.sender.name, "email": message.sender.email}]
                if message.sender
                else []
            ),
            "to": recipients_to,
            "cc": recipients_cc,
            "bcc": recipients_bcc,
            "subject": message.subject,
            "preview": preview,
            "hasAttachment": message.has_attachments,
        }

        if properties:
            return {k: v for k, v in data.items() if k in properties or k == "id"}
        return data


# ---------- Thread Methods ----------


@MethodRegistry.register("Thread/get")
class ThreadGet(BaseMethod):
    """Get the account's threads by id."""

    def execute(self, args: dict) -> dict:
        account = self._get_account(args)
        ids = args.get("ids")

        if ids is None:
            raise InvalidArgumentsError("ids is required for Thread/get")
        if len(ids) > MAX_OBJECTS:
            raise RequestTooLargeError(f"At most {MAX_OBJECTS} ids per call")

        threads = models.Thread.objects.filter(
            id__in=valid_ids(ids), accesses__mailbox=account.mailbox
        ).prefetch_related("messages")

        result_list = []
        for thread in threads:
            thread_data = {
                "id": str(thread.id),
                "emailIds": [str(m.id) for m in thread.messages.order_by("created_at")],
            }
            result_list.append(thread_data)

        found_ids = {str(t.id) for t in threads}
        not_found = [tid for tid in ids if tid not in found_ids]

        return {
            "accountId": account.id,
            "state": self._get_state(),
            "list": result_list,
            "notFound": not_found,
        }


# ---------- Changes ----------


class ChangesMethod(BaseMethod):
    """
    /changes and /queryChanges, which Messages keeps no history to answer.

    RFC 8620 §5.2 and §5.6 let a server answer cannotCalculateChanges to any
    state; the client then syncs again from scratch.
    """

    def execute(self, args: dict) -> dict:
        self._get_account(args)
        raise CannotCalculateChangesError("No change history is kept")


for _name in (
    "Mailbox/changes",
    "Mailbox/queryChanges",
    "Thread/changes",
    "Email/changes",
    "Email/queryChanges",
    "Identity/changes",
):
    MethodRegistry.register(_name)(ChangesMethod)


# ---------- Email/set Method ----------


@MethodRegistry.register("Email/set")
class EmailSetMethod(BaseMethod):
    """Create, update, and destroy emails."""

    def execute(self, args: dict) -> dict:
        account = self._get_account(args)
        create = args.get("create") or {}
        update = args.get("update") or {}
        destroy = args.get("destroy") or []

        created = {}
        not_created = {}
        updated = {}
        not_updated = {}
        destroyed = []
        not_destroyed = {}

        # --- create ---
        for creation_id, email_data in create.items():
            try:
                created[creation_id] = self._create_email(account, email_data)
                self.context.created_ids[creation_id] = created[creation_id]["id"]
            except JMAPError as e:
                not_created[creation_id] = e.to_set_error()

        # --- update ---
        for email_id, patch in update.items():
            try:
                self._update_email(account, email_id, patch)
                updated[email_id] = None
            except JMAPError as e:
                not_updated[email_id] = e.to_set_error()

        # --- destroy ---
        for email_id in destroy:
            try:
                self._destroy_email(account, email_id)
                destroyed.append(email_id)
            except JMAPError as e:
                not_destroyed[email_id] = e.to_set_error()

        return {
            "accountId": account.id,
            "oldState": self._get_state(),
            "newState": self._get_state(),
            "created": created or None,
            "notCreated": not_created or None,
            "updated": updated or None,
            "notUpdated": not_updated or None,
            "destroyed": destroyed or None,
            "notDestroyed": not_destroyed or None,
        }

    def _create_email(self, account: Account, email_data: dict) -> dict:
        """Create a draft email from JMAP Email data."""
        if not account.can_edit:
            raise ForbiddenError("This account's role may not write drafts")
        # A new email is a draft: Messages files it in Drafts by its flags.
        if "drafts" not in (email_data.get("mailboxIds") or {}):
            raise InvalidPropertiesError("mailboxIds must hold the Drafts mailbox")

        # Extract fields
        # Only text/html bodies are kept: refuse what would be dropped silently
        if email_data.get("bodyStructure") or email_data.get("attachments"):
            raise InvalidPropertiesError(
                "bodyStructure and attachments are not supported: "
                "send textBody/htmlBody with bodyValues"
            )
        subject = email_data.get("subject") or ""
        to_list = email_data.get("to") or []
        cc_list = email_data.get("cc") or []
        bcc_list = email_data.get("bcc") or []

        to_emails = [addr["email"] for addr in to_list if "email" in addr]
        cc_emails = [addr["email"] for addr in cc_list if "email" in addr]
        bcc_emails = [addr["email"] for addr in bcc_list if "email" in addr]

        # Extract body content from JMAP bodyValues / textBody / htmlBody
        text_body = ""
        html_body = ""
        body_values = email_data.get("bodyValues") or {}
        for part in email_data.get("textBody") or []:
            part_id = part.get("partId")
            if part_id and part_id in body_values:
                text_body = body_values[part_id].get("value", "")
        for part in email_data.get("htmlBody") or []:
            part_id = part.get("partId")
            if part_id and part_id in body_values:
                html_body = body_values[part_id].get("value", "")

        # Store body as JSON in draft_blob so EmailSubmission can read it back
        draft_body = json.dumps(
            {"format": "jmap", "textBody": text_body, "htmlBody": html_body}
        )

        message = create_draft(
            mailbox=account.mailbox,
            subject=subject,
            draft_body=draft_body,
            to_emails=to_emails,
            cc_emails=cc_emails,
            bcc_emails=bcc_emails,
        )

        return {
            "id": str(message.id),
            "blobId": str(message.draft_blob.id) if message.draft_blob else None,
            "threadId": str(message.thread_id),
            "size": message.draft_blob.size if message.draft_blob else 0,
        }

    def _get_message(self, account: Account, email_id: str) -> models.Message:
        """The account's email by id."""
        message = (
            folders.account_messages(account).filter(id__in=valid_ids([email_id]))
        ).first()
        if not message:
            raise NotFoundError(f"Email not found: {email_id}")
        return message

    def _require_edit(self, account: Account, message: models.Message) -> None:
        """Changing shared state needs edit rights on the thread, as in the web app."""
        if not (
            models.ThreadAccess.objects.editable_by(
                self.context.user, mailbox_id=account.mailbox.id
            )
            .filter(thread_id=message.thread_id)
            .exists()
        ):
            raise ForbiddenError("This account may not change this email")

    def _update_email(self, account: Account, email_id: str, patch: dict) -> None:
        """Update email keywords/flags via JMAP patch syntax."""
        message = self._get_message(account, email_id)

        # Collect keyword changes from a full replacement or per-keyword patches
        changes = {}
        for key, value in patch.items():
            if key == "keywords":
                keywords = value or {}
                changes["$seen"] = bool(keywords.get("$seen"))
                changes["$flagged"] = bool(keywords.get("$flagged"))
            elif key in ("keywords/$seen", "keywords/$flagged"):
                changes[key.removeprefix("keywords/")] = bool(value)
            else:
                # Moving mail and other keywords are not supported: say so,
                # rather than report an update that changed nothing.
                raise InvalidPropertiesError(f"Cannot update {key}")

        accesses = models.ThreadAccess.objects.filter(
            thread=message.thread, mailbox=account.mailbox
        )
        with transaction.atomic():
            if "$seen" in changes:
                # read_at is a per-thread watermark: reading a message marks it
                # and older ones read, unreading it marks it and newer ones unread.
                if changes["$seen"]:
                    accesses.filter(
                        Q(read_at__isnull=True) | Q(read_at__lt=message.created_at)
                    ).update(read_at=message.created_at)
                else:
                    accesses.filter(read_at__gte=message.created_at).update(
                        read_at=message.created_at - timedelta(microseconds=1)
                    )
            if "$flagged" in changes:
                accesses.update(
                    starred_at=timezone.now() if changes["$flagged"] else None
                )
            if changes:
                thread_ids = [str(message.thread_id)]
                transaction.on_commit(
                    lambda: update_threads_mailbox_flags_task.delay(thread_ids)
                )

    def _destroy_email(self, account: Account, email_id: str) -> None:
        """Trash a message (sets is_trashed=True)."""
        message = self._get_message(account, email_id)
        self._require_edit(account, message)

        message.is_trashed = True
        message.trashed_at = timezone.now()
        message.save(update_fields=["is_trashed", "trashed_at", "updated_at"])
        # The thread's denormalized flags drive its place in the web app's lists
        message.thread.update_stats()


# ---------- EmailSubmission/set Method ----------


@MethodRegistry.register("EmailSubmission/set")
class EmailSubmissionSetMethod(BaseMethod):
    """Submit emails for delivery."""

    def execute(self, args: dict) -> dict:
        account = self._get_account(args)
        create = args.get("create") or {}
        on_success_update = args.get("onSuccessUpdateEmail") or {}

        created = {}
        not_created = {}

        for creation_id, submission_data in create.items():
            try:
                result = self._create_submission(account, submission_data)
                created[creation_id] = result

                # Handle onSuccessUpdateEmail
                if on_success_update:
                    self._apply_on_success(
                        account, result["emailId"], creation_id, on_success_update
                    )
            except JMAPError as e:
                not_created[creation_id] = e.to_set_error()

        return {
            "accountId": account.id,
            "oldState": self._get_state(),
            "newState": self._get_state(),
            "created": created or None,
            "notCreated": not_created or None,
        }

    def _create_submission(self, account: Account, submission_data: dict) -> dict:
        """Submit a draft email for delivery."""
        email_id = submission_data.get("emailId")
        # An id may be "#" + the creation id of an email made earlier in this
        # request (RFC 8620 §5.3).
        if isinstance(email_id, str) and email_id.startswith("#"):
            email_id = self.context.created_ids.get(email_id[1:], email_id)
        identity_id = submission_data.get("identityId")

        if not account.can_send:
            raise ForbiddenError("This account's role may not send")
        # The account's one identity is its mailbox, by the account's id.
        if identity_id != account.id:
            raise InvalidPropertiesError(f"Identity not found: {identity_id}")

        with transaction.atomic():
            # Lock the draft, as the web app's send does: two submissions of one
            # draft must not both send it.
            message = (
                folders.account_messages(account)
                .filter(id__in=valid_ids([email_id]))
                .select_related("thread", "sender", "draft_blob", "signature")
                .select_for_update(of=("self",))
                .first()
            )
            if not message:
                raise InvalidPropertiesError(f"Email not found: {email_id}")
            if not message.is_draft:
                raise InvalidPropertiesError("Email is not a draft")
            # The mailbox must hold the thread with edit rights, as for the web
            # app's send: a SENDER role on the mailbox is not enough.
            if not models.ThreadAccess.objects.filter(
                thread_id=message.thread_id,
                mailbox=account.mailbox,
                role=enums.ThreadAccessRoleChoices.EDITOR,
            ).exists():
                raise ForbiddenError("This account may not send on this thread")

            text_body, html_body = self._read_draft_body(message)

            # Prepare the message for sending
            try:
                prepared = prepare_outbound_message(
                    mailbox_sender=account.mailbox,
                    message=message,
                    text_body=text_body,
                    html_body=html_body,
                    user=self.context.user,
                )
            except ComposeError as e:
                raise InvalidPropertiesError(
                    "This email cannot be sent: an address or attachment cannot "
                    "be put on the wire"
                ) from e
            except ThrottleLimitExceeded as e:
                raise RateLimitError(str(e)) from e
            except drf_exceptions.ValidationError as e:
                raise InvalidPropertiesError(
                    f"This email cannot be sent: {e.detail}"
                ) from e
            if not prepared:
                raise ServerFailError("Failed to prepare the email for sending")

            message.refresh_from_db()
            message.thread.update_stats(source_message=message)
            # Queue the send only once the prepared message is committed
            transaction.on_commit(lambda: send_message_task.delay(str(message.id)))

        return {
            "id": str(message.id),
            "emailId": str(message.id),
            "threadId": str(message.thread_id),
            "undoStatus": "final",
        }

    @staticmethod
    def _read_draft_body(message: models.Message) -> tuple[str, str]:
        """The draft's (text, html) body, as Email/set stored it."""
        text_body = ""
        html_body = ""
        if message.draft_blob:
            blob_content = message.draft_blob.get_content()
            try:
                body_data = json.loads(blob_content)
                if body_data.get("format") == "jmap":
                    text_body = body_data.get("textBody", "")
                    html_body = body_data.get("htmlBody", "")
                else:
                    # Legacy format - treat as plain text
                    text_body = blob_content.decode("utf-8")
            except (json.JSONDecodeError, UnicodeDecodeError):
                text_body = blob_content.decode("utf-8", errors="replace")
        return text_body, html_body

    def _apply_on_success(
        self,
        account: Account,
        email_id: str,
        creation_id: str,
        on_success_update: dict,
    ) -> None:
        """Apply onSuccessUpdateEmail patches as an implicit Email/set response."""
        # Keys are an EmailSubmission id or "#" + its creation id (RFC 8621 §7.5)
        patch = on_success_update.get(f"#{creation_id}")
        if patch is None:
            patch = on_success_update.get(email_id)
        if patch is None:
            return
        update_map = {email_id: patch}

        # Execute the implicit Email/set
        implicit_args = {
            "accountId": account.id,
            "update": update_map,
        }
        handler = EmailSetMethod(self.context)
        result = handler.execute(implicit_args)

        # Add to implicit responses
        call_id = self.context.current_call_id
        self.context.implicit_responses.append(["Email/set", result, call_id])


# ---------- Identity Methods ----------


@MethodRegistry.register("Identity/get")
class IdentityGetMethod(BaseMethod):
    """Get the account's sending identity: its mailbox, if the user may send."""

    def execute(self, args: dict) -> dict:
        account = self._get_account(args)
        ids = args.get("ids")

        identities = []
        if account.can_send:
            contact = account.mailbox.contact
            identities.append(
                {
                    "id": account.id,
                    "name": (contact.name if contact else "") or "",
                    "email": account.address,
                    "replyTo": None,
                    "bcc": None,
                    "textSignature": "",
                    "htmlSignature": "",
                    "mayDelete": False,
                }
            )
        if ids is not None:
            identities = [i for i in identities if i["id"] in ids]

        found_ids = {i["id"] for i in identities}
        return {
            "accountId": account.id,
            "state": self._get_state(),
            "list": identities,
            "notFound": [iid for iid in (ids or []) if iid not in found_ids],
        }
