"""Tests for what Email/set changes: keywords, the move to the Trash, destruction."""
# pylint: disable=unused-argument

import uuid
from unittest.mock import patch

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

import pytest

from core import enums, factories, models

pytestmark = pytest.mark.django_db


@pytest.fixture(name="editor")
def fixture_editor(jmap_client, user):
    """A client for an account the user administers."""
    mailbox = factories.MailboxFactory(users_admin=[user])
    return jmap_client.for_account(str(mailbox.id)), mailbox


def add_message(mailbox, **kwargs):
    """A message in a thread of its own, held by `mailbox` as editor."""
    thread = factories.ThreadAccessFactory(
        mailbox=mailbox, role=enums.ThreadAccessRoleChoices.EDITOR
    ).thread
    return factories.MessageFactory(thread=thread, **kwargs)


def email_set(client, **args):
    """Run Email/set; return its response arguments."""
    return client.request(("Email/set", args)).data


class TestKeywords:
    """A full keywords replacement sets $seen and $flagged, and nothing else."""

    def test_replacement_sets_seen_and_flagged(self, editor):
        client, mailbox = editor
        message = add_message(mailbox)

        email_set(client, update={str(message.id): {"keywords": {"$flagged": True}}})

        access = models.ThreadAccess.objects.get(thread=message.thread)
        assert (access.read_at, access.starred_at is not None) == (None, True)

    @pytest.mark.parametrize(
        "keywords", [{"$answered": True}, {"$seen": True, "$draft": True}]
    )
    def test_replacement_refuses_what_it_cannot_set(self, editor, keywords):
        """A keyword that cannot be set refuses the whole update: nothing changes."""
        client, mailbox = editor
        message = add_message(mailbox)
        starred_at = timezone.now()
        models.ThreadAccess.objects.filter(thread=message.thread).update(
            read_at=message.created_at, starred_at=starred_at
        )

        result = email_set(client, update={str(message.id): {"keywords": keywords}})

        assert result["notUpdated"][str(message.id)]["type"] == "invalidProperties"
        access = models.ThreadAccess.objects.get(thread=message.thread)
        assert (access.read_at, access.starred_at) == (message.created_at, starred_at)

    def test_replacement_of_a_draft_keeps_draft(self, editor):
        """A draft's keywords, as Email/get gives them, can be sent back."""
        client, mailbox = editor
        draft = add_message(mailbox, is_draft=True)

        result = email_set(
            client,
            update={str(draft.id): {"keywords": {"$draft": True, "$flagged": True}}},
        )

        assert result["updated"] == {str(draft.id): None}


class TestMoveToTrash:
    """The one move Email/set makes: to the Trash, labels kept."""

    @pytest.mark.parametrize(
        "patch_of",
        [
            lambda label: {"mailboxIds": {"trash": True, label: True}},
            lambda label: {"mailboxIds/trash": True, "mailboxIds/inbox": None},
        ],
    )
    def test_a_move_to_trash(self, editor, patch_of):
        client, mailbox = editor
        message = add_message(mailbox)
        label = factories.LabelFactory(mailbox=mailbox, threads=[message.thread])

        result = email_set(client, update={str(message.id): patch_of(str(label.id))})

        assert result["updated"] == {str(message.id): None}
        message.refresh_from_db()
        assert message.is_trashed and message.trashed_at is not None
        # The thread's stats follow, so the web app lists it in Trash too
        message.thread.refresh_from_db()
        assert (message.thread.is_trashed, message.thread.has_active) == (True, False)
        got = client.request(("Email/get", {"ids": [str(message.id)]})).list[0]
        assert got["mailboxIds"] == {"trash": True, str(label.id): True}

    def test_draft_replies_go_with_it(self, editor):
        client, mailbox = editor
        message = add_message(mailbox)
        reply = factories.MessageFactory(
            thread=message.thread, parent=message, is_draft=True
        )

        email_set(client, update={str(message.id): {"mailboxIds": {"trash": True}}})

        reply.refresh_from_db()
        assert reply.is_trashed

    @pytest.mark.parametrize(
        "patch",
        [
            {"mailboxIds": {"trash": True}},
            {"mailboxIds": {"archive": True}},
            {"mailboxIds/archive": True},
            {"mailboxIds/trash": True},
            {"mailboxIds": {}},
        ],
    )
    def test_other_moves_are_refused(self, editor, patch):
        """Dropping a label, or moving anywhere but the Trash, is not done."""
        client, mailbox = editor
        message = add_message(mailbox)
        factories.LabelFactory(mailbox=mailbox, threads=[message.thread])

        result = email_set(client, update={str(message.id): patch})

        assert result["notUpdated"][str(message.id)]["type"] == "invalidProperties"
        message.refresh_from_db()
        assert not (message.is_trashed or message.is_archived)

    def test_a_viewer_may_not_trash(self, jmap_client, mailbox):
        message = add_message(mailbox)

        result = email_set(
            jmap_client, update={str(message.id): {"mailboxIds": {"trash": True}}}
        )

        assert result["notUpdated"][str(message.id)]["type"] == "forbidden"


