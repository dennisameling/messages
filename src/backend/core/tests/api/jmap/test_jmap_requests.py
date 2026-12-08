"""Tests for the shape of JMAP requests: method calls, references, bounds."""
# pylint: disable=unused-argument

import uuid
from unittest.mock import patch

from django.test import TestCase

import pytest
from rest_framework import exceptions as drf_exceptions

from core import enums, factories, models
from core.api.jmap import views
from core.services.throttle import ThrottleLimitExceeded

pytestmark = pytest.mark.django_db


def post(jmap_client, method_calls):
    """POST raw method calls; return the responses."""
    with TestCase.captureOnCommitCallbacks(execute=True):
        response = jmap_client.api_client.post(
            jmap_client.api_url,
            {"using": ["urn:ietf:params:jmap:mail"], "methodCalls": method_calls},
            format="json",
        )
    assert response.status_code == 200
    return response.data["methodResponses"]


def post_raw(jmap_client, body):
    """POST a request body as it is; return the HTTP response."""
    return jmap_client.api_client.post(jmap_client.api_url, body, format="json")


@pytest.mark.parametrize(
    "call",
    [
        None,
        7,
        {"a": 1},
        "ab",
        ["Email/get", {}],
        ["Mailbox/get", [], "c0"],
        [7, {}, "c0"],
        ["Mailbox/get", {}, ["c0"]],
    ],
)
def test_malformed_call_is_not_a_request(jmap_client, call):
    """A call that is not [name, arguments, call id] makes the request notRequest."""
    response = post_raw(
        jmap_client, {"using": ["urn:ietf:params:jmap:mail"], "methodCalls": [call]}
    )

    assert response.status_code == 400
    assert response.data["type"] == "urn:ietf:params:jmap:error:notRequest"


@pytest.mark.parametrize(
    "body",
    [
        {"methodCalls": []},
        {"using": []},
        {"using": [{}], "methodCalls": []},
        {"using": [], "methodCalls": [], "createdIds": {"a": 1}},
    ],
)
def test_a_request_needs_using_and_method_calls(jmap_client, body):
    """Both are required, and using holds capability strings (RFC 8620 §3.3)."""
    response = post_raw(jmap_client, body)

    assert response.status_code == 400
    assert response.data["type"] == "urn:ietf:params:jmap:error:notRequest"


@patch("core.api.jmap.sets.send_message_task")
def test_created_ids_of_the_request_are_kept(task, jmap_client, user):
    """A request's createdIds resolves "#" ids and comes back with the new ones."""
    mailbox = factories.MailboxFactory(users_admin=[user])
    account_id = str(mailbox.id)
    (draft,) = post(
        jmap_client,
        [
            [
                "Email/set",
                {
                    "accountId": account_id,
                    "create": {
                        "d1": {
                            "mailboxIds": {"drafts": True},
                            "to": [{"email": "recipient@example.com"}],
                        }
                    },
                },
                "c0",
            ]
        ],
    )
    email_id = draft[1]["created"]["d1"]["id"]

    with TestCase.captureOnCommitCallbacks(execute=True):
        response = post_raw(
            jmap_client,
            {
                "using": ["urn:ietf:params:jmap:submission"],
                "createdIds": {"d1": email_id},
                "methodCalls": [
                    [
                        "EmailSubmission/set",
                        {
                            "accountId": account_id,
                            "create": {
                                "s1": {"emailId": "#d1", "identityId": account_id}
                            },
                        },
                        "c0",
                    ]
                ],
            },
        )

    assert response.data["methodResponses"][0][1]["created"]["s1"]["emailId"] == (
        email_id
    )
    assert response.data["createdIds"] == {"d1": email_id, "s1": email_id}
    task.delay.assert_called_once_with(email_id)


def test_a_request_without_created_ids_returns_none(jmap_client, mailbox):
    """createdIds is in the response only if the request had it."""
    response = post_raw(
        jmap_client, {"using": ["urn:ietf:params:jmap:mail"], "methodCalls": []}
    )

    assert "createdIds" not in response.data


def test_a_reference_must_name_the_response(jmap_client, mailbox):
    """A reference whose name is not the response's is invalidResultReference."""
    _, response = post(
        jmap_client,
        [
            ["Mailbox/query", {"accountId": str(mailbox.id)}, "c0"],
            [
                "Mailbox/get",
                {
                    "accountId": str(mailbox.id),
                    "#ids": {"resultOf": "c0", "name": "Email/query", "path": "/ids"},
                },
                "c1",
            ],
        ],
    )

    assert response[1]["type"] == "invalidResultReference"


