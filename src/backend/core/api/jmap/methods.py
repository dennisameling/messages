"""JMAP method registry and handlers."""

import logging
import re
import string
import uuid
from dataclasses import dataclass
from datetime import datetime
from datetime import timezone as dt_timezone
from functools import cache, reduce
from operator import and_, or_
from typing import Any

from django.db.models import CharField, F, Func, OuterRef, Prefetch, Q, Subquery, Value
from django.db.models.functions import Collate

from core import enums, models
from core.mda.addresses import ascii_lower

from . import folders
from .accounts import Account, get_account
from .errors import (
    AnchorNotFoundError,
    CannotCalculateChangesError,
    InvalidArgumentsError,
    InvalidResultReferenceError,
    RequestTooLargeError,
    UnknownMethodError,
    UnsupportedFilterError,
    UnsupportedSortError,
)

logger = logging.getLogger(__name__)

# The most objects one Email/query returns, and the session's maxObjectsInGet.
MAX_OBJECTS = 500


def utc_date(value: datetime | None) -> str | None:
    """Format a datetime as an RFC 8620 UTCDate: UTC, "Z", no zero fraction."""
    if value is None:
        return None
    value = value.astimezone(dt_timezone.utc)
    text = value.strftime("%Y-%m-%dT%H:%M:%S")
    if value.microsecond:
        text += f".{value.microsecond:06d}".rstrip("0")
    return f"{text}Z"


def valid_ids(ids) -> list:
    """The ids that can name an object here (a UUID); no other id names one."""
    valid = []
    for value in ids:
        try:
            uuid.UUID(str(value))
        except ValueError:
            continue
        valid.append(value)
    return valid


UTC_DATE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?Z")


def parse_utc_date(value) -> datetime:
    """Parse an RFC 8620 UTCDate argument: a date-time in UTC, ending in "Z"."""
    if not isinstance(value, str) or not UTC_DATE.fullmatch(value):
        raise InvalidArgumentsError(f"Not a UTCDate: {value}")
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as e:
        raise InvalidArgumentsError(f"Not a UTCDate: {value}") from e


def _is_int(value) -> bool:
    """Whether a JSON value is an integer (JSON booleans are not)."""
    return isinstance(value, int) and not isinstance(value, bool)


@dataclass
class Window:
    """Which results a /query returns (RFC 8620 §5.5)."""

    position: int
    anchor: str | None
    anchor_offset: int
    limit: int | None

    @classmethod
    def from_args(cls, args: dict) -> "Window":
        """The window a /query's arguments ask for."""
        window = cls(
            args.get("position", 0),
            args.get("anchor"),
            args.get("anchorOffset", 0),
            args.get("limit"),
        )
        if not _is_int(window.position) or not _is_int(window.anchor_offset):
            raise InvalidArgumentsError("position and anchorOffset must be integers")
        if window.anchor is not None and not isinstance(window.anchor, str):
            raise InvalidArgumentsError("anchor must be an id")
        if window.limit is not None and (not _is_int(window.limit) or window.limit < 0):
            raise InvalidArgumentsError("limit must be a non-negative integer")
        return window

    def start(self, total, index) -> int:
        """The index of the first result.

        `total()` counts the results and `index(id)` finds one among them, or
        None: each is called only if this window needs it.
        """
        if self.anchor is not None:
            found = index(self.anchor)
            if found is None:
                raise AnchorNotFoundError(f"Not in the results: {self.anchor}")
            return max(found + self.anchor_offset, 0)
        # A negative position counts from the end of the results
        if self.position < 0:
            return max(total() + self.position, 0)
        return self.position


def calculate_total(args: dict) -> bool:
    """Whether a /query's result carries its total (RFC 8620 §5.5)."""
    value = args.get("calculateTotal", False)
    if not isinstance(value, bool):
        raise InvalidArgumentsError("calculateTotal must be a boolean")
    return value


def query_filter(args: dict) -> dict:
    """A /query's filter: an object, or none, which matches everything."""
    value = args.get("filter")
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise InvalidArgumentsError("filter must be an object")
    return value


# The collations a text sort can apply (RFC 4790); the first is the default
COLLATIONS = ("i;ascii-casemap", "i;octet")


def collate(text: str, collation: str) -> str:
    """A sort key for text: i;ascii-casemap folds A-Z, i;octet keeps every octet."""
    return ascii_lower(text) if collation == "i;ascii-casemap" else text