class TestDestroy:
    """Destruction deletes for good, as the web app and the trashbin policy allow."""

    def test_a_draft_is_discarded(self, editor):
        client, mailbox = editor
        draft = add_message(mailbox, is_draft=True)

        result = email_set(client, destroy=[str(draft.id)])

        assert result["destroyed"] == [str(draft.id)]
        assert not models.Thread.objects.filter(id=draft.thread_id).exists()

    def test_a_draft_reply_leaves_its_thread(self, editor):
        client, mailbox = editor
        message = add_message(mailbox)
        draft = factories.MessageFactory(thread=message.thread, is_draft=True)

        email_set(client, destroy=[str(draft.id)])

        assert list(models.Message.objects.filter(thread=message.thread)) == [message]

    def test_mail_outside_the_trash_is_refused(self, editor):
        """Moving it to the Trash is not destruction: the client must ask for that."""
        client, mailbox = editor
        message = add_message(mailbox)

        result = email_set(client, destroy=[str(message.id)])

        assert result["notDestroyed"][str(message.id)]["type"] == "forbidden"
        message.refresh_from_db()
        assert not message.is_trashed

    @pytest.mark.parametrize("flag", ["is_trashed", "is_spam"])
    def test_trashbin_mail_is_deleted_if_the_policy_allows(
        self, editor, settings, flag
    ):
        settings.TRASHBIN_ALLOW_EMPTY = "admin"
        client, mailbox = editor
        message = add_message(mailbox, **{flag: True})
        message.thread.update_stats()

        result = email_set(client, destroy=[str(message.id)])

        assert result["destroyed"] == [str(message.id)]
        assert not models.Message.objects.filter(id=message.id).exists()

    def test_trashbin_mail_is_kept_if_the_policy_does_not(self, editor, settings):
        settings.TRASHBIN_ALLOW_EMPTY = "never"
        client, mailbox = editor
        message = add_message(mailbox, is_trashed=True)

        result = email_set(client, destroy=[str(message.id)])

        assert result["notDestroyed"][str(message.id)]["type"] == "forbidden"
        assert models.Message.objects.filter(id=message.id).exists()

    def test_the_email_is_locked_as_a_submission_locks_it(self, editor):
        """A draft being sent is not discarded under it, nor sent once discarded."""
        client, mailbox = editor
        draft = add_message(mailbox, is_draft=True)

        with CaptureQueriesContext(connection) as captured:
            email_set(client, destroy=[str(draft.id)])

        assert any("FOR UPDATE" in query["sql"] for query in captured.captured_queries)

    def test_the_thread_is_locked_before_it_is_counted(self, editor):
        """A reply that joins the thread meanwhile is not deleted with it."""
        client, mailbox = editor
        draft = add_message(mailbox, is_draft=True)
        thread_table = f'FROM "{models.Thread._meta.db_table}"'

        with CaptureQueriesContext(connection) as captured:
            email_set(client, destroy=[str(draft.id)])

        assert any(
            thread_table in query["sql"] and "FOR UPDATE" in query["sql"]
            for query in captured.captured_queries
        )

    @pytest.mark.parametrize("destroy", [[[]], [7], "an id"])
    def test_destroy_must_list_ids(self, editor, destroy):
        client, mailbox = editor
        message = add_message(mailbox, is_draft=True)

        result = client.request(
            (
                "Email/set",
                {
                    "update": {str(message.id): {"keywords/$seen": True}},
                    "destroy": destroy,
                },
            ),
            raise_errors=False,
        )

        assert result.data["type"] == "invalidArguments"
        assert models.ThreadAccess.objects.get(thread=message.thread).read_at is None


