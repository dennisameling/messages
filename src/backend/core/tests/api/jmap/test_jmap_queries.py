"""Tests for /query windows and sorts, filters that match all, and /get properties."""
# pylint: disable=unused-argument

import uuid
from datetime import timedelta

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

import pytest

from core import enums, factories, models

pytestmark = pytest.mark.django_db


@pytest.fixture(name="emails")
def fixture_emails(mailbox):
    """Four emails of the mailbox, newest first, each in a thread of its own."""
    now = timezone.now()
    emails = []
    for age in range(4):
        thread = factories.ThreadAccessFactory(
            mailbox=mailbox, role=enums.ThreadAccessRoleChoices.EDITOR
        ).thread
        message = factories.MessageFactory(thread=thread)
        # created_at is set on save: date the message afterwards
        models.Message.objects.filter(id=message.id).update(
            created_at=now - timedelta(hours=age)
        )
        emails.append(str(message.id))
    return emails


def query(jmap_client, **args):
    """Run Email/query; return its response arguments."""
    return jmap_client.request(("Email/query", args)).data


def error(jmap_client, method, **args):
    """The type of the error one call is answered with."""
    result = jmap_client.request((method, args), raise_errors=False)
    assert result.method_name == "error"
    return result.data["type"]


class TestWindow:
    """position, anchor and anchorOffset pick where the results start (§5.5)."""

    def test_a_negative_position_counts_from_the_end(self, jmap_client, emails):
        result = query(jmap_client, position=-1)

        assert (result["ids"], result["position"]) == ([emails[-1]], 3)

    def test_a_position_before_the_start_starts_at_the_first(self, jmap_client, emails):
        result = query(jmap_client, position=-10, limit=1)

        assert (result["ids"], result["position"]) == ([emails[0]], 0)

    def test_an_anchor_starts_the_page_after_it(self, jmap_client, emails):
        """The engine's walk pages this way: after the last id of the last page."""
        result = query(jmap_client, anchor=emails[1], anchorOffset=1, limit=2)

        assert (result["ids"], result["position"]) == (emails[2:4], 2)

    def test_a_negative_anchor_offset_starts_before_it(self, jmap_client, emails):
        before = query(jmap_client, anchor=emails[2], anchorOffset=-1, limit=1)
        clamped = query(jmap_client, anchor=emails[2], anchorOffset=-5, limit=1)

        assert (before["ids"], before["position"]) == ([emails[1]], 1)
        assert (clamped["ids"], clamped["position"]) == ([emails[0]], 0)

    def test_an_anchor_not_in_the_results_is_not_found(self, jmap_client, emails):
        assert (
            error(
                jmap_client,
                "Email/query",
                anchor=emails[0],
                filter={"inMailbox": "trash"},
            )
            == "anchorNotFound"
        )

    def test_mailbox_query_takes_an_anchor(self, jmap_client, mailbox):
        result = jmap_client.request(
            ("Mailbox/query", {"anchor": "sent", "anchorOffset": 1, "limit": 2})
        )

        assert result.ids == ["archive", "junk"]


class TestSort:
    """Comparators are applied, or refused: never replaced."""

    def test_is_ascending_defaults_to_true(self, jmap_client, emails):
        result = query(jmap_client, sort=[{"property": "receivedAt"}])

        assert result["ids"] == emails[::-1]

    def test_an_unsupported_property_is_unsupported_sort(self, jmap_client, emails):
        sort = [{"property": "from"}]
        assert error(jmap_client, "Email/query", sort=sort) == "unsupportedSort"

    def test_an_unsupported_collation_is_unsupported_sort(self, jmap_client, emails):
        sort = [{"property": "subject", "collation": "i;unicode-casemap"}]
        assert error(jmap_client, "Email/query", sort=sort) == "unsupportedSort"

    def test_mailboxes_sort_by_sort_order_and_name(self, jmap_client, mailbox):
        factories.LabelFactory(mailbox=mailbox, name="beta")
        factories.LabelFactory(mailbox=mailbox, name="Alpha")

        def names(sort):
            ids = jmap_client.request(("Mailbox/query", {"sort": sort})).ids
            found = jmap_client.request(("Mailbox/get", {"ids": ids})).list
            by_id = {m["id"]: m["name"] for m in found}
            return [by_id[mailbox_id] for mailbox_id in ids]

        descending = names([{"property": "sortOrder", "isAscending": False}])
        by_name = names([{"property": "name"}])
        assert descending[-1] == "Inbox"
        assert by_name.index("Alpha") < by_name.index("beta")

    def test_mailbox_query_refuses_an_unsupported_sort(self, jmap_client, mailbox):
        sort = [{"property": "role"}]
        assert error(jmap_client, "Mailbox/query", sort=sort) == "unsupportedSort"