def parse_sort(sort, supported) -> list[tuple[str, bool, str]]:
    """A /query's sort (RFC 8620 §5.5) as (property, ascending, collation)."""
    if sort is None:
        return []
    if not isinstance(sort, list):
        raise InvalidArgumentsError("sort must be a list of comparators")
    comparators = []
    for comparator in sort:
        if not isinstance(comparator, dict) or not isinstance(
            comparator.get("property"), str
        ):
            raise InvalidArgumentsError("Each comparator needs a property")
        is_ascending = comparator.get("isAscending", True)
        if not isinstance(is_ascending, bool):
            raise InvalidArgumentsError("isAscending must be a boolean")
        if comparator["property"] not in supported:
            raise UnsupportedSortError(f"Cannot sort by {comparator['property']}")
        collation = comparator.get("collation", COLLATIONS[0])
        if collation not in COLLATIONS:
            raise UnsupportedSortError(f"Unsupported collation: {collation!r}")
        comparators.append((comparator["property"], is_ascending, collation))
    return comparators


def get_ids(args: dict, required: bool) -> list[str] | None:
    """A /get's ids, each once (RFC 8620 §5.1); null where the method allows it."""
    ids = args.get("ids")
    if ids is None:
        if required:
            raise InvalidArgumentsError("ids is required")
        return None
    if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
        raise InvalidArgumentsError("ids must be a list of ids")
    if len(ids) > MAX_OBJECTS:
        raise RequestTooLargeError(f"At most {MAX_OBJECTS} ids per call")
    return list(dict.fromkeys(ids))


def project(objects: list[dict], properties) -> list[dict]:
    """The objects with only the properties a /get asked for, and always "id"."""
    if properties is None:
        return objects
    return [
        {key: value for key, value in obj.items() if key in properties or key == "id"}
        for obj in objects
    ]


def get_properties(args: dict) -> list | None:
    """A /get's properties: null for every property, else a list of names."""
    properties = args.get("properties")
    if properties is not None and (
        not isinstance(properties, list)
        or not all(isinstance(name, str) for name in properties)
    ):
        raise InvalidArgumentsError("properties must be a list of names")
    return properties


class MethodRegistry:
    """Registry for JMAP method handlers."""

    _methods: dict[str, type["BaseMethod"]] = {}

    @classmethod
    def register(cls, method_name: str):
        """Decorator to register a method handler."""

        def decorator(handler_class: type["BaseMethod"]):
            cls._methods[method_name] = handler_class
            return handler_class

        return decorator

    @classmethod
    def get_handler(cls, method_name: str) -> type["BaseMethod"]:
        """Get a method handler by name."""
        handler = cls._methods.get(method_name)
        if not handler:
            raise UnknownMethodError(f"Unknown method: {method_name}")
        return handler


class JMAPContext:
    """Execution context for JMAP methods."""

    def __init__(self, user, created_ids: dict[str, str] | None = None):
        self.user = user
        # call id -> (response name, arguments) of the responses so far
        self.results_by_call_id: dict[str, tuple[str, dict]] = {}
        # creation id -> server id: the request's createdIds, then what this
        # request's /set methods created (RFC 8620 §3.3)
        self.created_ids: dict[str, str] = dict(created_ids or {})
        self.implicit_responses: list[list] = []
        self.current_call_id: str = ""


class BaseMethod:
    """Base class for JMAP method handlers."""

    def __init__(self, context: JMAPContext):
        self.context = context

    def execute(self, args: dict) -> dict:
        """Execute the method with the given arguments."""
        raise NotImplementedError

    def _get_state(self) -> str:
        """Get current state string (timestamp-based)."""
        return datetime.now(dt_timezone.utc).isoformat()

    def _can_empty_trash(self, account: Account) -> bool:
        """Whether the user may delete mail from the account's Trash and Spam."""
        return bool(
            account.mailbox.get_abilities(self.context.user).get(
                enums.MailboxAbilities.CAN_EMPTY_TRASH
            )
        )

    def _get_account(self, args: dict) -> Account:
        """The account accountId names: a mailbox the user can access."""
        account_id = args.get("accountId")
        if account_id is None:
            raise InvalidArgumentsError("Missing required argument: accountId")
        return get_account(self.context.user, account_id)