def test_more_changes_than_max_objects_in_set_change_nothing(editor):
    client, mailbox = editor
    message = add_message(mailbox)
    cap = client.get_session()["capabilities"]["urn:ietf:params:jmap:core"]
    unknown = [str(uuid.uuid4()) for _ in range(cap["maxObjectsInSet"])]

    result = client.request(
        (
            "Email/set",
            {"update": {str(message.id): {"keywords/$seen": True}}, "destroy": unknown},
        ),
        raise_errors=False,
    )

    assert result.data["type"] == "requestTooLarge"
    assert models.ThreadAccess.objects.get(thread=message.thread).read_at is None


class TestCreate:
    """Each creation succeeds or fails alone."""

    def test_a_refused_draft_leaves_nothing(self, editor, settings):
        settings.MAX_OUTGOING_BODY_SIZE = 200
        client, mailbox = editor

        def draft(body):
            return {
                "mailboxIds": {"drafts": True},
                "bodyValues": {"1": {"value": body}},
                "textBody": [{"partId": "1"}],
            }

        result = email_set(client, create={"ok": draft("hi"), "big": draft("x" * 300)})

        assert set(result["created"]) == {"ok"}
        assert result["notCreated"]["big"]["type"] == "invalidProperties"
        assert models.Thread.objects.filter(accesses__mailbox=mailbox).count() == 1

    def test_a_draft_has_no_blob_to_download(self, editor):
        """A draft has no RFC 5322 source yet: its blobId is null, as Email/get says."""
        client, _ = editor
        result = email_set(client, create={"d": {"mailboxIds": {"drafts": True}}})

        email_id = result["created"]["d"]["id"]
        assert result["created"]["d"]["blobId"] is None
        got = client.request(("Email/get", {"ids": [email_id]})).list[0]
        assert got["blobId"] is None

    @patch("core.api.jmap.sets.EmailSetMethod._update_email")
    def test_an_unexpected_failure_leaves_nothing(self, update, editor):
        """A serverFail promises no changes: what the method made is rolled back."""
        update.side_effect = RuntimeError("internal detail")
        client, mailbox = editor
        message = add_message(mailbox)

        result = client.request(
            (
                "Email/set",
                {
                    "create": {"d": {"mailboxIds": {"drafts": True}}},
                    "update": {str(message.id): {"keywords/$seen": True}},
                },
            ),
            raise_errors=False,
        )

        assert result.data == {"type": "serverFail"}
        assert not models.Message.objects.filter(is_draft=True).exists()

    @pytest.mark.parametrize(
        "draft",
        [
            "not an object",
            {"mailboxIds": {"drafts": True, "inbox": True}},
            {"mailboxIds": {"drafts": False}},
            {"mailboxIds": {"drafts": True}, "to": [{"name": "No address"}]},
            {"mailboxIds": {"drafts": True}, "to": ["to@example.com"]},
            {"mailboxIds": {"drafts": True}, "subject": 7},
            {
                "mailboxIds": {"drafts": True},
                "bodyValues": {"1": {"value": "one"}, "2": {"value": "two"}},
                "textBody": [{"partId": "1"}, {"partId": "2"}],
            },
            {"mailboxIds": {"drafts": True}, "textBody": [{"partId": "1"}]},
            {"mailboxIds": {"drafts": True}, "htmlBody": ["1"]},
            {"mailboxIds": {"drafts": True}, "textBody": [{"partId": []}]},
            {"mailboxIds": {"drafts": True}, "textBody": {}},
            {"mailboxIds": {"drafts": True}, "to": {}},
            {"mailboxIds": {"drafts": True}, "subject": []},
            {"mailboxIds": {"drafts": True}, "subject": "x" * 256},
            {"mailboxIds": {"drafts": True}, "from": [{"email": "other@example.com"}]},
            {"mailboxIds": {"drafts": True}, "replyTo": [{"email": "r@example.com"}]},
        ],
    )
    def test_a_malformed_draft_fails_alone(self, editor, draft):
        """What would be dropped or misread is refused; its sibling is created."""
        client, _ = editor

        result = email_set(
            client, create={"bad": draft, "ok": {"mailboxIds": {"drafts": True}}}
        )

        assert set(result["created"]) == {"ok"}
        assert result["notCreated"]["bad"]["type"] == "invalidProperties"

    def test_a_draft_may_be_from_the_accounts_address(self, editor):
        """The engine names the identity's address as From."""
        client, mailbox = editor
        address = f"{mailbox.local_part}@{mailbox.domain.name}"

        result = email_set(
            client,
            create={
                "d": {
                    "mailboxIds": {"drafts": True},
                    "from": [{"name": "Me", "email": address.upper()}],
                    "replyTo": None,
                    "subject": "x" * 255,
                }
            },
        )

        assert set(result["created"]) == {"d"}

    def test_create_must_be_an_object(self, editor):
        client, _ = editor

        result = client.request(("Email/set", {"create": ["d"]}), raise_errors=False)

        assert result.data["type"] == "invalidArguments"


