"""OpenAPI response envelopes and examples for the implemented operations."""

from drf_spectacular.authentication import SessionScheme
from drf_spectacular.utils import OpenApiExample, OpenApiParameter, OpenApiResponse, inline_serializer
from rest_framework import serializers

from .serializers import ErrorSerializer, HealthSerializer, LocationSerializer, SessionSerializer


class StudentSessionScheme(SessionScheme):
    target_class = "core.authentication.StudentSessionAuthentication"


def contract_objects(result, **kwargs):
    """Describe strict JSON POST bodies (including {}) and the v1 list limit."""
    components = result["components"]["schemas"]
    for path, methods in result["paths"].items():
        if not path.startswith("/api/v1/"):
            continue
        body = methods.get("post", {}).get("requestBody")
        if body:
            body["required"] = True
            shape = body["content"]["application/json"]["schema"]
            if "$ref" in shape:
                shape = components[shape["$ref"].split("/")[-1]]
            shape["additionalProperties"] = False
    for component in components.values():
        data = component.get("properties", {}).get("data", {})
        if data.get("type") == "array":
            data["maxItems"] = 100
    return result


def envelope(name, key, serializer):
    return inline_serializer(name, fields={key: serializer, "serverTime": serializers.DateTimeField()})


ERROR = envelope("ErrorResponse", "error", ErrorSerializer())
HEALTH = envelope("HealthResponse", "data", HealthSerializer())
SESSION = envelope("SessionResponse", "data", SessionSerializer())
LOCATIONS = envelope("LocationsResponse", "data", LocationSerializer(many=True))

ERRORS = {
    400: ("INVALID", "Check the submitted fields."),
    401: ("LOGIN_REQUIRED", "Please sign in."),
    403: ("CSRF", "Refresh the session and try again."),
    429: ("LIMITED", "Too many attempts. Try again later."),
    503: ("UNAVAILABLE", "Service temporarily unavailable."),
}
CSRF = OpenApiParameter(
    "X-CSRFToken", str, OpenApiParameter.HEADER, required=True, default="automatic-in-swagger",
    description="Latest session csrfToken. In Swagger the browser cookie supplies this value.",
)
RETRY = OpenApiParameter(
    "Retry-After", int, OpenApiParameter.HEADER, response=[429],
    description="Wait this many seconds before retrying.",
)
EXAMPLE_TIME = "2026-12-28T12:00:00Z"
EXAMPLE_USER = {"id": "804aadaf-0eee-464b-89de-168ed6bd4097", "alias": "Amber Kite"}
ANONYMOUS = {"user": None, "csrfToken": "<fresh token>"}
SIGNED_IN = {"user": EXAMPLE_USER, "csrfToken": "<fresh token>"}

# One synthetic pickup shared by the request and response examples.
LOCATION = "a101a101-1234-4134-9123-000000000001"
RUN = {
    "id": "b202b202-1234-4134-9123-000000000002",
    "runner": {"id": "e505e505-1234-4134-9123-000000000005", "alias": "Silver Fox"},
    "locationId": LOCATION, "capacity": 2, "available": 2, "status": "OPEN",
    "expiresAt": "2026-12-28T12:10:00Z",
}
PENDING = {
    "id": "c303c303-1234-4134-9123-000000000003", "requester": EXAMPLE_USER,
    "locationId": LOCATION, "size": "SMALL", "status": "PENDING", "onHold": False,
    "runId": None, "runner": None, "holdUntil": None, "assignmentId": None,
    "expiresAt": "2026-12-28T12:30:00Z", "updatedAt": EXAMPLE_TIME,
}
ACCEPTED = PENDING | {
    "runId": RUN["id"], "runner": RUN["runner"], "status": "ACCEPTED",
    "assignmentId": "d404d404-1234-4134-9123-000000000004",
}
HELD = PENDING | {
    "runId": RUN["id"], "runner": RUN["runner"], "status": "HELD", "holdUntil": "2026-12-28T12:01:00Z",
}
ISSUANCE = {"code": "0" * 6, "expiresAt": "2026-12-28T12:05:00Z"}


def success(serializer, example, **alternatives):
    examples = [
        OpenApiExample(name, value={"data": value, "serverTime": EXAMPLE_TIME})
        for name, value in {"Success": example, **alternatives}.items()
    ]
    return OpenApiResponse(response=serializer, examples=examples)


def responses(serializer, example, *errors):
    result = {200: success(serializer, example)}
    for status in errors:
        code, message = ERRORS[status]
        result[status] = OpenApiResponse(
            response=ERROR, description=message,
            examples=[OpenApiExample(code, value={
                "error": {"code": code, "message": message, "fields": {}},
                "serverTime": EXAMPLE_TIME,
            }, status_codes=[str(status)])],
        )
    return result
