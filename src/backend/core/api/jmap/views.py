"""JMAP API views."""

import logging

from django.conf import settings
from django.db import transaction
from django.http import Http404, HttpResponse
from django.utils.http import content_disposition_header

from drf_spectacular.utils import extend_schema
from rest_framework.parsers import JSONParser
from rest_framework.response import Response
from rest_framework.views import APIView

# Registers Email/set and EmailSubmission/set
import core.api.jmap.sets  # noqa: F401  # pylint: disable=unused-import
from core.api.permissions import IsAuthenticated

from . import folders
from .accounts import (
    MAIL,
    SUBMISSION,
    get_account,
    primary_accounts,
    session_state,
    user_accounts,
)
from .errors import AccountNotFoundError, JMAPError
from .methods import MAX_OBJECTS, JMAPContext, MethodRegistry, resolve_args

logger = logging.getLogger(__name__)

# The largest request body the API endpoint accepts, in octets
MAX_SIZE_REQUEST = 10_000_000

# JMAP capabilities we support. The mail and submission capabilities carry their
# properties per account (RFC 8621 §1.3, §7), so the session lists them empty.
JMAP_CAPABILITIES = {
    "urn:ietf:params:jmap:core": {
        "maxSizeUpload": 50000000,
        "maxConcurrentUpload": 4,
        "maxSizeRequest": MAX_SIZE_REQUEST,
        "maxConcurrentRequests": 4,
        "maxCallsInRequest": 16,
        "maxObjectsInGet": MAX_OBJECTS,
        "maxObjectsInSet": MAX_OBJECTS,
        "collationAlgorithms": ["i;ascii-casemap", "i;octet"],
    },
    MAIL: {},
    SUBMISSION: {},
}


def _is_invocation(call) -> bool:
    """Whether a method call is an Invocation: [name, arguments, call id]."""
    return (
        isinstance(call, list)
        and len(call) == 3
        and isinstance(call[0], str)
        and isinstance(call[1], dict)
        and isinstance(call[2], str)
    )


def _is_id_map(value) -> bool:
    """Whether a createdIds argument maps creation ids to ids, all strings."""
    return isinstance(value, dict) and all(
        isinstance(key, str) and isinstance(item, str) for key, item in value.items()
    )


class JMAPSessionView(APIView):
    """
    JMAP Session Resource.

    GET request returns the session object with capabilities, accounts, and URLs.
    """

    permission_classes = [IsAuthenticated]

    @extend_schema(exclude=True)
    def get(self, request):
        """Return the JMAP session object: an account per accessible mailbox."""
        user = request.user
        accounts = user_accounts(user)

        # Build the base URL for API endpoints
        base_url = request.build_absolute_uri(f"/api/{settings.API_VERSION}/jmap/")

        session = {
            "capabilities": JMAP_CAPABILITIES,
            "accounts": {account.id: account.to_session(user) for account in accounts},
            "primaryAccounts": primary_accounts(user, accounts),
            "username": user.email or str(user.id),
            "apiUrl": base_url,
            "downloadUrl": (
                f"{base_url}download/{{accountId}}/{{blobId}}/{{name}}?accept={{type}}"
            ),
            "uploadUrl": f"{base_url}upload/{{accountId}}/",
            "eventSourceUrl": f"{base_url}eventsource/?types={{types}}&closeafter={{closeafter}}&ping={{ping}}",
            "state": session_state(accounts),
        }

        return Response(session)


class JMAPDownloadView(APIView):
    """
    JMAP blob download (RFC 8620 §6.2).

    Serves a message's raw RFC 5322 source, by the blobId Email/get reports.
    """

    permission_classes = [IsAuthenticated]

    @extend_schema(exclude=True)
    def get(self, request, account_id, blob_id, name):
        """Return the blob's bytes as the type the client asked for."""
        try:
            account = get_account(request.user, account_id)
        except AccountNotFoundError as e:
            raise Http404 from e
        message = (
            folders.account_messages(account)
            .filter(blob_id=blob_id)
            .select_related("blob")
            .first()
        )
        if message is None:
            raise Http404
        return HttpResponse(
            message.blob.get_content(),
            content_type=request.GET.get("accept") or "application/octet-stream",
            headers={
                "Content-Disposition": content_disposition_header(True, name),
                "Cache-Control": "private, immutable, max-age=31536000",
            },
        )


