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

    response = api_client.get(download_url(user.id, message.blob_id))

    assert response.status_code == 200
    assert response.content == RAW
    assert response["Content-Type"] == "message/rfc822"
    assert "message.eml" in response["Content-Disposition"]


def test_download_of_another_users_blob_is_not_found(api_client, message):
    """A blob in a mailbox the user cannot read is not found."""
    other = factories.UserFactory()
    api_client.force_authenticate(user=other)

    response = api_client.get(download_url(other.id, message.blob_id))

    assert response.status_code == 404


def test_download_for_another_account_is_not_found(api_client, user, message):
    """The accountId must be the user's own."""
    api_client.force_authenticate(user=user)

    response = api_client.get(download_url(factories.UserFactory().id, message.blob_id))

    assert response.status_code == 404