class TestFilter:
    """An empty condition matches every email, inside operators too."""

    def test_an_empty_condition_matches_all(self, jmap_client, mailbox):
        inbox = factories.ThreadAccessFactory(
            mailbox=mailbox, role=enums.ThreadAccessRoleChoices.EDITOR
        ).thread
        in_inbox = str(factories.MessageFactory(thread=inbox).id)
        trashed = str(factories.MessageFactory(thread=inbox, is_trashed=True).id)

        def ids(operator, conditions):
            filter_obj = {"operator": operator, "conditions": conditions}
            return set(query(jmap_client, filter=filter_obj)["ids"])

        assert ids("OR", [{}, {"inMailbox": "trash"}]) == {in_inbox, trashed}
        assert ids("NOT", [{}]) == set()
        assert ids("OR", [{"operator": "AND", "conditions": []}]) == {
            in_inbox,
            trashed,
        }


class TestProperties:
    """An explicit list of properties is applied, an empty one too: id stays."""

    @pytest.mark.parametrize(
        "method", ["Mailbox/get", "Email/get", "Thread/get", "Identity/get"]
    )
    def test_no_properties_is_the_id_alone(self, jmap_client, user, method):
        # An account the user may send from has an Identity too
        mailbox = factories.MailboxFactory(users_admin=[user])
        client = jmap_client.for_account(str(mailbox.id))
        message = factories.MessageFactory(
            thread=factories.ThreadAccessFactory(
                mailbox=mailbox, role=enums.ThreadAccessRoleChoices.EDITOR
            ).thread
        )
        ids = {
            "Mailbox/get": ["inbox"],
            "Email/get": [str(message.id)],
            "Thread/get": [str(message.thread_id)],
            "Identity/get": None,
        }[method]

        result = client.request((method, {"ids": ids, "properties": []}))

        assert result.list
        assert all(list(obj) == ["id"] for obj in result.list)

    def test_properties_must_be_a_list(self, jmap_client, mailbox):
        assert (
            error(jmap_client, "Mailbox/get", properties="name") == "invalidArguments"
        )


def test_thread_get_queries_once_for_every_thread(jmap_client, mailbox):
    """The threads' emails are fetched together, not thread by thread."""

    def thread_ids(count):
        threads = []
        for _ in range(count):
            thread = factories.ThreadAccessFactory(
                mailbox=mailbox, role=enums.ThreadAccessRoleChoices.EDITOR
            ).thread
            factories.MessageFactory.create_batch(2, thread=thread)
            threads.append(str(thread.id))
        return threads

    def queries(ids):
        with CaptureQueriesContext(connection) as captured:
            jmap_client.request(("Thread/get", {"ids": ids}))
        return len(captured.captured_queries)

    assert queries(thread_ids(1)) == queries(thread_ids(5))


@pytest.fixture(name="sorted_emails")
def fixture_sorted_emails(mailbox):
    """Six emails in three threads, with tied and missing sort keys."""
    now = timezone.now()
    keys = [
        # (thread, hours old, sent hours ago or None, subject)
        (0, 0, None, "beta"),
        (0, 1, 1, "Beta"),
        (1, 1, 1, "alpha"),
        (1, 2, None, None),
        (2, 3, 5, "beta"),
        (2, 3, 2, "Alpha"),
    ]
    threads = [
        factories.ThreadAccessFactory(
            mailbox=mailbox, role=enums.ThreadAccessRoleChoices.EDITOR
        ).thread
        for _ in range(3)
    ]
    for thread, age, sent, subject in keys:
        message = factories.MessageFactory(thread=threads[thread])
        models.Message.objects.filter(id=message.id).update(
            created_at=now - timedelta(hours=age),
            sent_at=None if sent is None else now - timedelta(hours=sent),
            subject=subject,
        )


class TestAnchorInTheDatabase:
    """An anchor is found by counting what sorts before it, not by listing all."""

    @pytest.mark.parametrize(
        "sort",
        [
            None,
            [{"property": "receivedAt"}],
            [{"property": "sentAt"}],
            [{"property": "sentAt", "isAscending": False}],
            [{"property": "subject", "collation": "i;octet"}],
            [{"property": "subject", "isAscending": False}],
            [{"property": "subject"}, {"property": "sentAt", "isAscending": False}],
            [{"property": "size"}],
        ],
    )
    @pytest.mark.parametrize("collapse", [False, True])
    def test_each_anchor_is_where_the_listing_has_it(
        self, jmap_client, sorted_emails, sort, collapse
    ):
        args = {"collapseThreads": collapse, **({"sort": sort} if sort else {})}
        listed = query(jmap_client, **args)["ids"]
        assert len(listed) == (3 if collapse else 6)

        for index, anchor in enumerate(listed):
            result = query(jmap_client, anchor=anchor, limit=1, **args)

            assert (result["position"], result["ids"]) == (index, [anchor])

    def test_the_results_are_not_listed_whole(self, jmap_client, emails):
        table = f'"{models.Message._meta.db_table}"'
        listing = f'SELECT {table}."id" AS "id" FROM {table}'

        with CaptureQueriesContext(connection) as captured:
            query(jmap_client, anchor=emails[1], anchorOffset=1, limit=1)

        listings = [q["sql"] for q in captured.captured_queries if listing in q["sql"]]
        assert listings
        assert all("LIMIT" in sql for sql in listings)


