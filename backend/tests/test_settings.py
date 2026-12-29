import os
import runpy
import secrets
from unittest.mock import patch

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.test import SimpleTestCase


class SettingsTests(SimpleTestCase):
    """Load settings independently, without reading the developer's .env or touching a DB."""

    def load(self, **changes):
        env = {
            "SECRET_KEY": secrets.token_urlsafe(48),
            "HANDOVER_SECRET": secrets.token_urlsafe(48),
            "DATABASE_URL": "postgresql://db.example.invalid/pingo",
            "ALLOWED_HOSTS": "stage.example.invalid",
            "CSRF_TRUSTED_ORIGINS": "https://stage.example.invalid",
        }
        env.update(changes)
        with patch.dict(os.environ, env, clear=True), patch("environ.Env.read_env"):
            return runpy.run_path(str(settings.BASE_DIR / "config/settings.py"))

    def test_production_defaults(self):
        config = self.load()
        for key in ("DEBUG", "DEMO_MODE", "SECURE_HSTS_PRELOAD"):
            self.assertFalse(config[key])
        for key in ("SESSION_COOKIE_HTTPONLY", "SESSION_COOKIE_SECURE", "CSRF_COOKIE_SECURE",
                    "SECURE_SSL_REDIRECT"):
            self.assertTrue(config[key])
        self.assertNotIn("SECURE_PROXY_SSL_HEADER", config)
        self.assertNotIn("SECURE_REDIRECT_EXEMPT", config)

    def test_only_exact_readiness_path_exempt_behind_trusted_proxy(self):
        config = self.load(TRUST_PROXY_HTTPS="true")
        self.assertEqual(config["SECURE_PROXY_SSL_HEADER"], ("HTTP_X_FORWARDED_PROTO", "https"))
        self.assertEqual(config["SECURE_REDIRECT_EXEMPT"], ["^api/v1/health$"])

    def test_rejects_unsafe_or_missing_configuration(self):
        shared = secrets.token_urlsafe(48)
        for bad in (
            {"SECRET_KEY": ""}, {"HANDOVER_SECRET": ""},
            {"SECRET_KEY": "x" * 64}, {"HANDOVER_SECRET": "django-insecure-" + shared},
            {"SECRET_KEY": shared, "HANDOVER_SECRET": shared},
            {"DATABASE_URL": "sqlite://:memory:"}, {"ALLOWED_HOSTS": "*"},
            {"ALLOWED_HOSTS": ".example.invalid"}, {"ALLOWED_HOSTS": "stage.example.invalid:443"},
            {"CSRF_TRUSTED_ORIGINS": "https://*.invalid"},
            {"CSRF_TRUSTED_ORIGINS": "http://stage.example.invalid"},
            {"CSRF_TRUSTED_ORIGINS": "https://.example.invalid"},
            {"CSRF_TRUSTED_ORIGINS": "https://example.invalid/path"},
            {"CSRF_TRUSTED_ORIGINS": "https://example.invalid:99999"},
            {"CSRF_TRUSTED_ORIGINS": "https://"},
        ):
            with self.subTest(keys=list(bad)), self.assertRaises(ImproperlyConfigured):
                self.load(**bad)

    def test_explicit_production_never_reads_local_secrets(self):
        with patch.dict(os.environ, {"DEBUG": "false"}, clear=True), patch("environ.Env.read_env") as read:
            with self.assertRaises(ImproperlyConfigured):
                runpy.run_path(str(settings.BASE_DIR / "config/settings.py"))
            read.assert_not_called()
