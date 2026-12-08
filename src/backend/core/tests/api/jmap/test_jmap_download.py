"""Tests for the JMAP blob download endpoint."""
# pylint: disable=redefined-outer-name

from django.conf import settings

import pytest

from core import enums, factories

pytestmark = pytest.mark.django_db

RAW = b"Subject: Hello\r\nFrom: a@example.com\r\n\r\nBody\r\n"


@pytest.fixture
def message(user):
    """A message with a raw source, in a mailbox the user can read."""
    mailbox = factories.MailboxFactory(users_read=[user])
    thread = factories.ThreadFactory()
    factories.ThreadAccessFactory(
        mailbox=mailbox, thread=thread, role=enums.ThreadAccessRoleChoices.EDITOR
    )
    sender = factories.ContactFactory(mailbox=mailbox)
    return factories.MessageFactory(thread=thread, sender=sender, raw_mime=RAW)


def download_url(account_id, blob_id, accept="message/rfc822"):
    """The download URL, as the session template expands it."""
    return (
        f"/api/{settings.API_VERSION}/jmap/download/"
        f"{account_id}/{blob_id}/message.eml?accept={accept}"
    )


def test_session_download_url_names_every_variable(api_client, user):
    """The template carries accountId, blobId, type and name (RFC 8620 §2)."""
    api_client.force_authenticate(user=user)

    template = api_client.get(f"/api/{settings.API_VERSION}/jmap/session").data[
        "downloadUrl"
    ]

    for variable in ("{accountId}", "{blobId}", "{type}", "{name}"):
        assert variable in template


def test_download_returns_the_raw_source(api_client, user, message):
    """A message's blobId downloads its RFC 5322 bytes, as the asked type."""
    api_client.force_authenticate(user=user)

    account_id = message.thread.accesses.get().mailbox_id
    response = api_client.get(download_url(account_id, message.blob_id))

    assert response.status_code == 200
    assert response.content == RAW
    assert response["Content-Type"] == "message/rfc822"
    assert "message.eml" in response["Content-Disposition"]


def test_download_of_another_accounts_blob_is_not_found(api_client, user, message):
    """A blob is downloaded from the account that holds it, and no other."""
    other = factories.MailboxFactory(users_read=[user])
    api_client.force_authenticate(user=user)

    response = api_client.get(download_url(other.id, message.blob_id))

    assert response.status_code == 404


def test_download_from_an_inaccessible_account_is_not_found(api_client, message):
    """The accountId must be a mailbox the user can access."""
    other = factories.UserFactory()
    api_client.force_authenticate(user=other)
    account_id = message.thread.accesses.get().mailbox_id

    response = api_client.get(download_url(account_id, message.blob_id))

    assert response.status_code == 404