ARRAY_INDEX = re.compile(r"0|[1-9][0-9]*")


def _pointer_parts(path) -> list[str]:
    """The reference tokens of a JSON Pointer (RFC 6901)."""
    if not isinstance(path, str) or (path and not path.startswith("/")):
        raise InvalidResultReferenceError(f"Not a JSON Pointer: {path!r}")
    if not path:
        return []
    return [part.replace("~1", "/").replace("~0", "~") for part in path[1:].split("/")]


def _navigate(obj: Any, parts: list[str]) -> Any:
    """Follow a JSON Pointer's tokens, with the "*" wildcard of RFC 8620 §3.7."""
    current = obj
    for i, part in enumerate(parts):
        if part == "*" and isinstance(current, list):
            results = []
            for item in current:
                value = _navigate(item, parts[i + 1 :])
                # Arrays found by the rest of the pointer are concatenated
                if isinstance(value, list):
                    results.extend(value)
                else:
                    results.append(value)
            return results
        if isinstance(current, dict):
            if part not in current:
                raise InvalidResultReferenceError(f"Key not found: {part}")
            current = current[part]
        elif isinstance(current, list):
            if not ARRAY_INDEX.fullmatch(part) or int(part) >= len(current):
                raise InvalidResultReferenceError(f"Invalid list index: {part}")
            current = current[int(part)]
        else:
            raise InvalidResultReferenceError(f"Cannot navigate into {type(current)}")
    return current


def _resolve_reference(ref: Any, context: JMAPContext) -> Any:
    """Resolve a ResultReference (RFC 8620 §3.7) against the earlier responses."""
    if not isinstance(ref, dict) or not all(
        isinstance(ref.get(key), str) for key in ("resultOf", "name", "path")
    ):
        raise InvalidResultReferenceError(
            "A ResultReference needs resultOf, name and path"
        )
    call_id = ref["resultOf"]
    if call_id not in context.results_by_call_id:
        raise InvalidResultReferenceError(f"Unknown callId: {call_id}")
    name, result = context.results_by_call_id[call_id]
    if ref["name"] != name:
        raise InvalidResultReferenceError(
            f"The response to {call_id} is {name}, not {ref['name']}"
        )
    return _navigate(result, _pointer_parts(ref["path"]))


def resolve_args(args: dict, context: JMAPContext) -> dict:
    """Resolve all back-references ("#key" arguments) in method arguments."""
    if not isinstance(args, dict):
        raise InvalidArgumentsError("Method arguments must be an object")
    for key in args:
        # Which of the two applies would depend on the order of the keys
        if key.startswith("#") and key[1:] in args:
            raise InvalidArgumentsError(
                f"{key[1:]} is given both as a value and by reference"
            )
    resolved = {}
    for key, value in args.items():
        if key.startswith("#"):
            resolved[key[1:]] = _resolve_reference(value, context)
        else:
            resolved[key] = value
    return resolved


# ---------- Mailbox Methods ----------


@MethodRegistry.register("Mailbox/query")
class MailboxQuery(BaseMethod):
    """Query the account's Mailboxes: its folders and labels."""

    def execute(self, args: dict) -> dict:
        account = self._get_account(args)
        filter_obj = query_filter(args)
        window = Window.from_args(args)
        sort = parse_sort(args.get("sort"), ("sortOrder", "name"))
        calculate = calculate_total(args)

        mailboxes = folders.account_mailboxes(
            account, self._can_empty_trash(account), counted=False
        )
        for key, value in filter_obj.items():
            if key not in ("name", "role", "parentId", "hasAnyRole"):
                raise UnsupportedFilterError(f"Unsupported Mailbox filter: {key}")
            if not (
                isinstance(value, bool)
                if key == "hasAnyRole"
                else isinstance(value, str) or (value is None and key != "name")
            ):
                raise InvalidArgumentsError(f"Invalid {key} filter: {value!r}")
            if key == "name":
                mailboxes = [m for m in mailboxes if value.lower() in m["name"].lower()]
            elif key == "hasAnyRole":
                mailboxes = [m for m in mailboxes if (m["role"] is not None) == value]
            else:
                mailboxes = [m for m in mailboxes if m[key] == value]

        # The last comparator first: a stable sort keeps its order within ties
        for prop, is_ascending, collation in reversed(sort):
            mailboxes.sort(
                key=lambda m, prop=prop, collation=collation: (
                    collate(m[prop], collation) if prop == "name" else m[prop]
                ),
                reverse=not is_ascending,
            )

        ids = [m["id"] for m in mailboxes]
        start = window.start(
            lambda: len(ids),
            lambda anchor: ids.index(anchor) if anchor in ids else None,
        )
        end = None if window.limit is None else start + window.limit

        result = {
            "accountId": account.id,
            "queryState": self._get_state(),
            "canCalculateChanges": False,
            "position": start,
            "ids": ids[start:end],
        }
        if calculate:
            result["total"] = len(ids)
        return result


