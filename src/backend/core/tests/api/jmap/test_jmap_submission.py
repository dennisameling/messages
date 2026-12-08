"""Tests for what EmailSubmission/set accepts: envelopes and onSuccess arguments."""
# pylint: disable=unused-argument

from unittest.mock import patch

import pytest

from core import factories, models

pytestmark = pytest.mark.django_db


@pytest.fixture(name="sender")
def fixture_sender(jmap_client, user):
    """A client for an account the user administers, and that account's id."""
    mailbox = factories.MailboxFactory(users_admin=[user])
    return jmap_client.for_account(str(mailbox.id)), mailbox


@pytest.fixture(name="task", autouse=True)
def fixture_task():
    """The delivery task, which no test runs."""
    with patch("core.api.jmap.sets.send_message_task") as task:
        yield task


def create_draft(client) -> str:
    """A draft to To and Bcc recipients, by Email/set; its id."""
    result = client.request(
        (
            "Email/set",
            {
                "create": {
                    "d": {
                        "mailboxIds": {"drafts": True},
                        "to": [{"email": "to@example.com"}],
                        "bcc": [{"email": "bcc@example.com"}],
                    }
                }
            },
        )
    )
    return result.data["created"]["d"]["id"]


def submit(client, mailbox, email_id, **args):
    """Run EmailSubmission/set for one submission; return the responses."""
    submission = {"emailId": email_id, "identityId": str(mailbox.id)}
    submission.update(args.pop("submission", {}))
    return client.request(
        ("EmailSubmission/set", {"create": {"s": submission}, **args}),
        raise_errors=False,
    )


def envelope(mail_from, *rcpt_to):
    """An Envelope (RFC 8621 §7) of addresses."""
    return {
        "mailFrom": {"email": mail_from},
        "rcptTo": [{"email": rcpt} for rcpt in rcpt_to],
    }


class TestEnvelope:
    """An envelope may restate the draft's sender and recipients, not change them."""

    def test_the_drafts_envelope_is_sent(self, sender, task):
        """The engine sends this one: From, and To + Cc + Bcc, any case."""
        client, mailbox = sender
        email_id = create_draft(client)
        address = mailbox.local_part + "@" + mailbox.domain.name

        result = submit(
            client,
            mailbox,
            email_id,
            submission={
                "envelope": envelope(
                    address.upper(), "to@example.com", "bcc@EXAMPLE.com"
                )
            },
        )

        assert set(result.data["created"]) == {"s"}
        task.delay.assert_called_once_with(email_id)

    @pytest.mark.parametrize(
        "make_envelope",
        [
            lambda address: envelope(address, "to@example.com"),
            lambda address: envelope(
                address, "to@example.com", "bcc@example.com", "more@example.com"
            ),
            lambda address: envelope(
                "other@example.com", "to@example.com", "bcc@example.com"
            ),
            lambda address: {"rcptTo": []},
            lambda address: "an envelope",
            # Only the recipient's host may fold the local part
            lambda address: envelope(address, "to@example.com", "BCC@example.com"),
        ],
    )
    def test_another_envelope_is_refused(self, sender, task, make_envelope):
        client, mailbox = sender
        email_id = create_draft(client)
        address = mailbox.local_part + "@" + mailbox.domain.name

        result = submit(
            client,
            mailbox,
            email_id,
            submission={"envelope": make_envelope(address)},
        )

        assert result.data["notCreated"]["s"]["type"] == "invalidProperties"
        assert models.Message.objects.get(id=email_id).is_draft
        task.delay.assert_not_called()


@pytest.mark.parametrize("with_envelope", [False, True])
def test_a_draft_with_no_recipients_is_refused(sender, task, with_envelope):
    """It stays a draft to finish."""
    client, mailbox = sender
    address = mailbox.local_part + "@" + mailbox.domain.name
    submission = {"envelope": envelope(address)} if with_envelope else {}
    created = client.request(
        ("Email/set", {"create": {"d": {"mailboxIds": {"drafts": True}}}})
    )
    email_id = created.data["created"]["d"]["id"]

    result = submit(client, mailbox, email_id, submission=submission)

    assert result.data["notCreated"]["s"]["type"] == "noRecipients"
    assert models.Message.objects.get(id=email_id).is_draft
    task.delay.assert_not_called()


@pytest.mark.django_db(transaction=True)
def test_a_broker_failure_keeps_the_submission(sender, task):
    """The send is queued once the submission commits: a failure there undoes nothing.

    The periodic retry of undelivered mail sends it instead. A transactional
    test, so the callbacks run at the commit, inside the request.
    """
    task.delay.side_effect = ConnectionError("broker down")
    client, mailbox = sender
    email_id = create_draft(client)
    submission = {"emailId": email_id, "identityId": str(mailbox.id)}

    response = client.api_client.post(
        client.api_url,
        {
            "using": [
                "urn:ietf:params:jmap:core",
                "urn:ietf:params:jmap:mail",
                "urn:ietf:params:jmap:submission",
            ],
            "methodCalls": [
                [
                    "EmailSubmission/set",
                    {"accountId": str(mailbox.id), "create": {"s": submission}},
                    "c0",
                ]
            ],
            "createdIds": {},
        },
        format="json",
    )

    assert set(response.data["methodResponses"][0][1]["created"]) == {"s"}
    assert response.data["createdIds"] == {"s": email_id}
    task.delay.assert_called_once_with(email_id)
    assert not models.Message.objects.get(id=email_id).is_draft


def test_more_submissions_than_max_objects_in_set_are_refused(sender, task):
    client, mailbox = sender
    email_id = create_draft(client)
    create = {
        f"s{i}": {"emailId": email_id, "identityId": str(mailbox.id)}
        for i in range(501)
    }

    result = client.request(
        ("EmailSubmission/set", {"create": create}), raise_errors=False
    )

    assert result.data["type"] == "requestTooLarge"
    assert models.Message.objects.get(id=email_id).is_draft


def test_on_success_destroy_is_refused(sender, task):
    """The delivery worker loads the email: it cannot be destroyed on submission."""
    client, mailbox = sender
    email_id = create_draft(client)

    result = submit(client, mailbox, email_id, onSuccessDestroyEmail=["#s"])

    assert result.data["type"] == "invalidArguments"
    assert models.Message.objects.get(id=email_id).is_draft
    task.delay.assert_not_called()


def test_a_submission_must_be_an_object(sender):
    client, mailbox = sender

    result = client.request(
        ("EmailSubmission/set", {"create": {"s": "not an object"}}),
        raise_errors=False,
    )

    assert result.data["notCreated"]["s"]["type"] == "invalidProperties"


def test_the_engines_on_success_patch_applies(sender):
    """Out of Drafts, into Sent, $draft unset: where sending put it already."""
    client, mailbox = sender
    email_id = create_draft(client)
    patch_ = {
        "mailboxIds/drafts": None,
        "mailboxIds/sent": True,
        "keywords/$draft": None,
    }

    responses = submit(client, mailbox, email_id, onSuccessUpdateEmail={"#s": patch_})

    assert responses[1].data["updated"] == {email_id: None}