@pytest.mark.parametrize(
    "reference",
    [
        {"resultOf": "c0", "name": "Mailbox/query"},
        {"resultOf": ["c0"], "name": "Mailbox/query", "path": "/ids"},
        {"resultOf": "c0", "name": "Mailbox/query", "path": "ids"},
        {"resultOf": "c0", "name": "Mailbox/query", "path": "/ids/-1"},
        {"resultOf": "c0", "name": "Mailbox/query", "path": "/ids/01"},
    ],
)
def test_a_malformed_reference_is_invalid(jmap_client, mailbox, reference):
    """resultOf, name and path are required, and path is a JSON Pointer (RFC 6901)."""
    _, response = post(
        jmap_client,
        [
            ["Mailbox/query", {"accountId": str(mailbox.id)}, "c0"],
            ["Mailbox/get", {"accountId": str(mailbox.id), "#ids": reference}, "c1"],
        ],
    )

    assert response[1]["type"] == "invalidResultReference"


def test_a_reference_takes_an_array_index(jmap_client, mailbox):
    """/list/0/emailIds is the first thread's emails."""
    thread = factories.ThreadAccessFactory(
        mailbox=mailbox, role=enums.ThreadAccessRoleChoices.EDITOR
    ).thread
    message = factories.MessageFactory(thread=thread)

    _, emails = post(
        jmap_client,
        [
            [
                "Thread/get",
                {"accountId": str(mailbox.id), "ids": [str(thread.id)]},
                "c0",
            ],
            [
                "Email/get",
                {
                    "accountId": str(mailbox.id),
                    "#ids": {
                        "resultOf": "c0",
                        "name": "Thread/get",
                        "path": "/list/0/emailIds",
                    },
                },
                "c1",
            ],
        ],
    )

    assert [email["id"] for email in emails[1]["list"]] == [str(message.id)]


def test_a_rolled_back_method_creates_no_ids(jmap_client, user):
    """A method that fails unexpectedly leaves no created ids behind it."""
    mailbox = factories.MailboxFactory(users_admin=[user])
    draft = {"mailboxIds": {"drafts": True}}

    with patch(
        "core.api.jmap.sets.EmailSetMethod._destroy_email", side_effect=RuntimeError
    ):
        response = post_raw(
            jmap_client,
            {
                "using": ["urn:ietf:params:jmap:mail"],
                "createdIds": {},
                "methodCalls": [
                    [
                        "Email/set",
                        {
                            "accountId": str(mailbox.id),
                            "create": {"d1": draft},
                            "destroy": [str(uuid.uuid4())],
                        },
                        "c0",
                    ]
                ],
            },
        )

    assert response.data["methodResponses"][0][1]["type"] == "serverFail"
    assert response.data["createdIds"] == {}
    assert not models.Message.objects.filter(thread__accesses__mailbox=mailbox).exists()


def test_a_request_over_max_size_request_is_a_limit_error(jmap_client, monkeypatch):
    """The session's maxSizeRequest is the size the endpoint refuses past."""
    cap = jmap_client.get_session()["capabilities"]["urn:ietf:params:jmap:core"]
    assert cap["maxSizeRequest"] == views.MAX_SIZE_REQUEST
    monkeypatch.setattr(views, "MAX_SIZE_REQUEST", 50)

    response = post_raw(
        jmap_client,
        {"using": ["urn:ietf:params:jmap:mail"], "methodCalls": [], "pad": "x" * 50},
    )

    assert response.status_code == 400
    assert response.data["limit"] == "maxSizeRequest"


def test_wildcard_reference_concatenates_arrays(jmap_client, user):
    """/list/*/emailIds gives one flat list of ids (RFC 8620 §3.7)."""
    mailbox = factories.MailboxFactory(users_read=[user])
    sender = factories.ContactFactory(mailbox=mailbox)
    ids = []
    for _ in range(2):
        thread = factories.ThreadFactory()
        factories.ThreadAccessFactory(
            mailbox=mailbox,
            thread=thread,
            role=enums.ThreadAccessRoleChoices.EDITOR,
        )
        ids += [
            str(factories.MessageFactory(thread=thread, sender=sender).id)
            for _ in range(2)
        ]
    thread_ids = list(
        models.Thread.objects.filter(accesses__mailbox=mailbox).values_list(
            "id", flat=True
        )
    )

    _, emails = post(
        jmap_client,
        [
            [
                "Thread/get",
                {"accountId": str(mailbox.id), "ids": [str(t) for t in thread_ids]},
                "c0",
            ],
            [
                "Email/get",
                {
                    "accountId": str(mailbox.id),
                    "#ids": {
                        "resultOf": "c0",
                        "name": "Thread/get",
                        "path": "/list/*/emailIds",
                    },
                },
                "c1",
            ],
        ],
    )

    assert sorted(e["id"] for e in emails[1]["list"]) == sorted(ids)
    assert emails[1]["notFound"] == []