class JMAPAPIView(APIView):
    """
    JMAP API endpoint for method calls.

    POST request accepts JSON body with method calls and returns responses.
    """

    permission_classes = [IsAuthenticated]
    parser_classes = [JSONParser]

    @extend_schema(exclude=True)
    def post(self, request):
        """Process JMAP method calls."""
        try:
            length = int(request.META.get("CONTENT_LENGTH") or 0)
        except ValueError:
            length = 0
        if length > MAX_SIZE_REQUEST:
            return Response(
                {"type": "urn:ietf:params:jmap:error:limit", "limit": "maxSizeRequest"},
                status=400,
            )
        data = request.data
        not_request = Response(
            {"type": "urn:ietf:params:jmap:error:notRequest"}, status=400
        )

        # A Request (RFC 8620 §3.3): "using" and "methodCalls" are required,
        # each call is [name, arguments, call id]
        if not isinstance(data, dict):
            return not_request
        using = data.get("using")
        method_calls = data.get("methodCalls")
        created_ids = data.get("createdIds")
        if (
            not isinstance(using, list)
            or not all(isinstance(capability, str) for capability in using)
            or not isinstance(method_calls, list)
            or not all(_is_invocation(call) for call in method_calls)
            or not (created_ids is None or _is_id_map(created_ids))
        ):
            return not_request

        # Validate capabilities
        for capability in using:
            if capability not in JMAP_CAPABILITIES:
                return Response(
                    {
                        "type": "urn:ietf:params:jmap:error:unknownCapability",
                        "unknownCapabilities": [capability],
                    },
                    status=400,
                )

        max_calls = JMAP_CAPABILITIES["urn:ietf:params:jmap:core"]["maxCallsInRequest"]
        if len(method_calls) > max_calls:
            return Response(
                {
                    "type": "urn:ietf:params:jmap:error:limit",
                    "limit": "maxCallsInRequest",
                },
                status=400,
            )

        # Process method calls
        method_responses = []
        context = JMAPContext(request.user, created_ids)

        for method_name, args, call_id in method_calls:
            # A method rolled back created nothing: forget the ids it recorded
            created_before = dict(context.created_ids)
            try:
                # Resolve back-references in arguments
                resolved_args = resolve_args(args, context)

                # Set current call_id for implicit responses
                context.current_call_id = call_id
                context.implicit_responses = []

                handler = MethodRegistry.get_handler(method_name)(context)
                # A method that fails unexpectedly leaves nothing behind
                with transaction.atomic():
                    result = handler.execute(resolved_args)

                # Store result for back-references
                context.results_by_call_id[call_id] = (method_name, result)

                method_responses.append([method_name, result, call_id])

                # Append any implicit responses (e.g. from onSuccessUpdateEmail)
                for implicit in context.implicit_responses:
                    method_responses.append(implicit)

            except JMAPError as e:
                context.created_ids = created_before
                method_responses.append(e.to_response(call_id))
            except Exception:  # pylint: disable=broad-exception-caught
                context.created_ids = created_before
                # Log unexpected errors, but don't expose their details
                logger.exception("Unexpected error in JMAP method %s", method_name)
                method_responses.append(
                    [
                        "error",
                        {"type": "serverFail"},
                        call_id,
                    ]
                )

        response = {
            "methodResponses": method_responses,
            "sessionState": session_state(user_accounts(request.user)),
        }
        if created_ids is not None:
            response["createdIds"] = context.created_ids

        return Response(response)
