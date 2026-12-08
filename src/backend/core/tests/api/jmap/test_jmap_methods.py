"""Tests for the JMAP methods."""
# pylint: disable=unused-argument

import json
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone
from unittest.mock import patch

from django.utils import timezone

import pytest

from core import enums, factories, models

pytestmark = pytest.mark.django_db


FOLDER_IDS = ["inbox", "drafts", "sent", "archive", "junk", "trash"]


def add_message(mailbox, **kwargs):
    """A message in a thread of its own, held by `mailbox`."""
    thread = factories.ThreadFactory()
    factories.ThreadAccessFactory(
        mailbox=mailbox, thread=thread, role=enums.ThreadAccessRoleChoices.EDITOR
    )
    sender = factories.ContactFactory(mailbox=mailbox)
    return factories.MessageFactory(thread=thread, sender=sender, **kwargs)


class TestMailboxQuery:
    """Tests for Mailbox/query method."""

    def test_mailbox_query_lists_the_folders(self, jmap_client, mailbox):
        """Each Messages folder is a Mailbox, its role as its id."""
        result = jmap_client.request(("Mailbox/query", {}))

        assert result.ids == FOLDER_IDS

    def test_mailbox_query_filters_by_role(self, jmap_client, mailbox):
        """Mailbox/query filters by role."""
        result = jmap_client.request(("Mailbox/query", {"filter": {"role": "trash"}}))

        assert result.ids == ["trash"]

    def test_labels_are_mailboxes_nested_by_name(self, jmap_client, mailbox):
        """A label is a Mailbox, a child of the label its name is under."""
        projects = factories.LabelFactory(mailbox=mailbox, name="Work/Projects")
        work = models.Label.objects.get(mailbox=mailbox, name="Work")
        factories.LabelFactory(name="Elsewhere")  # another mailbox's

        result = jmap_client.request(("Mailbox/get", {"ids": None}))

        labels = {m["id"]: m for m in result.list if m["role"] is None}
        assert set(labels) == {str(work.id), str(projects.id)}
        assert labels[str(work.id)]["parentId"] is None
        assert labels[str(projects.id)]["name"] == "Projects"
        assert labels[str(projects.id)]["parentId"] == str(work.id)


class TestMailboxGet:
    """Tests for Mailbox/get method."""

    def test_mailbox_get_counts_the_folder(self, jmap_client, mailbox):
        """A folder counts the account's messages its flags place in it."""
        read = add_message(mailbox)
        models.ThreadAccess.objects.filter(thread=read.thread).update(
            read_at=read.created_at
        )
        add_message(mailbox)
        add_message(mailbox, is_archived=True)

        result = jmap_client.request(("Mailbox/get", {"ids": ["inbox", "archive"]}))

        counts = {m["id"]: (m["totalEmails"], m["unreadEmails"]) for m in result.list}
        assert counts == {"inbox": (2, 1), "archive": (1, 1)}

    def test_mailbox_get_with_back_reference(self, jmap_client, mailbox):
        """Mailbox/get works with back-references from Mailbox/query."""
        results = jmap_client.request(
            [
                ("Mailbox/query", {"filter": {"role": "inbox"}}),
                (
                    "Mailbox/get",
                    {
                        "#ids": {
                            "resultOf": "0",
                            "name": "Mailbox/query",
                            "path": "/ids",
                        }
                    },
                ),
            ]
        )

        assert results[1].list[0]["role"] == "inbox"
        assert results[1].list[0]["name"] == "Inbox"

    def test_a_viewer_may_only_mark_mail(self, jmap_client, mailbox):
        """A viewer may set seen and flagged, but not move or send mail."""
        result = jmap_client.request(("Mailbox/get", {"ids": ["inbox"]}))

        rights = result.list[0]["myRights"]
        assert rights["maySetSeen"] is True
        assert rights["maySetKeywords"] is True
        assert rights["mayAddItems"] is False
        assert rights["maySubmit"] is False

    @pytest.mark.parametrize(
        ("allow_empty", "may_destroy"), [("editor", True), ("never", False)]
    )
    def test_rights_follow_what_email_set_does(
        self, jmap_client, user, settings, allow_empty, may_destroy
    ):
        """An editor adds drafts and trash, removes from folders, never from labels."""
        settings.TRASHBIN_ALLOW_EMPTY = allow_empty
        mailbox = factories.MailboxFactory(users_admin=[user])
        label = factories.LabelFactory(mailbox=mailbox)

        result = jmap_client.for_account(str(mailbox.id)).request(("Mailbox/get", {}))

        rights = {
            m["id"]: (m["myRights"]["mayAddItems"], m["myRights"]["mayRemoveItems"])
            for m in result.list
        }
        assert rights == {
            "inbox": (False, True),
            "drafts": (True, True),
            "sent": (False, True),
            "archive": (False, True),
            "junk": (False, True),
            "trash": (True, may_destroy),
            str(label.id): (False, False),
        }

    def test_counts_only_when_asked(self, jmap_client, mailbox):
        """Mailbox/get leaves out counts the properties do not ask for."""
        result = jmap_client.request(
            ("Mailbox/get", {"ids": ["inbox"], "properties": ["name"]})
        )

        assert result.list == [{"id": "inbox", "name": "Inbox"}]

    def test_mailbox_get_returns_not_found(self, jmap_client, mailbox):
        """Test that Mailbox/get returns notFound for non-existent IDs."""
        fake_id = "00000000-0000-0000-0000-000000000000"

        result = jmap_client.request(("Mailbox/get", {"ids": [fake_id]}))

        assert len(result.list) == 0
        assert fake_id in result.not_found


