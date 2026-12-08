"""Tests for the JMAP session endpoint."""

from django.conf import settings

import pytest

from core import factories

pytestmark = pytest.mark.django_db

MAIL = "urn:ietf:params:jmap:mail"
SUBMISSION = "urn:ietf:params:jmap:submission"


def get_session(api_client, user):
    """The session the user gets."""
    api_client.force_authenticate(user=user)
    response = api_client.get(f"/api/{settings.API_VERSION}/jmap/session")
    assert response.status_code == 200
    return response.data


class TestJMAPSession:
    """Tests for GET /api/v1.0/jmap/session."""

    def test_session_returns_capabilities(self, api_client, user):
        """Mail and submission list their properties on each account (RFC 8621)."""
        session = get_session(api_client, user)

        assert "urn:ietf:params:jmap:core" in session["capabilities"]
        assert session["capabilities"][MAIL] == {}
        assert session["capabilities"][SUBMISSION] == {}

    def test_every_accessible_mailbox_is_an_account(self, api_client, user):
        """The user's own mailbox is personal; one shared with them is not."""
        domain = factories.MailDomainFactory(name="example.com")
        own = factories.MailboxFactory(
            local_part="alice", domain=domain, users_admin=[user]
        )
        shared = factories.MailboxFactory(
            local_part="sales", domain=domain, users_read=[user]
        )
        factories.MailboxFactory()  # not accessible
        user.email = "alice@example.com"
        user.save()

        session = get_session(api_client, user)

        assert set(session["accounts"]) == {str(own.id), str(shared.id)}
        assert session["accounts"][str(own.id)]["name"] == "alice@example.com"
        assert session["accounts"][str(own.id)]["isPersonal"] is True
        assert session["accounts"][str(shared.id)]["name"] == "sales@example.com"
        assert session["accounts"][str(shared.id)]["isPersonal"] is False
        assert session["primaryAccounts"][MAIL] == str(own.id)
        assert session["username"] == "alice@example.com"

    def test_submission_is_offered_where_the_user_may_send(self, api_client, user):
        """A sender gets submission on the account; a viewer only mail."""
        sender = factories.MailboxFactory(users_admin=[user])
        viewer = factories.MailboxFactory(users_read=[user])

        session = get_session(api_client, user)

        sender_capabilities = session["accounts"][str(sender.id)]["accountCapabilities"]
        assert "maxSizeMailboxName" in sender_capabilities[MAIL]
        assert "maxDelayedSend" in sender_capabilities[SUBMISSION]
        viewer_capabilities = session["accounts"][str(viewer.id)]["accountCapabilities"]
        assert set(viewer_capabilities) == {MAIL}
        assert session["primaryAccounts"][SUBMISSION] == str(sender.id)

    def test_session_state_follows_the_accounts(self, api_client, user):
        """The state is stable until an account is added."""
        factories.MailboxFactory(users_read=[user])
        first = get_session(api_client, user)["state"]
        assert get_session(api_client, user)["state"] == first

        factories.MailboxFactory(users_read=[user])

        assert get_session(api_client, user)["state"] != first

    def test_session_returns_api_url(self, api_client, user):
        """Test that the session includes the API URL."""
        session = get_session(api_client, user)

        assert f"/api/{settings.API_VERSION}/jmap/" in session["apiUrl"]

    def test_session_requires_authentication(self, api_client):
        """Test that the session endpoint requires authentication."""
        response = api_client.get(f"/api/{settings.API_VERSION}/jmap/session")

        assert response.status_code == 401