@MethodRegistry.register("Mailbox/get")
class MailboxGet(BaseMethod):
    """Get the account's Mailboxes by id."""

    def execute(self, args: dict) -> dict:
        account = self._get_account(args)
        ids = get_ids(args, required=False)
        properties = get_properties(args)

        counted = properties is None or bool(set(properties) & folders.COUNTS)
        mailboxes = project(
            folders.account_mailboxes(
                account, self._can_empty_trash(account), counted=counted, ids=ids
            ),
            properties,
        )

        found_ids = {m["id"] for m in mailboxes}
        return {
            "accountId": account.id,
            "state": self._get_state(),
            "list": mailboxes,
            "notFound": [mid for mid in (ids or []) if mid not in found_ids],
        }


# ---------- Email Methods ----------


@MethodRegistry.register("Email/query")
class EmailQuery(BaseMethod):
    """Query the account's emails with filters and sorting."""

    def execute(self, args: dict) -> dict:
        account = self._get_account(args)
        filter_q = self._filter_q(account, query_filter(args))
        keys = self._sort_keys(parse_sort(args.get("sort"), self.SORT_FIELDS))
        order_by = [expr.asc() if asc else expr.desc() for expr, asc in keys]
        collapse_threads = args.get("collapseThreads", False)
        if not isinstance(collapse_threads, bool):
            raise InvalidArgumentsError("collapseThreads must be a boolean")
        window = Window.from_args(args)
        calculate = calculate_total(args)
        limit = min(window.limit if window.limit is not None else 50, MAX_OBJECTS)

        messages = (
            folders.account_messages(account).filter(filter_q).order_by(*order_by)
        )

        # Collapse threads if requested: a thread's first match in the
        # requested sort stands for it
        if collapse_threads:
            first_in_thread = (
                messages.filter(thread_id=OuterRef("thread_id"))
                .order_by(*order_by)
                .values("id")[:1]
            )
            messages = messages.filter(id=Subquery(first_in_thread)).distinct()

        # Counted at most once, and only if the window or the client needs it
        total = cache(messages.count)
        start = window.start(total, lambda anchor: self._index(messages, keys, anchor))
        message_ids = messages.values_list("id", flat=True)[start : start + limit]

        result = {
            "accountId": account.id,
            "queryState": self._get_state(),
            "canCalculateChanges": False,
            "position": start,
            "limit": limit,
            "ids": [str(mid) for mid in message_ids],
        }
        if calculate:
            result["total"] = total()
        return result

    @staticmethod
    def _index(messages, keys: list, anchor: str) -> int | None:
        """Where an email is in the sorted results, counted in the database.

        The results before it are those with an earlier first sort key, or the
        same first key and an earlier second, and so on. PostgreSQL sorts NULL
        last when ascending and first when descending.
        """
        names = [f"jmap_sort_{i}" for i in range(len(keys))]
        keyed = messages.annotate(
            **{name: expr for name, (expr, _) in zip(names, keys, strict=True)}
        )
        # Unordered: a DISTINCT query may only order by what it selects
        rows = list(
            keyed.filter(id__in=valid_ids([anchor])).order_by().values(*names)[:1]
        )
        if not rows:
            return None
        before = Q(pk__in=[])
        tied = Q(pk__isnull=False)
        for name, (_, ascending) in zip(names, keys, strict=True):
            value = rows[0][name]
            is_null = Q(**{f"{name}__isnull": True})
            if value is None:
                earlier = Q(**{f"{name}__isnull": False}) if ascending else Q(pk__in=[])
                same = is_null
            else:
                earlier = Q(**{f"{name}__{'lt' if ascending else 'gt'}": value})
                if not ascending:
                    earlier |= is_null
                same = Q(**{name: value})
            before |= tied & earlier
            tied &= same
        return keyed.filter(before).count()

    def _filter_q(self, account: Account, filter_obj) -> Q:
        """A FilterOperator or FilterCondition (RFC 8620 §5.5) as a Q."""
        if not isinstance(filter_obj, dict):
            raise InvalidArgumentsError("A filter must be an object")
        nothing = Q(pk__in=[])
        # An empty Q() is dropped when combined, so it cannot stand for "all"
        everything = Q(pk__isnull=False)
        if "operator" in filter_obj:
            conditions = filter_obj.get("conditions")
            if not isinstance(conditions, list):
                raise InvalidArgumentsError(
                    "A FilterOperator needs a list of conditions"
                )
            conditions = [
                self._filter_q(account, condition) for condition in conditions
            ]
            operator = filter_obj["operator"]
            if operator == "AND":
                return reduce(and_, conditions, everything)
            if operator == "OR":
                return reduce(or_, conditions, nothing)
            if operator == "NOT":
                return ~reduce(or_, conditions, nothing)
            raise UnsupportedFilterError(f"Unknown filter operator: {operator}")

        query = everything
        for key, value in filter_obj.items():
            if key == "inMailbox":
                if not isinstance(value, str):
                    raise InvalidArgumentsError(f"inMailbox must be an id: {value!r}")
                query &= folders.mailbox_q(account, value) or nothing
            elif key == "after":
                query &= Q(created_at__gte=parse_utc_date(value))
            elif key == "before":
                query &= Q(created_at__lt=parse_utc_date(value))
            else:
                raise UnsupportedFilterError(f"Unsupported Email filter: {key}")
        return query

    SORT_FIELDS = {
        "receivedAt": "created_at",
        "sentAt": "sent_at",
        "size": "blob__size",
        "subject": "subject",
    }

    def _sort_keys(self, sort: list[tuple[str, bool, str]]) -> list:
        """(expression, ascending) pairs of a parsed sort; newest first by default."""
        keys = [
            (self._sort_expression(prop, collation), is_ascending)
            for prop, is_ascending, collation in sort
        ]
        # "id" keeps paging stable when sort keys tie (bulk imports share a
        # created_at)
        return [*(keys or [(F("created_at"), False)]), (F("id"), True)]

    def _sort_expression(self, prop: str, collation: str):
        """What a property sorts by: a subject by octets, A-Z folded if asked."""
        field = F(self.SORT_FIELDS[prop])
        if prop != "subject":
            return field
        if collation == "i;ascii-casemap":
            field = Func(
                field,
                Value(string.ascii_uppercase),
                Value(string.ascii_lowercase),
                function="TRANSLATE",
                output_field=CharField(),
            )
        # The "C" collation compares the UTF-8 octets
        return Collate(field, "C")