class TestAccounts:
    """Each mailbox is an account of its own."""

    def test_each_account_holds_its_mailboxs_mail(self, jmap_client, user):
        """A call addresses one account and sees only that mailbox's mail."""
        sales = factories.MailboxFactory(users_read=[user])
        support = factories.MailboxFactory(users_read=[user])
        sales_message = add_message(sales)
        support_message = add_message(support)

        sales_ids = (
            jmap_client.for_account(str(sales.id)).request(("Email/query", {})).ids
        )
        support_ids = (
            jmap_client.for_account(str(support.id)).request(("Email/query", {})).ids
        )

        assert sales_ids == [str(sales_message.id)]
        assert support_ids == [str(support_message.id)]

    def test_read_state_is_the_accounts_own(self, jmap_client, user):
        """A thread both mailboxes hold is read in one, unread in the other."""
        sales = factories.MailboxFactory(users_read=[user])
        support = factories.MailboxFactory(users_read=[user])
        message = add_message(sales)
        factories.ThreadAccessFactory(mailbox=support, thread=message.thread)
        models.ThreadAccess.objects.filter(mailbox=sales).update(
            read_at=message.created_at
        )

        def seen(mailbox):
            client = jmap_client.for_account(str(mailbox.id))
            email = client.request(("Email/get", {"ids": [str(message.id)]})).list[0]
            return email["keywords"].get("$seen", False)

        assert (seen(sales), seen(support)) == (True, False)

    def test_an_inaccessible_account_is_not_found(self, jmap_client, mailbox):
        """A mailbox the user cannot access is no account of theirs."""
        other = factories.MailboxFactory()

        result = jmap_client.for_account(str(other.id)).request(
            ("Email/query", {}), raise_errors=False
        )

        assert result.method_name == "error"
        assert result.data["type"] == "accountNotFound"


