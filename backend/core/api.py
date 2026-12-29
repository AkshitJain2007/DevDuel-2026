"""Shared v1 response helpers. Only explicit, client-safe messages reach the wire."""

from functools import wraps

from django.conf import settings
from django.db import InterfaceError, OperationalError
from django.http import Http404
from django.utils import timezone
from rest_framework import exceptions
from rest_framework.parsers import JSONParser
from rest_framework.response import Response
from rest_framework.utils import json
from rest_framework.views import APIView, exception_handler as drf_exception_handler

from .authentication import CsrfDenied


def _time():
    return timezone.now().isoformat().replace("+00:00", "Z")


def ok(data, status=200):
    return Response({"data": data, "serverTime": _time()}, status=status)


def error_body(code, message, fields=None):
    return {
        "error": {"code": code, "message": message, "fields": fields or {}},
        "serverTime": _time(),
    }


class ApiError(exceptions.APIException):
    def __init__(self, code, message, status, fields=None):
        super().__init__(message, code)
        self.code = code
        self.status_code = status
        self.fields = fields


def unavailable():
    return ApiError("UNAVAILABLE", "Service temporarily unavailable.", 503)


def _unique_fields(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError
    return data


class StrictJSONParser(JSONParser):
    """Reject ambiguous objects before validation and replay fingerprinting."""

    def parse(self, stream, media_type=None, parser_context=None):
        limit = settings.DATA_UPLOAD_MAX_MEMORY_SIZE
        raw = stream.read(limit + 1) if limit is not None else stream.read()
        if limit is not None and len(raw) > limit:
            raise exceptions.ParseError()
        try:
            return json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_fields)
        except (ValueError, RecursionError):
            raise exceptions.ParseError() from None


class CoreView(APIView):
    parser_classes = [StrictJSONParser]
    accepts_query = False

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if request.query_params and not (self.accepts_query and request.method in ("GET", "HEAD")):
            raise ApiError("INVALID", "Unexpected query parameters.", 400)
        # DRF otherwise converts a missing request body into an empty dict.
        if request.method == "POST" and hasattr(self, "post") and request.stream is None:
            raise ApiError("INVALID", "Expected a JSON object.", 400)


def exception_handler(exc, context):
    if isinstance(exc, (OperationalError, InterfaceError)):
        exc = unavailable()
    response = drf_exception_handler(exc, context)
    if response is None:
        return None  # Preserve Django's exception handling for unexpected failures.
    if isinstance(exc, ApiError):
        body = error_body(exc.code, str(exc.detail), exc.fields)
    elif isinstance(exc, CsrfDenied):
        body = error_body("CSRF", "Refresh the session and try again.")
    elif isinstance(exc, exceptions.Throttled):
        body = error_body("LIMITED", "Too many attempts. Try again later.")
        if exc.wait == 0:  # Replaying a recorded denial after its block elapsed.
            response["Retry-After"] = "0"
    elif isinstance(exc, (Http404, exceptions.NotFound)):
        body = error_body("NOT_FOUND", "Resource not found.")
    elif response.status_code == 401:
        body = error_body("LOGIN_REQUIRED", "Please sign in.")
    elif response.status_code == 403:
        body = error_body("FORBIDDEN", "Access denied.")
    elif isinstance(exc, exceptions.ValidationError):
        errors = exc.detail if isinstance(exc.detail, dict) else {"nonFieldErrors": exc.detail}
        fields = {
            key: str(value[0] if isinstance(value, list) else value)
            for key, value in errors.items()
        }
        body = error_body("INVALID", "Check the submitted fields.", fields)
    else:
        if isinstance(exc, exceptions.UnsupportedMediaType):
            response.status_code = 400
        body = error_body("INVALID", "Invalid request.")
    response.data = body
    return response


def mutation(scope: str, *, status: int | None = None):
    """Guard a DRF POST handler returning a resource UUID. See TEAMMATE_HANDOFF.md."""
    from .mutations import execute

    if status is None:
        status = 201 if scope == "chat" else 200

    def decorate(handler):
        @wraps(handler)
        def dispatch(view=None, request=None, **kwargs):
            if view is None or request is None:
                raise unavailable()
            return execute(view, handler, request, kwargs, scope, status)

        return dispatch

    return decorate