def test_unknown_reference_is_invalid(jmap_client, mailbox):
    """A reference to a call that did not run is invalidResultReference."""
    (response,) = post(
        jmap_client,
        [
            [
                "Email/get",
                {
                    "accountId": str(mailbox.id),
                    "#ids": {"resultOf": "nope", "name": "X/y", "path": "/ids"},
                },
                "c0",
            ]
        ],
    )

    assert response[1]["type"] == "invalidResultReference"


@pytest.mark.parametrize(
    "bad",
    [
        {"position": 1.5},
        {"position": True},
        {"anchorOffset": "1"},
        {"anchor": 7},
        {"limit": -1},
        {"limit": "5"},
    ],
)
def test_email_query_bounds_are_invalid_arguments(jmap_client, mailbox, bad):
    """A non-integer position or anchorOffset, or a negative limit, is invalid."""
    (response,) = post(
        jmap_client, [["Email/query", {"accountId": str(mailbox.id), **bad}, "c0"]]
    )

    assert response[1]["type"] == "invalidArguments"


def test_email_query_limit_is_capped(jmap_client, mailbox):
    """The server returns at most maxObjectsInGet ids and says its limit."""
    cap = jmap_client.get_session()["capabilities"]["urn:ietf:params:jmap:core"]
    thread = factories.ThreadAccessFactory(
        mailbox=mailbox, role=enums.ThreadAccessRoleChoices.EDITOR
    ).thread
    factories.MessageFactory.create_batch(cap["maxObjectsInGet"] + 1, thread=thread)

    (response,) = post(
        jmap_client,
        [
            [
                "Email/query",
                {"accountId": str(mailbox.id), "limit": 100000, "calculateTotal": True},
                "c0",
            ]
        ],
    )

    assert response[1]["limit"] == cap["maxObjectsInGet"]
    assert len(response[1]["ids"]) == cap["maxObjectsInGet"]
    assert response[1]["total"] == cap["maxObjectsInGet"] + 1


def test_update_of_unsupported_property_is_not_reported_as_done(jmap_client, user):
    """A move other than to the Trash is not supported: notUpdated, not a no-op."""
    mailbox = factories.MailboxFactory(users_admin=[user])
    thread = factories.ThreadFactory()
    factories.ThreadAccessFactory(
        mailbox=mailbox, thread=thread, role=enums.ThreadAccessRoleChoices.EDITOR
    )
    message = factories.MessageFactory(
        thread=thread, sender=factories.ContactFactory(mailbox=mailbox)
    )

    (response,) = post(
        jmap_client,
        [
            [
                "Email/set",
                {
                    "accountId": str(mailbox.id),
                    "update": {str(message.id): {"mailboxIds": {"archive": True}}},
                },
                "c0",
            ]
        ],
    )

    assert response[1]["updated"] is None
    assert response[1]["notUpdated"][str(message.id)]["type"] == "invalidProperties"
    message.refresh_from_db()
    assert not message.is_archived


@patch("core.api.jmap.sets.send_message_task")
def test_submission_accepts_a_creation_id_reference(task, jmap_client, user):
    """EmailSubmission/set may name an email created earlier in the request as #id."""
    mailbox = factories.MailboxFactory(users_admin=[user])
    account_id = str(mailbox.id)

    draft, submission = post(
        jmap_client,
        [
            [
                "Email/set",
                {
                    "accountId": account_id,
                    "create": {
                        "d1": {
                            "mailboxIds": {"drafts": True},
                            "subject": "Hello",
                            "to": [{"email": "recipient@example.com"}],
                        }
                    },
                },
                "c0",
            ],
            [
                "EmailSubmission/set",
                {
                    "accountId": account_id,
                    "create": {"s1": {"emailId": "#d1", "identityId": account_id}},
                },
                "c1",
            ],
        ],
    )

    email_id = draft[1]["created"]["d1"]["id"]
    assert submission[1]["created"]["s1"]["emailId"] == email_id
    task.delay.assert_called_once_with(email_id)