class TestEmailQuery:
    """Tests for Email/query method."""

    def test_email_query_returns_emails(self, jmap_client, mailbox_with_threads):
        """Test that Email/query returns emails the user has access to."""
        result = jmap_client.request(("Email/query", {}))

        assert len(result.ids) > 0

    def test_email_query_filters_by_folder_and_label(self, jmap_client, mailbox):
        """inMailbox takes a folder, by its role, or a label."""
        inbox = add_message(mailbox)
        archived = add_message(mailbox, is_archived=True)
        label = factories.LabelFactory(mailbox=mailbox, threads=[archived.thread])

        def query(mailbox_id):
            return jmap_client.request(
                ("Email/query", {"filter": {"inMailbox": mailbox_id}})
            ).ids

        assert query("inbox") == [str(inbox.id)]
        assert query("archive") == [str(archived.id)]
        assert query(str(label.id)) == [str(archived.id)]
        assert query("00000000-0000-0000-0000-000000000000") == []

    def test_email_query_takes_filter_operators(self, jmap_client, mailbox):
        """Conditions combine with OR, AND and NOT (RFC 8620 §5.5)."""
        inbox = add_message(mailbox)
        archived = add_message(mailbox, is_archived=True)
        add_message(mailbox, is_trashed=True)

        def query(filter_obj):
            return set(jmap_client.request(("Email/query", {"filter": filter_obj})).ids)

        either = [{"inMailbox": "inbox"}, {"inMailbox": "archive"}]
        assert query({"operator": "OR", "conditions": either}) == {
            str(inbox.id),
            str(archived.id),
        }
        assert query({"operator": "AND", "conditions": either}) == set()
        assert query({"operator": "NOT", "conditions": [{"inMailbox": "trash"}]}) == {
            str(inbox.id),
            str(archived.id),
        }

    def test_label_conditions_test_each_label(self, jmap_client, mailbox):
        """AND of two labels finds mail in both; OR lists it once."""
        both = add_message(mailbox)
        only_a = add_message(mailbox)
        label_a = factories.LabelFactory(
            mailbox=mailbox, threads=[both.thread, only_a.thread]
        )
        label_b = factories.LabelFactory(mailbox=mailbox, threads=[both.thread])
        labels = [{"inMailbox": str(label_a.id)}, {"inMailbox": str(label_b.id)}]

        def query(operator):
            filter_obj = {"operator": operator, "conditions": labels}
            result = jmap_client.request(
                ("Email/query", {"filter": filter_obj, "calculateTotal": True})
            )
            return sorted(result.ids), result.data["total"]

        assert query("AND") == ([str(both.id)], 1)
        assert query("OR") == (sorted([str(both.id), str(only_a.id)]), 2)

    @pytest.mark.parametrize(
        "value", ["2026-01-02", "2026-01-02T00:00:00", "2026-01-02T00:00:00+01:00", 7]
    )
    def test_a_date_filter_needs_a_utc_date(self, jmap_client, mailbox, value):
        """after/before take a UTCDate: a date alone or an offset is invalid."""
        result = jmap_client.request(
            ("Email/query", {"filter": {"after": value}}), raise_errors=False
        )

        assert result.data["type"] == "invalidArguments"

    def test_a_date_filter_takes_fractional_seconds(self, jmap_client, mailbox):
        """A UTCDate may carry a fraction of a second."""
        message = add_message(mailbox)

        result = jmap_client.request(
            ("Email/query", {"filter": {"after": "2000-01-01T00:00:00.5Z"}})
        )

        assert result.ids == [str(message.id)]

    def test_email_query_refuses_an_unsupported_filter(self, jmap_client, mailbox):
        """A condition the server cannot apply is an error, not ignored."""
        result = jmap_client.request(
            ("Email/query", {"filter": {"text": "hello"}}), raise_errors=False
        )

        assert result.data["type"] == "unsupportedFilter"

    def test_email_query_with_collapse_threads(self, jmap_client, mailbox):
        """A thread's first match in the requested sort stands for it."""
        thread = factories.ThreadAccessFactory(
            mailbox=mailbox, role=enums.ThreadAccessRoleChoices.EDITOR
        ).thread
        sender = factories.ContactFactory(mailbox=mailbox)
        newest, middle, oldest = [
            factories.MessageFactory(thread=thread, sender=sender) for _ in range(3)
        ]
        other = add_message(mailbox)
        # created_at is set on save: date the messages afterwards
        now = timezone.now()
        for message, age in ((newest, 0), (middle, 1), (oldest, 2), (other, 24)):
            models.Message.objects.filter(id=message.id).update(
                created_at=now - timedelta(hours=age)
            )

        def query(is_ascending):
            sort = [{"property": "receivedAt", "isAscending": is_ascending}]
            result = jmap_client.request(
                (
                    "Email/query",
                    {"collapseThreads": True, "sort": sort, "calculateTotal": True},
                )
            )
            return result.ids, result.data["total"]

        assert query(False) == ([str(newest.id), str(other.id)], 2)
        assert query(True) == ([str(other.id), str(oldest.id)], 2)

    def test_email_query_sorts_by_received_at(self, jmap_client, user):
        """Test that Email/query sorts by receivedAt."""
        mailbox = factories.MailboxFactory(users_read=[user])
        thread = factories.ThreadFactory()
        factories.ThreadAccessFactory(
            mailbox=mailbox, thread=thread, role=enums.ThreadAccessRoleChoices.EDITOR
        )
        sender = factories.ContactFactory(mailbox=mailbox)

        # Created newest first, then dated: created_at is set on save
        msg_new = factories.MessageFactory(thread=thread, sender=sender)
        msg_old = factories.MessageFactory(thread=thread, sender=sender)
        models.Message.objects.filter(id=msg_old.id).update(
            created_at=timezone.now() - timedelta(days=2)
        )

        result = jmap_client.request(
            (
                "Email/query",
                {"sort": [{"property": "receivedAt", "isAscending": False}]},
            )
        )

        # Newest should be first
        assert result.ids.index(str(msg_new.id)) < result.ids.index(str(msg_old.id))