def test_total_is_given_only_when_asked_for(jmap_client, emails):
    with CaptureQueriesContext(connection) as captured:
        assert "total" not in query(jmap_client)
    assert not any("COUNT(" in q["sql"] for q in captured.captured_queries)

    assert query(jmap_client, calculateTotal=True)["total"] == 4
    assert "total" not in jmap_client.request(("Mailbox/query", {})).data
    assert jmap_client.request(("Mailbox/query", {"calculateTotal": True})).data[
        "total"
    ]
    assert error(jmap_client, "Email/query", calculateTotal="yes") == "invalidArguments"


def mailbox_names(jmap_client, sort):
    """The names of the account's Mailboxes, in a Mailbox/query's order."""
    ids = jmap_client.request(("Mailbox/query", {"sort": sort})).ids
    found = jmap_client.request(("Mailbox/get", {"ids": ids})).list
    by_id = {m["id"]: m["name"] for m in found}
    return [by_id[mailbox_id] for mailbox_id in ids]


@pytest.mark.parametrize(
    "collation,first", [("i;octet", "Beta"), ("i;ascii-casemap", "alpha")]
)
def test_names_and_subjects_sort_by_the_collation(
    jmap_client, mailbox, collation, first
):
    """i;octet puts B (0x42) before a (0x61); i;ascii-casemap folds A-Z first."""
    subjects = {}
    for name in ("alpha", "Beta"):
        factories.LabelFactory(mailbox=mailbox, name=name)
        thread = factories.ThreadAccessFactory(
            mailbox=mailbox, role=enums.ThreadAccessRoleChoices.EDITOR
        ).thread
        subjects[str(factories.MessageFactory(thread=thread, subject=name).id)] = name

    names = mailbox_names(jmap_client, [{"property": "name", "collation": collation}])
    ids = query(jmap_client, sort=[{"property": "subject", "collation": collation}])
    by_subject = [subjects[email_id] for email_id in ids["ids"]]

    assert [n for n in names if n in subjects.values()][0] == first
    assert by_subject[0] == first


@pytest.mark.parametrize(
    "method,args",
    [
        ("Mailbox/query", {"filter": {"name": 7}}),
        ("Mailbox/query", {"filter": {"hasAnyRole": "yes"}}),
        ("Mailbox/query", {"filter": []}),
        ("Email/query", {"filter": {"inMailbox": []}}),
        ("Email/query", {"filter": []}),
        ("Email/query", {"filter": "inbox"}),
        ("Email/query", {"filter": {"operator": "OR", "conditions": {}}}),
        ("Email/query", {"filter": {"operator": "AND", "conditions": [[]]}}),
        ("Email/query", {"collapseThreads": "yes"}),
    ],
)
def test_a_malformed_query_is_invalid_arguments(jmap_client, mailbox, method, args):
    assert error(jmap_client, method, **args) == "invalidArguments"


GETS = ["Mailbox/get", "Email/get", "Thread/get", "Identity/get"]


class TestGetIds:
    """Each /get takes a list of ids, at most maxObjectsInGet, each answered once."""

    @pytest.mark.parametrize("method", GETS)
    @pytest.mark.parametrize("ids", [7, "inbox", [7]])
    def test_ids_must_be_a_list_of_ids(self, jmap_client, mailbox, method, ids):
        assert error(jmap_client, method, ids=ids) == "invalidArguments"

    @pytest.mark.parametrize("method", GETS)
    def test_more_ids_than_the_limit_are_too_large(self, jmap_client, mailbox, method):
        ids = [str(uuid.uuid4()) for _ in range(501)]
        assert error(jmap_client, method, ids=ids) == "requestTooLarge"

    @pytest.mark.parametrize("method", GETS)
    def test_an_id_asked_for_twice_is_answered_once(self, jmap_client, mailbox, method):
        missing = str(uuid.uuid4())

        result = jmap_client.request((method, {"ids": [missing, missing]}))

        assert result.not_found == [missing]


@pytest.mark.parametrize("reference_first", [False, True])
def test_an_argument_given_both_ways_is_invalid(jmap_client, mailbox, reference_first):
    """Which would apply would depend on the order of the keys (RFC 8620 §3.7)."""
    pairs = [
        ("ids", ["inbox"]),
        ("#ids", {"resultOf": "0", "name": "Mailbox/query", "path": "/ids"}),
    ]
    args = dict(pairs[::-1] if reference_first else pairs)

    results = jmap_client.request(
        [("Mailbox/query", {}), ("Mailbox/get", args)], raise_errors=False
    )

    assert (results[1].method_name, results[1].data["type"]) == (
        "error",
        "invalidArguments",
    )