@MethodRegistry.register("Email/get")
class EmailGet(BaseMethod):
    """Get the account's emails by id."""

    def execute(self, args: dict) -> dict:
        account = self._get_account(args)
        ids = get_ids(args, required=True)
        properties = get_properties(args)

        messages = list(
            folders.account_messages(account)
            .filter(id__in=valid_ids(ids))
            .with_read_state(account.mailbox.id)
            .select_related("sender", "thread", "blob")
            .prefetch_related("recipients__contact")
        )

        # Starring lives on the account's ThreadAccess row and applies to the
        # whole thread.
        thread_ids = {message.thread_id for message in messages}
        accesses = {
            access.thread_id: access
            for access in models.ThreadAccess.objects.filter(
                mailbox=account.mailbox, thread_id__in=thread_ids
            )
        }
        labels = folders.labels_by_thread(account, thread_ids)

        result_list = project(
            [
                self._serialize_email(
                    message,
                    accesses.get(message.thread_id),
                    labels.get(message.thread_id, []),
                )
                for message in messages
            ],
            properties,
        )

        found_ids = {str(m.id) for m in messages}
        not_found = [mid for mid in ids if mid not in found_ids]

        return {
            "accountId": account.id,
            "state": self._get_state(),
            "list": result_list,
            "notFound": not_found,
        }

    def _serialize_email(
        self,
        message: models.Message,
        access: models.ThreadAccess | None,
        label_ids: list[str],
    ) -> dict:
        """Serialize a message to JMAP Email format."""
        keywords = {}
        if not getattr(message, "_is_unread", True):
            keywords["$seen"] = True
        if access and access.starred_at:
            keywords["$flagged"] = True
        if message.is_draft:
            keywords["$draft"] = True

        # Get recipients by type
        recipients_to = []
        recipients_cc = []
        recipients_bcc = []
        for recipient in message.recipients.all():
            addr = {"name": recipient.contact.name, "email": recipient.contact.email}
            if recipient.type == models.MessageRecipientTypeChoices.TO:
                recipients_to.append(addr)
            elif recipient.type == models.MessageRecipientTypeChoices.CC:
                recipients_cc.append(addr)
            elif recipient.type == models.MessageRecipientTypeChoices.BCC:
                recipients_bcc.append(addr)

        # Get preview from thread snippet or generate one
        preview = message.thread.snippet[:256] if message.thread.snippet else ""

        return {
            "id": str(message.id),
            "blobId": str(message.blob.id) if message.blob else None,
            "threadId": str(message.thread.id),
            "mailboxIds": dict.fromkeys(folders.folder_ids(message) + label_ids, True),
            "keywords": keywords,
            "size": message.blob.size if message.blob else 0,
            "receivedAt": utc_date(message.created_at),
            "sentAt": utc_date(message.sent_at),
            "from": (
                [{"name": message.sender.name, "email": message.sender.email}]
                if message.sender
                else []
            ),
            "to": recipients_to,
            "cc": recipients_cc,
            "bcc": recipients_bcc,
            "subject": message.subject,
            "preview": preview,
            "hasAttachment": message.has_attachments,
        }