class TestEmailGet:
    """Tests for Email/get method."""

    def test_email_get_returns_email_details(self, jmap_client, user):
        """Test that Email/get returns email details."""
        mailbox = factories.MailboxFactory(users_read=[user])
        thread = factories.ThreadFactory(subject="Test Subject")
        factories.ThreadAccessFactory(
            mailbox=mailbox, thread=thread, role=enums.ThreadAccessRoleChoices.EDITOR
        )
        sender = factories.ContactFactory(
            name="Sender", email="sender@test.com", mailbox=mailbox
        )
        message = factories.MessageFactory(
            thread=thread,
            subject="Test Email",
            sender=sender,
        )

        result = jmap_client.request(("Email/get", {"ids": [str(message.id)]}))

        assert len(result.list) == 1
        email = result.list[0]
        assert email["id"] == str(message.id)
        assert email["threadId"] == str(thread.id)
        assert email["subject"] == "Test Email"
        assert email["from"][0]["email"] == "sender@test.com"

    def test_email_get_lists_folders_and_labels(self, jmap_client, mailbox):
        """mailboxIds holds the email's folder and its thread's labels."""
        message = add_message(mailbox, is_sender=True, is_archived=True)
        label = factories.LabelFactory(mailbox=mailbox, threads=[message.thread])

        result = jmap_client.request(("Email/get", {"ids": [str(message.id)]}))

        assert result.list[0]["mailboxIds"] == {
            "sent": True,
            "archive": True,
            str(label.id): True,
        }

    def test_email_get_dates_are_utc_dates(self, jmap_client, user):
        """receivedAt is an RFC 8620 UTCDate: "Z", and no fraction when it is zero."""
        mailbox = factories.MailboxFactory(users_read=[user])
        thread = factories.ThreadFactory()
        factories.ThreadAccessFactory(
            mailbox=mailbox, thread=thread, role=enums.ThreadAccessRoleChoices.EDITOR
        )
        sender = factories.ContactFactory(mailbox=mailbox)
        message = factories.MessageFactory(thread=thread, sender=sender)
        models.Message.objects.filter(id=message.id).update(
            created_at=datetime(2026, 1, 2, 3, 4, 5, tzinfo=dt_timezone.utc)
        )

        result = jmap_client.request(("Email/get", {"ids": [str(message.id)]}))

        assert result.list[0]["receivedAt"] == "2026-01-02T03:04:05Z"

    def test_email_get_with_properties(self, jmap_client, user):
        """Test that Email/get respects the properties parameter."""
        mailbox = factories.MailboxFactory(users_read=[user])
        thread = factories.ThreadFactory()
        factories.ThreadAccessFactory(
            mailbox=mailbox, thread=thread, role=enums.ThreadAccessRoleChoices.EDITOR
        )
        sender = factories.ContactFactory(mailbox=mailbox)
        message = factories.MessageFactory(thread=thread, sender=sender)

        result = jmap_client.request(
            (
                "Email/get",
                {"ids": [str(message.id)], "properties": ["threadId", "subject"]},
            )
        )

        email = result.list[0]
        assert "id" in email  # id is always included
        assert "threadId" in email
        assert "subject" in email
        assert "from" not in email  # not requested

    def test_email_get_includes_keywords(self, jmap_client, user):
        """Test that Email/get includes keywords (flags)."""
        mailbox = factories.MailboxFactory(users_read=[user])
        thread = factories.ThreadFactory()
        access = factories.ThreadAccessFactory(
            mailbox=mailbox, thread=thread, role=enums.ThreadAccessRoleChoices.EDITOR
        )
        sender = factories.ContactFactory(mailbox=mailbox)
        message = factories.MessageFactory(thread=thread, sender=sender, is_draft=True)
        access.read_at = message.created_at  # $seen
        access.starred_at = timezone.now()  # $flagged
        access.save()

        result = jmap_client.request(("Email/get", {"ids": [str(message.id)]}))

        keywords = result.list[0]["keywords"]
        assert keywords.get("$seen") is True
        assert keywords.get("$flagged") is True
        assert keywords.get("$draft") is True


class TestChanges:
    """Messages keeps no change history: every /changes asks for a resync."""

    @pytest.mark.parametrize(
        "method",
        [
            "Mailbox/changes",
            "Mailbox/queryChanges",
            "Thread/changes",
            "Email/changes",
            "Email/queryChanges",
            "Identity/changes",
        ],
    )
    def test_changes_cannot_be_calculated(self, jmap_client, mailbox, method):
        """The client is told to sync again from scratch (RFC 8620 §5.2, §5.6)."""
        result = jmap_client.request((method, {"sinceState": "0"}), raise_errors=False)

        assert result.method_name == "error"
        assert result.data["type"] == "cannotCalculateChanges"

    def test_changes_of_an_inaccessible_account(self, jmap_client, mailbox):
        """An account the user cannot access is not found, as for any method."""
        client = jmap_client.for_account(str(factories.MailboxFactory().id))

        result = client.request(
            ("Email/changes", {"sinceState": "0"}), raise_errors=False
        )

        assert result.data["type"] == "accountNotFound"


