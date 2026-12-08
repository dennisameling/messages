"""JMAP error types as per RFC 8620."""


class JMAPError(Exception):
    """Base JMAP error."""

    error_type: str = "serverFail"

    def __init__(self, description: str = ""):
        self.description = description
        super().__init__(description)

    def to_response(self, call_id: str) -> list:
        """Convert to JMAP error response tuple."""
        return [
            "error",
            {"type": self.error_type, "description": self.description},
            call_id,
        ]

    def to_set_error(self) -> dict:
        """Convert to a SetError for one object of a /set method."""
        return {"type": self.error_type, "description": self.description}


class UnknownMethodError(JMAPError):
    """The method name is not recognized."""

    error_type = "unknownMethod"


class InvalidArgumentsError(JMAPError):
    """One or more arguments are of the wrong type or invalid."""

    error_type = "invalidArguments"


class InvalidResultReferenceError(JMAPError):
    """A result reference could not be resolved."""

    error_type = "invalidResultReference"


class AccountNotFoundError(JMAPError):
    """The accountId does not correspond to a valid account."""

    error_type = "accountNotFound"


class ForbiddenError(JMAPError):
    """The action is forbidden for the authenticated user."""

    error_type = "forbidden"


class NotFoundError(JMAPError):
    """The object to update or destroy does not exist."""

    error_type = "notFound"


class ServerFailError(JMAPError):
    """An unexpected server error occurred."""

    error_type = "serverFail"


class UnsupportedFilterError(JMAPError):
    """The filter is not one the server can process."""

    error_type = "unsupportedFilter"


class UnsupportedSortError(JMAPError):
    """The sort names a property or collation the server cannot sort by."""

    error_type = "unsupportedSort"


class AnchorNotFoundError(JMAPError):
    """The query's anchor is not in its results (RFC 8620 §5.5)."""

    error_type = "anchorNotFound"


class InvalidPropertiesError(JMAPError):
    """A record to create or update has an invalid or forbidden property."""

    error_type = "invalidProperties"


class CannotCalculateChangesError(JMAPError):
    """The server cannot calculate the changes since the given state."""

    error_type = "cannotCalculateChanges"


class RateLimitError(JMAPError):
    """Too many submissions were created recently (RFC 8620 §5.3)."""

    error_type = "rateLimit"


class RequestTooLargeError(JMAPError):
    """The request asks for more objects than the server allows (RFC 8620 §5.1)."""

    error_type = "requestTooLarge"


class NoRecipientsError(JMAPError):
    """The email to submit has no recipients (RFC 8621 §7.5)."""

    error_type = "noRecipients"