def test_too_many_calls_is_a_limit_error(jmap_client):
    """A request over maxCallsInRequest is refused whole (RFC 8620 §3.6.1)."""
    response = jmap_client.api_client.post(
        jmap_client.api_url,
        {
            "using": ["urn:ietf:params:jmap:mail"],
            "methodCalls": [["Mailbox/get", {}, str(i)] for i in range(17)],
        },
        format="json",
    )

    assert response.status_code == 400
    assert response.data["limit"] == "maxCallsInRequest"


@pytest.mark.parametrize("method", ["Email/get", "Thread/get"])
def test_get_of_too_many_ids_is_too_large(jmap_client, mailbox, method):
    """A get over maxObjectsInGet is requestTooLarge (RFC 8620 §5.1)."""
    ids = [str(uuid.uuid4()) for _ in range(501)]

    result = jmap_client.request((method, {"ids": ids}), raise_errors=False)

    assert result.data["type"] == "requestTooLarge"


def test_null_arguments_are_their_defaults(jmap_client, user):
    """null where the RFC allows it is no argument, not a server failure."""
    factories.MailboxFactory(users_admin=[user])
    draft = {"mailboxIds": {"drafts": True}, "to": None, "bodyValues": None}

    result = jmap_client.request(
        ("Email/set", {"create": {"d": draft}, "update": None, "destroy": None})
    )

    assert "d" in result.data["created"]


def test_a_body_structure_is_refused(jmap_client, user):
    """A body this endpoint would drop is refused rather than sent empty."""
    factories.MailboxFactory(users_admin=[user])
    draft = {"mailboxIds": {"drafts": True}, "bodyStructure": {"partId": "1"}}

    result = jmap_client.request(("Email/set", {"create": {"d": draft}}))

    assert result.data["notCreated"]["d"]["type"] == "invalidProperties"


def test_query_ties_are_ordered_by_id(jmap_client, user):
    """Emails sharing a sort key keep one order, so paging neither skips nor repeats."""
    mailbox = factories.MailboxFactory(users_read=[user])
    sender = factories.ContactFactory(mailbox=mailbox)
    thread = factories.ThreadFactory()
    factories.ThreadAccessFactory(mailbox=mailbox, thread=thread)
    for _ in range(6):
        factories.MessageFactory(thread=thread, sender=sender)
    models.Message.objects.filter(thread=thread).update(
        created_at=models.Message.objects.filter(thread=thread).first().created_at
    )

    ids = jmap_client.request(("Email/query", {})).ids

    assert ids == sorted(ids)


def submit_draft(jmap_client, mailbox, role=enums.ThreadAccessRoleChoices.EDITOR):
    """Submit a draft of `mailbox`'s, on a thread it holds with `role`."""
    thread = factories.ThreadFactory()
    factories.ThreadAccessFactory(mailbox=mailbox, thread=thread, role=role)
    sender = factories.ContactFactory(mailbox=mailbox)
    draft = factories.MessageFactory(thread=thread, sender=sender, is_draft=True)
    factories.MessageRecipientFactory(
        message=draft, contact=factories.ContactFactory(mailbox=mailbox)
    )
    submission = {"emailId": str(draft.id), "identityId": str(mailbox.id)}
    return jmap_client.request(
        ("EmailSubmission/set", {"create": {"s": submission}})
    ).data["notCreated"]["s"]


def test_submission_needs_the_thread_editable(jmap_client, user):
    """A sender on the mailbox may not send on a thread it only views."""
    mailbox = factories.MailboxFactory(users_admin=[user])

    error = submit_draft(
        jmap_client, mailbox, role=enums.ThreadAccessRoleChoices.VIEWER
    )

    assert error["type"] == "forbidden"


@pytest.mark.parametrize(
    "refusal, error_type",
    [
        (ThrottleLimitExceeded("Too many", "mailbox", 10, 10, 60), "rateLimit"),
        (drf_exceptions.ValidationError("Too many recipients"), "invalidProperties"),
    ],
)
def test_a_refused_send_is_a_set_error(jmap_client, user, refusal, error_type):
    """A send Messages refuses is that submission's error, not a serverFail."""
    mailbox = factories.MailboxFactory(users_admin=[user])

    with patch("core.api.jmap.sets.prepare_outbound_message", side_effect=refusal):
        error = submit_draft(jmap_client, mailbox)

    assert error["type"] == error_type