class TestThreadGet:
    """Tests for Thread/get method."""

    def test_thread_get_returns_thread_with_email_ids(self, jmap_client, user):
        """Test that Thread/get returns thread with emailIds."""
        mailbox = factories.MailboxFactory(users_read=[user])
        thread = factories.ThreadFactory()
        factories.ThreadAccessFactory(
            mailbox=mailbox, thread=thread, role=enums.ThreadAccessRoleChoices.EDITOR
        )
        sender = factories.ContactFactory(mailbox=mailbox)

        # Created newest first, then dated: the order is the dates', not the
        # order of creation (created_at is set on save)
        msg3, msg1, msg2 = [
            factories.MessageFactory(thread=thread, sender=sender) for _ in range(3)
        ]
        now = timezone.now()
        for message, age in ((msg1, 2), (msg2, 1), (msg3, 0)):
            models.Message.objects.filter(id=message.id).update(
                created_at=now - timedelta(hours=age)
            )

        result = jmap_client.request(("Thread/get", {"ids": [str(thread.id)]}))

        assert len(result.list) == 1
        thread_data = result.list[0]
        assert thread_data["id"] == str(thread.id)
        assert len(thread_data["emailIds"]) == 3

        # Check order (oldest to newest)
        assert thread_data["emailIds"] == [str(msg1.id), str(msg2.id), str(msg3.id)]

    def test_thread_get_returns_not_found(self, jmap_client, mailbox):
        """Test that Thread/get returns notFound for non-existent IDs."""
        fake_id = "00000000-0000-0000-0000-000000000000"

        result = jmap_client.request(("Thread/get", {"ids": [fake_id]}))

        assert len(result.list) == 0
        assert fake_id in result.not_found


