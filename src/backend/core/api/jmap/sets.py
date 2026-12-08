"""The JMAP /set methods that change mail: Email/set and EmailSubmission/set."""

import json
from datetime import timedelta

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from jmap_email import ComposeError
from rest_framework import exceptions as drf_exceptions

from core import enums, models
from core.mda.addresses import envelope_address, normalize_address
from core.mda.draft import create_draft
from core.mda.outbound import prepare_outbound_message
from core.mda.outbound_tasks import send_message_task
from core.services.search.tasks import update_threads_mailbox_flags_task
from core.services.throttle import ThrottleLimitExceeded
from core.services.trashbin import empty_trashbin, trashbin_timestamp

from . import folders
from .accounts import Account
from .errors import (
    ForbiddenError,
    InvalidArgumentsError,
    InvalidPropertiesError,
    JMAPError,
    NoRecipientsError,
    NotFoundError,
    RateLimitError,
    RequestTooLargeError,
    ServerFailError,
)
from .methods import MAX_OBJECTS, BaseMethod, MethodRegistry, valid_ids

# The longest subject a thread keeps
MAX_SUBJECT = models.Thread._meta.get_field("subject").max_length  # noqa: SLF001


def _object(value, what: str) -> dict:
    """A /set item that must be a JSON object: an Email, a patch, a submission."""
    if not isinstance(value, dict):
        raise InvalidPropertiesError(f"{what} must be an object")
    return value


def _set_args(args: dict, *names: str) -> list:
    """The create/update/onSuccess maps of a /set, each an object if given."""
    values = [{} if args.get(name) is None else args[name] for name in names]
    for name, value in zip(names, values, strict=True):
        if not isinstance(value, dict):
            raise InvalidArgumentsError(f"{name} must be an object")
    return values


def _addresses(email_data: dict, field: str) -> list[str]:
    """The addresses of an EmailAddress list: to, cc or bcc."""
    value = email_data.get(field)
    if value is None:
        return []
    if not isinstance(value, list) or not all(
        isinstance(addr, dict) and isinstance(addr.get("email"), str) for addr in value
    ):
        raise InvalidPropertiesError(f"{field} must list addresses with an email")
    return [addr["email"] for addr in value]


def _body_value(email_data: dict, field: str) -> str:
    """The text of the one textBody or htmlBody part, from bodyValues."""
    parts = email_data.get(field)
    if parts is None or parts == []:
        return ""
    if not isinstance(parts, list) or len(parts) > 1:
        raise InvalidPropertiesError(f"{field} must hold at most one part")
    body_values = email_data.get("bodyValues")
    part_id = parts[0].get("partId") if isinstance(parts[0], dict) else None
    value = (
        body_values.get(part_id)
        if isinstance(body_values, dict) and isinstance(part_id, str)
        else None
    )
    if not isinstance(value, dict) or not isinstance(value.get("value"), str):
        raise InvalidPropertiesError(f"The {field} part must name a bodyValues entry")
    return value["value"]


# ---------- Email/set Method ----------


