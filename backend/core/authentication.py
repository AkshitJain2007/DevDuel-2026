from django.conf import settings
from rest_framework.authentication import SessionAuthentication
from rest_framework.exceptions import PermissionDenied

from .models import Profile


def is_student(user):
    """Staff and unrelated Django accounts cannot become API actors."""
    if not (settings.DEMO_MODE and user and user.is_authenticated and user.is_active):
        return False
    if user.is_staff or user.is_superuser or user.username not in settings.DEMO_STUDENTS:
        return False
    try:
        return user.profile.is_demo
    except Profile.DoesNotExist:
        return False


class CsrfDenied(PermissionDenied):
    pass


class StudentSessionAuthentication(SessionAuthentication):
    def authenticate(self, request):
        # DRF's default SessionAuthentication skips CSRF for anonymous requests.
        try:
            self.enforce_csrf(request)
        except PermissionDenied:
            raise CsrfDenied() from None
        user = request._request.user
        if is_student(user):
            return user, None
        return None

    def authenticate_header(self, request):
        # Without a challenge DRF changes anonymous 401s to 403s.
        return "Session"