class TestEmailSet:
    """Tests for Email/set method."""

    def test_create_draft(self, jmap_client, user):
        """Test creating a draft email via Email/set."""
        mailbox = factories.MailboxFactory(users_admin=[user])

        result = jmap_client.request(
            (
                "Email/set",
                {
                    "create": {
                        "draft1": {
                            "mailboxIds": {"drafts": True},
                            "subject": "Test Draft",
                            "from": [
                                {
                                    "name": "Sender",
                                    "email": f"{mailbox.local_part}@{mailbox.domain.name}",
                                }
                            ],
                            "to": [{"name": "Recipient", "email": "to@example.com"}],
                            "bodyValues": {"1": {"value": "Hello, world!"}},
                            "textBody": [{"partId": "1", "type": "text/plain"}],
                            "keywords": {"$draft": True},
                        }
                    }
                },
            )
        )

        assert result.data["created"] is not None
        created = result.data["created"]["draft1"]
        assert "id" in created
        assert "threadId" in created

        # Verify the message was actually created
        message = models.Message.objects.get(id=created["id"])
        assert message.is_draft is True
        assert message.subject == "Test Draft"

    def test_create_draft_with_html_body(self, jmap_client, user):
        """Test creating a draft with HTML body."""
        factories.MailboxFactory(users_admin=[user])

        result = jmap_client.request(
            (
                "Email/set",
                {
                    "create": {
                        "draft1": {
                            "mailboxIds": {"drafts": True},
                            "subject": "HTML Draft",
                            "to": [{"name": "Recipient", "email": "to@example.com"}],
                            "bodyValues": {
                                "t1": {"value": "Plain text body"},
                                "h1": {"value": "<p>HTML body</p>"},
                            },
                            "textBody": [{"partId": "t1", "type": "text/plain"}],
                            "htmlBody": [{"partId": "h1", "type": "text/html"}],
                        }
                    }
                },
            )
        )

        created = result.data["created"]["draft1"]
        message = models.Message.objects.get(id=created["id"])
        assert message.is_draft is True

        # Verify body stored in draft_blob
        blob_content = json.loads(message.draft_blob.get_content())
        assert blob_content["format"] == "jmap"
        assert blob_content["textBody"] == "Plain text body"
        assert blob_content["htmlBody"] == "<p>HTML body</p>"

    def test_create_draft_outside_drafts(self, jmap_client, user):
        """A new email is a draft: its mailboxIds must hold Drafts."""
        factories.MailboxFactory(users_admin=[user])
        fake_id = "00000000-0000-0000-0000-000000000000"

        result = jmap_client.request(
            (
                "Email/set",
                {
                    "create": {
                        "draft1": {
                            "mailboxIds": {fake_id: True},
                            "subject": "Test",
                        }
                    }
                },
            ),
            raise_errors=False,
        )

        assert result.data["notCreated"]["draft1"]["type"] == "invalidProperties"

    def test_a_viewer_may_not_write_or_trash(self, jmap_client, mailbox):
        """Drafts and the trash change the mailbox for everyone: viewers may not."""
        message = add_message(mailbox)

        result = jmap_client.request(
            (
                "Email/set",
                {
                    "create": {"draft1": {"mailboxIds": {"drafts": True}}},
                    "destroy": [str(message.id)],
                },
            )
        )

        assert result.data["notCreated"]["draft1"]["type"] == "forbidden"
        assert result.data["notDestroyed"][str(message.id)]["type"] == "forbidden"

    def test_update_keywords(self, jmap_client, user):
        """A viewer may set $seen and $flagged: they are the account's own state."""
        mailbox = factories.MailboxFactory(users_read=[user])
        thread = factories.ThreadFactory()
        access = factories.ThreadAccessFactory(
            mailbox=mailbox, thread=thread, role=enums.ThreadAccessRoleChoices.EDITOR
        )
        sender = factories.ContactFactory(mailbox=mailbox)
        message = factories.MessageFactory(thread=thread, sender=sender)

        result = jmap_client.request(
            (
                "Email/set",
                {
                    "update": {
                        str(message.id): {
                            "keywords/$seen": True,
                            "keywords/$flagged": True,
                        }
                    }
                },
            )
        )

        assert result.data["updated"] is not None
        assert str(message.id) in result.data["updated"]

        access.refresh_from_db()
        assert access.read_at == message.created_at
        assert access.starred_at is not None

    def test_unseen_moves_read_watermark_before_message(self, jmap_client, user):
        """Unsetting $seen marks the message and newer ones unread, not older ones."""
        mailbox = factories.MailboxFactory(users_read=[user])
        thread = factories.ThreadFactory()
        access = factories.ThreadAccessFactory(
            mailbox=mailbox, thread=thread, role=enums.ThreadAccessRoleChoices.EDITOR
        )
        sender = factories.ContactFactory(mailbox=mailbox)
        older = factories.MessageFactory(thread=thread, sender=sender)
        newer = factories.MessageFactory(thread=thread, sender=sender)
        # created_at is set on save: date the older one afterwards
        models.Message.objects.filter(id=older.id).update(
            created_at=timezone.now() - timedelta(hours=1)
        )
        access.read_at = newer.created_at
        access.save()

        jmap_client.request(
            ("Email/set", {"update": {str(newer.id): {"keywords/$seen": False}}})
        )

        result = jmap_client.request(
            ("Email/get", {"ids": [str(older.id), str(newer.id)]})
        )
        seen = {e["id"]: e["keywords"].get("$seen", False) for e in result.list}
        assert seen == {str(older.id): True, str(newer.id): False}

    def test_update_unknown_email_is_not_found(self, jmap_client, mailbox):
        """Updating an email that does not exist is a notFound SetError."""
        fake_id = "00000000-0000-0000-0000-000000000000"

        result = jmap_client.request(
            ("Email/set", {"update": {fake_id: {"keywords/$seen": True}}})
        )

        assert result.data["notUpdated"][fake_id]["type"] == "notFound"

    @patch("core.api.jmap.sets.EmailSetMethod._create_email")
    def test_unexpected_error_hides_details(self, mock_create, jmap_client, mailbox):
        """An unexpected exception is a serverFail that does not expose its text."""
        mock_create.side_effect = RuntimeError("internal detail")

        result = jmap_client.request(
            ("Email/set", {"create": {"draft1": {"subject": "x"}}}), raise_errors=False
        )

        assert result.method_name == "error"
        assert result.data == {"type": "serverFail"}