@MethodRegistry.register("Email/set")
class EmailSetMethod(BaseMethod):
    """Create, update, and destroy emails."""

    def execute(self, args: dict) -> dict:
        account = self._get_account(args)
        create, update = _set_args(args, "create", "update")
        destroy = [] if args.get("destroy") is None else args["destroy"]
        if not isinstance(destroy, list) or not all(
            isinstance(email_id, str) for email_id in destroy
        ):
            raise InvalidArgumentsError("destroy must be a list of ids")
        if len(create) + len(update) + len(destroy) > MAX_OBJECTS:
            raise RequestTooLargeError(f"At most {MAX_OBJECTS} changes per call")

        created = {}
        not_created = {}
        updated = {}
        not_updated = {}
        destroyed = []
        not_destroyed = {}

        # --- create ---
        for creation_id, email_data in create.items():
            try:
                # A refused draft leaves nothing behind: create_draft makes its
                # thread before it checks the body
                with transaction.atomic():
                    created[creation_id] = self._create_email(account, email_data)
                self.context.created_ids[creation_id] = created[creation_id]["id"]
            except JMAPError as e:
                not_created[creation_id] = e.to_set_error()
            except drf_exceptions.ValidationError as e:
                not_created[creation_id] = InvalidPropertiesError(
                    f"This draft cannot be saved: {e.detail}"
                ).to_set_error()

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
        _object(email_data, "An Email")
        if not account.can_edit:
            raise ForbiddenError("This account's role may not write drafts")
        # A new email is a draft: Messages files it in Drafts by its flags, and
        # labels whole threads, so Drafts is the one mailbox it can be in.
        if email_data.get("mailboxIds") != {"drafts": True}:
            raise InvalidPropertiesError("mailboxIds must be the Drafts mailbox alone")

        # Extract fields
        # Only text/html bodies are kept: refuse what would be dropped silently
        if email_data.get("bodyStructure") or email_data.get("attachments"):
            raise InvalidPropertiesError(
                "bodyStructure and attachments are not supported: "
                "send textBody/htmlBody with bodyValues"
            )
        subject = email_data.get("subject")
        if subject is None:
            subject = ""
        if not isinstance(subject, str) or len(subject) > MAX_SUBJECT:
            raise InvalidPropertiesError(
                f"subject must be a string of at most {MAX_SUBJECT} characters"
            )
        self._check_from(account, email_data)
        to_emails = _addresses(email_data, "to")
        cc_emails = _addresses(email_data, "cc")
        bcc_emails = _addresses(email_data, "bcc")

        # A draft keeps one text and one HTML body: refuse parts it would drop
        text_body = _body_value(email_data, "textBody")
        html_body = _body_value(email_data, "htmlBody")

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

        # A draft has no RFC 5322 source until it is sent, so no blob to
        # download: Email/get says the same
        return {
            "id": str(message.id),
            "blobId": None,
            "threadId": str(message.thread_id),
            "size": message.draft_blob.size if message.draft_blob else 0,
        }

    @staticmethod
    def _check_from(account: Account, email_data: dict) -> None:
        """Refuse a From or Reply-To that the draft would not keep.

        Messages sends from the account's address, with no Reply-To.
        """
        senders = email_data.get("from")
        if senders is not None and not (
            isinstance(senders, list)
            and len(senders) == 1
            and isinstance(senders[0], dict)
            and isinstance(senders[0].get("email"), str)
            and normalize_address(senders[0]["email"])
            == normalize_address(account.address)
        ):
            raise InvalidPropertiesError("from must be the account's address alone")
        if email_data.get("replyTo") not in (None, []):
            raise InvalidPropertiesError("replyTo is not supported")

    def _get_message(
        self, account: Account, email_id: str, lock: bool = False
    ) -> models.Message:
        """The account's email by id, locked until the method ends if asked."""
        messages = folders.account_messages(account).filter(
            id__in=valid_ids([email_id])
        )
        if lock:
            messages = messages.select_for_update(of=("self",))
        message = messages.first()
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
        """Update an email's keywords, or move it to the Trash, by a JMAP patch."""
        _object(patch, "A patch")
        message = self._get_message(account, email_id)

        # Collect keyword changes from a full replacement or per-keyword patches
        changes = {}
        mailbox_patch = {}
        # Which would apply would depend on the order of the keys
        if "keywords" in patch and any(key.startswith("keywords/") for key in patch):
            raise InvalidPropertiesError("Cannot patch keywords and replace them")
        for key, value in patch.items():
            if key == "keywords":
                changes.update(self._keywords(message, value))
            elif key in ("keywords/$seen", "keywords/$flagged"):
                if not (value is None or isinstance(value, bool)):
                    raise InvalidPropertiesError(f"Cannot set {key} to {value!r}")
                changes[key.removeprefix("keywords/")] = value is True
            elif key == "keywords/$draft":
                # Follows whether the email is a draft: only a no-op is accepted,
                # such as a sent draft's onSuccessUpdateEmail unsetting it
                if not (value is None or isinstance(value, bool)) or (
                    (value is True) != message.is_draft
                ):
                    raise InvalidPropertiesError("$draft cannot be changed")
            elif key == "mailboxIds" or key.startswith("mailboxIds/"):
                mailbox_patch[key] = value
            else:
                # Other keywords are not supported: say so, rather than report
                # an update that changed nothing.
                raise InvalidPropertiesError(f"Cannot update {key}")
        to_trash = bool(mailbox_patch) and self._moves_to_trash(
            account, message, mailbox_patch
        )
        if to_trash:
            self._require_edit(account, message)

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
                # The flags are written: a broker failure must not fail the call
                transaction.on_commit(
                    lambda: update_threads_mailbox_flags_task.delay(thread_ids),
                    robust=True,
                )
            if to_trash:
                self._trash(message)
        if to_trash:
            # The thread's denormalized flags drive its place in the web app's lists
            message.thread.update_stats()

    @staticmethod
    def _keywords(message: models.Message, keywords) -> dict:
        """The changes a full keywords replacement asks for, if it can be applied."""
        if keywords is None:
            keywords = {}
        if not isinstance(keywords, dict) or any(
            v is not True for v in keywords.values()
        ):
            raise InvalidPropertiesError("keywords must map each keyword to true")
        # $draft follows whether the email is a draft, which cannot change
        unsupported = set(keywords) - {"$seen", "$flagged", "$draft"}
        if unsupported or ("$draft" in keywords) != message.is_draft:
            raise InvalidPropertiesError(
                "Only $seen and $flagged can be changed: "
                f"cannot set {sorted(unsupported) or ['$draft']}"
            )
        return {"$seen": "$seen" in keywords, "$flagged": "$flagged" in keywords}

    @staticmethod
    def _moves_to_trash(account: Account, message: models.Message, patch: dict) -> bool:
        """Whether a mailboxIds patch moves the email to the Trash.

        Messages files mail in folders by its flags and labels whole threads, so
        the one move an email supports is to the Trash, with its labels kept;
        any other change is refused. A patch that changes nothing is no move.
        """
        current = set(folders.folder_ids(message))
        labels = set(
            folders.labels_by_thread(account, [message.thread_id]).get(
                message.thread_id, []
            )
        )
        if "mailboxIds" in patch:
            value = patch.pop("mailboxIds")
            if patch:
                raise InvalidPropertiesError("Cannot patch mailboxIds and replace it")
            if not isinstance(value, dict) or any(
                on is not True for on in value.values()
            ):
                raise InvalidPropertiesError("mailboxIds must map each id to true")
            target = set(value)
        else:
            target = current | labels
            for key, on in patch.items():
                mailbox_id = key.removeprefix("mailboxIds/")
                if on is True:
                    target.add(mailbox_id)
                elif on is None or on is False:
                    target.discard(mailbox_id)
                else:
                    raise InvalidPropertiesError(f"Cannot set {key} to {on!r}")
        if target == current | labels:
            return False
        if target == {"trash"} | labels:
            return True
        raise InvalidPropertiesError(
            "The only move supported is to the Trash, keeping the email's labels"
        )

    @staticmethod
    def _trash(message: models.Message) -> None:
        """Move the message to the Trash, as the web app's trash flag does."""
        now = timezone.now()
        data = {
            "is_trashed": True,
            "trashed_at": trashbin_timestamp("trashed", True, now),
            "updated_at": now,
        }
        models.Message.objects.filter(id=message.id).update(**data)
        # Its draft replies go with it, as in the web app
        models.Message.objects.filter(
            parent_id=message.id, thread_id=message.thread_id, is_draft=True
        ).update(**data)

    def _destroy_email(self, account: Account, email_id: str) -> None:
        """Delete an email for good, as the web app allows.

        A draft is discarded. Other mail must be in the Trash or Spam first:
        its deletion is the trashbin's, under the policy of who may empty it
        (TRASHBIN_ALLOW_EMPTY). Destroying mail still in another folder is
        refused, since moving it to the Trash is not destruction.
        """
        # Locked as a submission locks it: a draft being sent is not discarded,
        # and a discarded one cannot be sent
        message = self._get_message(account, email_id, lock=True)
        self._require_edit(account, message)

        if message.is_draft:
            # Locked, so a reply cannot join the thread between the count and
            # the delete: deleting the thread would take the reply with it
            thread = models.Thread.objects.select_for_update().get(id=message.thread_id)
            if thread.messages.count() == 1:
                thread.delete()
            else:
                message.delete()
                thread.update_stats()
            return
        if not (message.is_trashed or message.is_spam):
            raise ForbiddenError("Move this email to the Trash before destroying it")
        if not self._can_empty_trash(account):
            raise ForbiddenError("This account may not delete mail from its Trash")
        scope = "trashed" if message.is_trashed else "spam"
        if not empty_trashbin(
            account.mailbox, scope, self.context.user, message_ids=[message.id]
        ):
            raise ForbiddenError("This account may not delete this email")