class TestKeywordPatch:
    """A keywords/... patch sets a keyword for true, unsets it for false or null."""

    @pytest.mark.parametrize(
        "patch",
        [
            {"keywords/$seen": "false"},
            {"keywords/$flagged": 1},
            {"keywords/$draft": True},
            "not an object",
            {"keywords": []},
            {"keywords": {"$flagged": True}, "keywords/$flagged": None},
            {"keywords/$flagged": None, "keywords": {"$flagged": True}},
            {"mailboxIds": {"trash": True, "inbox": "false"}},
        ],
    )
    def test_a_malformed_patch_fails_alone(self, editor, patch):
        client, mailbox = editor
        message = add_message(mailbox)
        other = add_message(mailbox)

        result = email_set(
            client,
            update={
                str(message.id): patch,
                str(other.id): {"keywords/$flagged": True},
            },
        )

        assert result["notUpdated"][str(message.id)]["type"] == "invalidProperties"
        assert result["updated"] == {str(other.id): None}
        access = models.ThreadAccess.objects.get(thread=message.thread)
        assert (access.read_at, access.starred_at) == (None, None)
        message.refresh_from_db()
        assert not message.is_trashed

    def test_a_malformed_replacement_keeps_the_star(self, editor):
        """An empty list is not an empty keywords object."""
        client, mailbox = editor
        message = add_message(mailbox)
        starred = models.ThreadAccess.objects.filter(thread=message.thread)
        starred.update(starred_at=timezone.now())

        result = email_set(client, update={str(message.id): {"keywords": []}})

        assert result["notUpdated"][str(message.id)]["type"] == "invalidProperties"
        assert starred.get().starred_at is not None

    def test_unsetting_draft_on_sent_mail_changes_nothing(self, editor):
        """A sent draft's onSuccessUpdateEmail unsets $draft: already done."""
        client, mailbox = editor
        message = add_message(mailbox)

        result = email_set(
            client,
            update={str(message.id): {"keywords/$draft": None, "keywords/$seen": True}},
        )

        assert result["updated"] == {str(message.id): None}
        assert models.ThreadAccess.objects.get(thread=message.thread).read_at

    def test_a_draft_stays_a_draft(self, editor):
        client, mailbox = editor
        draft = add_message(mailbox, is_draft=True)

        result = email_set(client, update={str(draft.id): {"keywords/$draft": None}})

        assert result["notUpdated"][str(draft.id)]["type"] == "invalidProperties"

    @patch("core.api.jmap.sets.update_threads_mailbox_flags_task")
    def test_a_broker_failure_does_not_fail_the_update(self, task, editor):
        """The flags are committed: queueing their reindex cannot undo the reply."""
        task.delay.side_effect = ConnectionError("broker down")
        client, mailbox = editor
        message = add_message(mailbox)

        result = email_set(client, update={str(message.id): {"keywords/$seen": True}})

        assert result["updated"] == {str(message.id): None}
        task.delay.assert_called_once()