class TestEmailSubmission:
    """Tests for EmailSubmission/set method."""

    @patch("core.api.jmap.sets.send_message_task")
    def test_submit_draft(self, mock_send_task, jmap_client, user):
        """Test submitting a draft for delivery."""
        mailbox = factories.MailboxFactory(users_admin=[user])

        # First create a draft via Email/set
        create_result = jmap_client.request(
            (
                "Email/set",
                {
                    "create": {
                        "draft1": {
                            "mailboxIds": {"drafts": True},
                            "subject": "Send Test",
                            "to": [{"name": "Recipient", "email": "to@example.com"}],
                            "bodyValues": {"1": {"value": "Message body"}},
                            "textBody": [{"partId": "1", "type": "text/plain"}],
                        }
                    }
                },
            )
        )
        email_id = create_result.data["created"]["draft1"]["id"]

        # Submit it
        result = jmap_client.request(
            (
                "EmailSubmission/set",
                {
                    "create": {
                        "sub1": {
                            "emailId": email_id,
                            "identityId": str(mailbox.id),
                        }
                    }
                },
            )
        )

        assert result.data["created"] is not None
        submission = result.data["created"]["sub1"]
        assert submission["emailId"] == email_id
        assert submission["undoStatus"] == "final"

        # Verify the message is no longer a draft
        message = models.Message.objects.get(id=email_id)
        assert message.is_draft is False

        # Verify send_message_task was queued
        mock_send_task.delay.assert_called_once_with(email_id)

    def test_submit_non_draft_fails(self, jmap_client, user):
        """Test that submitting a non-draft email fails."""
        mailbox = factories.MailboxFactory(users_admin=[user])
        thread = factories.ThreadFactory()
        factories.ThreadAccessFactory(
            mailbox=mailbox, thread=thread, role=enums.ThreadAccessRoleChoices.EDITOR
        )
        sender = factories.ContactFactory(mailbox=mailbox)
        message = factories.MessageFactory(thread=thread, sender=sender, is_draft=False)

        result = jmap_client.request(
            (
                "EmailSubmission/set",
                {
                    "create": {
                        "sub1": {
                            "emailId": str(message.id),
                            "identityId": str(mailbox.id),
                        }
                    }
                },
            ),
            raise_errors=False,
        )

        assert result.data["notCreated"] is not None
        assert "sub1" in result.data["notCreated"]

    def test_submit_invalid_identity_fails(self, jmap_client, user):
        """Test that submitting with an invalid identity fails."""
        factories.MailboxFactory(users_admin=[user])

        # Create a draft first
        create_result = jmap_client.request(
            (
                "Email/set",
                {
                    "create": {
                        "draft1": {
                            "mailboxIds": {"drafts": True},
                            "subject": "Test",
                            "to": [{"name": "R", "email": "r@example.com"}],
                            "bodyValues": {"1": {"value": "body"}},
                            "textBody": [{"partId": "1", "type": "text/plain"}],
                        }
                    }
                },
            )
        )
        email_id = create_result.data["created"]["draft1"]["id"]

        fake_identity = "00000000-0000-0000-0000-000000000000"
        result = jmap_client.request(
            (
                "EmailSubmission/set",
                {
                    "create": {
                        "sub1": {
                            "emailId": email_id,
                            "identityId": fake_identity,
                        }
                    }
                },
            ),
            raise_errors=False,
        )

        assert result.data["notCreated"]["sub1"]["type"] == "invalidProperties"

    def test_a_viewer_may_not_send(self, jmap_client, mailbox):
        """Sending as a mailbox needs the sender role on it."""
        message = add_message(mailbox, is_draft=True)

        result = jmap_client.request(
            (
                "EmailSubmission/set",
                {
                    "create": {
                        "sub1": {
                            "emailId": str(message.id),
                            "identityId": str(mailbox.id),
                        }
                    }
                },
            )
        )

        assert result.data["notCreated"]["sub1"]["type"] == "forbidden"

    @patch("core.api.jmap.sets.send_message_task")
    def test_on_success_update_applies_only_its_own_patch(
        self, mock_send_task, jmap_client, user
    ):
        """onSuccessUpdateEmail applies the patch keyed by the submission's creation id."""
        mailbox = factories.MailboxFactory(users_admin=[user])
        create_result = jmap_client.request(
            (
                "Email/set",
                {
                    "create": {
                        "draft1": {
                            "mailboxIds": {"drafts": True},
                            "subject": "Test",
                            "to": [{"name": "R", "email": "r@example.com"}],
                            "bodyValues": {"1": {"value": "body"}},
                            "textBody": [{"partId": "1", "type": "text/plain"}],
                        }
                    }
                },
            )
        )
        email_id = create_result.data["created"]["draft1"]["id"]

        responses = jmap_client.request(
            (
                "EmailSubmission/set",
                {
                    "create": {
                        "sub1": {"emailId": email_id, "identityId": str(mailbox.id)}
                    },
                    "onSuccessUpdateEmail": {
                        "#sub1": {"keywords/$seen": False},
                        "#other": {"keywords/$flagged": True},
                    },
                },
            )
        )

        assert [r.method_name for r in responses] == [
            "EmailSubmission/set",
            "Email/set",
        ]
        assert responses[1].data["updated"] == {email_id: None}
        # Sending marks the email read: the patch made it unread again
        message = models.Message.objects.get(id=email_id)
        access = models.ThreadAccess.objects.get(
            mailbox=mailbox, thread__messages__id=email_id
        )
        assert access.read_at < message.created_at
        assert access.starred_at is None

    @patch("core.api.jmap.sets.send_message_task")
    def test_on_success_updates_are_one_email_set(
        self, mock_send_task, jmap_client, user
    ):
        """Two submissions' patches come back as one implicit Email/set."""
        mailbox = factories.MailboxFactory(users_admin=[user])
        draft = {
            "mailboxIds": {"drafts": True},
            "to": [{"email": "r@example.com"}],
            "bodyValues": {"1": {"value": "body"}},
            "textBody": [{"partId": "1", "type": "text/plain"}],
        }
        created = jmap_client.request(
            ("Email/set", {"create": {"d1": draft, "d2": draft}})
        ).data["created"]
        email_ids = [created["d1"]["id"], created["d2"]["id"]]

        responses = jmap_client.request(
            (
                "EmailSubmission/set",
                {
                    "create": {
                        f"s{i}": {"emailId": email_id, "identityId": str(mailbox.id)}
                        for i, email_id in enumerate(email_ids)
                    },
                    "onSuccessUpdateEmail": {
                        "#s0": {"keywords/$flagged": True},
                        "#s1": {"keywords/$flagged": True},
                    },
                },
            )
        )

        assert [r.method_name for r in responses] == [
            "EmailSubmission/set",
            "Email/set",
        ]
        assert responses[1].data["updated"] == dict.fromkeys(email_ids)

    @patch("core.api.jmap.sets.send_message_task")
    @pytest.mark.parametrize(
        "body", [[{"type": "paragraph"}], {"arbitrary": "json content"}]
    )
    def test_a_web_composer_draft_is_not_sent(
        self, mock_send_task, jmap_client, user, body
    ):
        """A draft holding the web editor's document is refused, not sent as JSON."""
        mailbox = factories.MailboxFactory(users_admin=[user])
        message = factories.MessageFactory(
            thread=factories.ThreadAccessFactory(
                mailbox=mailbox, role=enums.ThreadAccessRoleChoices.EDITOR
            ).thread,
            is_draft=True,
            draft_blob=models.Blob.objects.create_blob(
                content=json.dumps(body).encode(), content_type="application/json"
            ),
        )

        result = jmap_client.request(
            (
                "EmailSubmission/set",
                {
                    "create": {
                        "s1": {
                            "emailId": str(message.id),
                            "identityId": str(mailbox.id),
                        }
                    }
                },
            )
        )

        assert result.data["notCreated"]["s1"]["type"] == "invalidProperties"
        message.refresh_from_db()
        assert message.is_draft is True
        mock_send_task.delay.assert_not_called()