# ---------- EmailSubmission/set Method ----------


@MethodRegistry.register("EmailSubmission/set")
class EmailSubmissionSetMethod(BaseMethod):
    """Submit emails for delivery."""

    def execute(self, args: dict) -> dict:
        account = self._get_account(args)
        create, on_success_update = _set_args(args, "create", "onSuccessUpdateEmail")
        # The delivery worker loads the email after this call: it cannot be gone
        if args.get("onSuccessDestroyEmail") not in (None, []):
            raise InvalidArgumentsError("onSuccessDestroyEmail is not supported")
        # Each submission updates at most one email, by the implicit Email/set
        if len(create) > MAX_OBJECTS:
            raise RequestTooLargeError(f"At most {MAX_OBJECTS} submissions per call")

        created = {}
        not_created = {}

        for creation_id, submission_data in create.items():
            try:
                created[creation_id] = self._create_submission(account, submission_data)
                self.context.created_ids[creation_id] = created[creation_id]["id"]
            except JMAPError as e:
                not_created[creation_id] = e.to_set_error()

        # The patches of the submissions that succeeded, as one implicit
        # Email/set (RFC 8621 §7.5)
        updates = {}
        for creation_id, result in created.items():
            # Keys are an EmailSubmission id or "#" + its creation id
            patch = on_success_update.get(f"#{creation_id}")
            if patch is None:
                patch = on_success_update.get(result["id"])
            if patch is not None:
                updates[result["emailId"]] = patch
        if updates:
            implicit = EmailSetMethod(self.context).execute(
                {"accountId": account.id, "update": updates}
            )
            self.context.implicit_responses.append(
                ["Email/set", implicit, self.context.current_call_id]
            )

        return {
            "accountId": account.id,
            "oldState": self._get_state(),
            "newState": self._get_state(),
            "created": created or None,
            "notCreated": not_created or None,
        }

    def _create_submission(self, account: Account, submission_data: dict) -> dict:
        """Submit a draft email for delivery."""
        _object(submission_data, "An EmailSubmission")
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
            self._check_envelope(account, message, submission_data.get("envelope"))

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
            # Queue the send only once the prepared message is committed. The
            # submission is made by then: if the broker fails, the periodic
            # retry of undelivered mail sends it
            transaction.on_commit(
                lambda: send_message_task.delay(str(message.id)), robust=True
            )

        return {
            "id": str(message.id),
            "emailId": str(message.id),
            "threadId": str(message.thread_id),
            "undoStatus": "final",
        }

    @staticmethod
    def _check_envelope(account: Account, message: models.Message, envelope) -> None:
        """Refuse a draft with no recipients, and an envelope that changes them.

        Messages sends to the draft's To, Cc and Bcc from the account's address:
        an envelope may restate those, but not change them. Recipients compare
        as they go on the wire, where only their host may fold a local part.
        """
        recipients = {
            envelope_address(email)
            for email in message.recipients.values_list("contact__email", flat=True)
        }
        if not recipients:
            raise NoRecipientsError("This email has no recipients")
        if envelope is None:
            return
        try:
            mail_from = normalize_address(envelope["mailFrom"]["email"])
            rcpt_to = {envelope_address(rcpt["email"]) for rcpt in envelope["rcptTo"]}
        except (KeyError, TypeError, AttributeError) as e:
            raise InvalidPropertiesError(
                "envelope needs mailFrom and rcptTo addresses"
            ) from e
        if mail_from != normalize_address(account.address) or rcpt_to != recipients:
            raise InvalidPropertiesError(
                "A custom envelope is not supported: Messages sends to the "
                "draft's recipients from the account's address"
            )

    @staticmethod
    def _read_draft_body(message: models.Message) -> tuple[str, str]:
        """The draft's (text, html) body, as Email/set stored it."""
        if not message.draft_blob:
            return "", ""
        blob_content = message.draft_blob.get_content()
        try:
            body_data = json.loads(blob_content)
        except (json.JSONDecodeError, UnicodeDecodeError):
            # Not JSON: a plain text body
            return blob_content.decode("utf-8", errors="replace"), ""
        if isinstance(body_data, dict) and body_data.get("format") == "jmap":
            return body_data.get("textBody", ""), body_data.get("htmlBody", "")
        # The web composer keeps its editor's document, which only the web
        # app renders: never send that JSON as the text
        raise InvalidPropertiesError(
            "This draft was written in the web app: send it from there"
        )
