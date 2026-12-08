"""Fixtures for JMAP API tests."""
# pylint: disable=redefined-outer-name

from datetime import timedelta

from django.conf import settings
from django.test import TestCase
from django.utils import timezone

import pytest
from rest_framework.test import APIClient

from core import enums, factories

CORE = "urn:ietf:params:jmap:core"
MAIL = "urn:ietf:params:jmap:mail"
SUBMISSION = "urn:ietf:params:jmap:submission"


@pytest.fixture
def api_client():
    """Provide an instance of the API client for tests."""
    return APIClient()


@pytest.fixture
def user():
    """Create a test user."""
    return factories.UserFactory()


@pytest.fixture
def mailbox(user):
    """Create a mailbox with user access."""
    return factories.MailboxFactory(users_read=[user])


@pytest.fixture
def mailbox_with_threads(user):
    """Create a mailbox with multiple threads and messages."""
    mailbox = factories.MailboxFactory(users_read=[user])

    # Create 5 threads with messages
    for i in range(5):
        thread = factories.ThreadFactory(subject=f"Thread {i}")
        factories.ThreadAccessFactory(
            mailbox=mailbox,
            thread=thread,
            role=enums.ThreadAccessRoleChoices.EDITOR,
        )

        # Create a contact for the sender in this mailbox
        sender = factories.ContactFactory(mailbox=mailbox)

        # Create 1-3 messages per thread
        for j in range(1, (i % 3) + 2):
            factories.MessageFactory(
                thread=thread,
                subject=f"Message {j} in Thread {i}",
                sender=sender,
                created_at=timezone.now() - timedelta(days=i, hours=j),
            )

        thread.update_stats()

    return mailbox


class JMAPTestClient:
    """Posts JMAP method calls, each a (name, arguments) pair, as the user."""

    def __init__(self, api_client: APIClient, user, account_id: str | None = None):
        self.api_client = api_client
        self.user = user
        self.account_id = account_id
        self.api_url = f"/api/{settings.API_VERSION}/jmap/"
        self.api_client.force_authenticate(user=user)

    def for_account(self, account_id: str) -> "JMAPTestClient":
        """A client whose calls address `account_id`."""
        return JMAPTestClient(self.api_client, self.user, account_id)

    def get_session(self):
        """Get the JMAP session."""
        response = self.api_client.get(f"/api/{settings.API_VERSION}/jmap/session")
        assert response.status_code == 200, f"Session request failed: {response.data}"
        return response.data

    def request(self, calls, raise_errors: bool = True):
        """
        Post one call, or a list of calls, in one request.

        A call without an accountId addresses this client's account, or else
        the session's primary account. Call ids are the calls' positions, so a
        back-reference names call "0", "1"...
        """
        single = isinstance(calls, tuple)
        account_id = self.account_id or self.get_session()["primaryAccounts"].get(MAIL)
        method_calls = [
            [name, {"accountId": account_id, **args}, str(index)]
            for index, (name, args) in enumerate([calls] if single else calls)
        ]
        # Run what the request leaves for its commit, as a real request's
        # commit would: the send it queues, for one.
        with TestCase.captureOnCommitCallbacks(execute=True):
            response = self.api_client.post(
                self.api_url,
                {"using": [CORE, MAIL, SUBMISSION], "methodCalls": method_calls},
                format="json",
            )
        assert response.status_code == 200, f"JMAP request failed: {response.data}"

        results = []
        for method_name, result, call_id in response.data["methodResponses"]:
            if method_name == "error" and raise_errors:
                raise JMAPTestError(f"JMAP error: {result}")
            results.append(JMAPTestResponse(method_name, result, call_id))
        return results[0] if single and len(results) == 1 else results


class JMAPTestResponse:
    """A response from a JMAP method call."""

    def __init__(self, method_name: str, data: dict, call_id: str):
        self.method_name = method_name
        self.data = data
        self.call_id = call_id

    @property
    def ids(self):
        """The "ids" of a query result."""
        return self.data.get("ids", [])

    @property
    def list(self):
        """The "list" of a get result."""
        return self.data.get("list", [])

    @property
    def not_found(self):
        """The "notFound" of a get result."""
        return self.data.get("notFound", [])


class JMAPTestError(Exception):
    """Exception raised when a JMAP method call fails."""


@pytest.fixture
def jmap_client(api_client, user):
    """Create a JMAP test client for the user."""
    return JMAPTestClient(api_client, user)
