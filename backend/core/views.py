from django.contrib import auth
from django.db import DatabaseError, connection
from django.middleware.csrf import get_token, rotate_token
from drf_spectacular.utils import OpenApiExample, extend_schema
from rest_framework.permissions import AllowAny

from . import schema
from .access import public_user
from .api import ApiError, CoreView, ok, unavailable
from .authentication import is_student
from .serializers import LoginSerializer, LogoutSerializer
from .services import limit_login, location_summaries


def session_response(request):
    user = public_user(request.user) if request.user.is_authenticated else None
    return ok({"user": user, "csrfToken": get_token(request)})


class HealthView(CoreView):
    permission_classes = [AllowAny]
    authentication_classes = []

    @extend_schema(summary="Check database readiness",
                   responses=schema.responses(schema.HEALTH, {"ok": True}, 400, 503))
    def get(self, request):
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT 1")
                if cursor.fetchone() != (1,):
                    raise unavailable()
        except DatabaseError:
            raise unavailable() from None
        return ok({"ok": True})


class SessionView(CoreView):
    permission_classes = [AllowAny]

    @extend_schema(summary="Bootstrap CSRF or resume a student session",
                   responses=schema.responses(schema.SESSION, schema.ANONYMOUS, 400, 503))
    def get(self, request):
        return session_response(request)


class LoginView(CoreView):
    permission_classes = [AllowAny]

    @extend_schema(
        summary="Sign in with a seeded student account",
        parameters=[schema.CSRF, schema.RETRY],
        request=LoginSerializer,
        examples=[OpenApiExample("Student", request_only=True,
                                 value={"username": "requester_1", "password": "<demo password>"})],
        responses=schema.responses(schema.SESSION, schema.SIGNED_IN, 400, 401, 403, 429, 503),
    )
    def post(self, request):
        form = LoginSerializer(data=request.data)
        form.is_valid(raise_exception=True)
        limit_login(
            address=request.META.get("REMOTE_ADDR", ""),
            username=form.validated_data["username"],
        )
        user = auth.authenticate(request=request, **form.validated_data)
        if not is_student(user):
            raise ApiError("LOGIN_REQUIRED", "Invalid username or password.", 401)
        # Django rotates on anonymous login and account switch, but not same-user login.
        if request.user == user:
            request.session.cycle_key()
        auth.login(request, user)
        return session_response(request)


class LogoutView(CoreView):
    permission_classes = [AllowAny]

    @extend_schema(
        summary="Invalidate the session and return a fresh anonymous CSRF token",
        parameters=[schema.CSRF],
        request={"application/json": {"type": "object", "additionalProperties": False, "example": {}}},
        responses=schema.responses(schema.SESSION, schema.ANONYMOUS, 400, 403, 503),
    )
    def post(self, request):
        form = LogoutSerializer(data=request.data)
        form.is_valid(raise_exception=True)
        auth.logout(request)
        rotate_token(request)
        return session_response(request)


class LocationsView(CoreView):
    @extend_schema(
        summary="List enabled pickup locations and currently available capacity",
        responses=schema.responses(schema.LOCATIONS, [
            {"id": "a101a101-1234-4134-9123-000000000001", "name": "Main Gate",
             "openRuns": 0, "openSlots": 0},
        ], 400, 401, 503),
    )
    def get(self, request):
        return ok(location_summaries())