class TestIdentityGet:
    """Tests for Identity/get method."""

    def test_list_identities(self, jmap_client, user):
        """Test listing all identities."""
        mailbox = factories.MailboxFactory(users_admin=[user])

        result = jmap_client.request(("Identity/get", {}))

        assert len(result.list) >= 1
        identity_ids = [i["id"] for i in result.list]
        assert str(mailbox.id) in identity_ids

        # Check identity fields
        identity = next(i for i in result.list if i["id"] == str(mailbox.id))
        expected_email = f"{mailbox.local_part}@{mailbox.domain.name}"
        assert identity["email"] == expected_email
        assert identity["mayDelete"] is False

    def test_a_viewer_has_no_identity(self, jmap_client, mailbox):
        """Only a role that may send has the mailbox as an identity."""
        result = jmap_client.request(("Identity/get", {}))

        assert result.list == []

    def test_filter_by_id(self, jmap_client, user):
        """Test getting a specific identity by ID."""
        mailbox = factories.MailboxFactory(users_admin=[user])

        result = jmap_client.request(("Identity/get", {"ids": [str(mailbox.id)]}))

        assert len(result.list) == 1
        assert result.list[0]["id"] == str(mailbox.id)

    def test_identity_not_found(self, jmap_client, mailbox):
        """Test that nonexistent identity IDs appear in notFound."""
        fake_id = "00000000-0000-0000-0000-000000000000"

        result = jmap_client.request(("Identity/get", {"ids": [fake_id]}))

        assert len(result.list) == 0
        assert fake_id in result.not_found