# ---------- Thread Methods ----------


@MethodRegistry.register("Thread/get")
class ThreadGet(BaseMethod):
    """Get the account's threads by id."""

    def execute(self, args: dict) -> dict:
        account = self._get_account(args)
        ids = get_ids(args, required=True)
        properties = get_properties(args)
        threads = list(
            models.Thread.objects.filter(
                id__in=valid_ids(ids), accesses__mailbox=account.mailbox
            ).prefetch_related(
                Prefetch(
                    "messages",
                    queryset=models.Message.objects.order_by("created_at", "id").only(
                        "id", "thread_id"
                    ),
                    to_attr="ordered_messages",
                )
            )
        )

        result_list = project(
            [
                {
                    "id": str(thread.id),
                    "emailIds": [str(m.id) for m in thread.ordered_messages],
                }
                for thread in threads
            ],
            properties,
        )

        found_ids = {str(t.id) for t in threads}
        not_found = [tid for tid in ids if tid not in found_ids]

        return {
            "accountId": account.id,
            "state": self._get_state(),
            "list": result_list,
            "notFound": not_found,
        }


# ---------- Changes ----------


class ChangesMethod(BaseMethod):
    """
    /changes and /queryChanges, which Messages keeps no history to answer.

    RFC 8620 §5.2 and §5.6 let a server answer cannotCalculateChanges to any
    state; the client then syncs again from scratch.
    """

    def execute(self, args: dict) -> dict:
        self._get_account(args)
        raise CannotCalculateChangesError("No change history is kept")


for _name in (
    "Mailbox/changes",
    "Mailbox/queryChanges",
    "Thread/changes",
    "Email/changes",
    "Email/queryChanges",
    "Identity/changes",
):
    MethodRegistry.register(_name)(ChangesMethod)


# ---------- Identity Methods ----------


@MethodRegistry.register("Identity/get")
class IdentityGetMethod(BaseMethod):
    """Get the account's sending identity: its mailbox, if the user may send."""

    def execute(self, args: dict) -> dict:
        account = self._get_account(args)
        ids = get_ids(args, required=False)

        identities = []
        if account.can_send:
            contact = account.mailbox.contact
            identities.append(
                {
                    "id": account.id,
                    "name": (contact.name if contact else "") or "",
                    "email": account.address,
                    "replyTo": None,
                    "bcc": None,
                    "textSignature": "",
                    "htmlSignature": "",
                    "mayDelete": False,
                }
            )
        if ids is not None:
            identities = [i for i in identities if i["id"] in ids]

        found_ids = {i["id"] for i in identities}
        return {
            "accountId": account.id,
            "state": self._get_state(),
            "list": project(identities, get_properties(args)),
            "notFound": [iid for iid in (ids or []) if iid not in found_ids],
        }
