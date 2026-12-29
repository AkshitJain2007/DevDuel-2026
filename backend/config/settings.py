import os
from pathlib import Path
from urllib.parse import urlsplit

import environ
from django.core.exceptions import ImproperlyConfigured
from django.http.request import split_domain_port

BASE_DIR = Path(__file__).resolve().parent.parent
env = environ.Env()
# A release explicitly sets DEBUG=false. Never fill gaps from a developer file.
if "DEBUG" not in os.environ or env.bool("DEBUG"):
    env.read_env(BASE_DIR / ".env", overwrite=False)

DEBUG = env.bool("DEBUG", default=False)
SECRET_KEY = env("SECRET_KEY")
HANDOVER_SECRET = env("HANDOVER_SECRET")
if not SECRET_KEY or not HANDOVER_SECRET or SECRET_KEY == HANDOVER_SECRET:
    raise ImproperlyConfigured("Set distinct non-empty SECRET_KEY and HANDOVER_SECRET.")
if not DEBUG and any(
    len(value.strip()) < 50 or len(set(value)) < 5 or value.startswith("django-insecure-")
    for value in (SECRET_KEY, HANDOVER_SECRET)
):
    raise ImproperlyConfigured("Use independently generated secrets of at least 50 characters.")


def _explicit_origin(origin):
    try:
        parsed = urlsplit(origin)
        domain, _ = split_domain_port(parsed.netloc)
        return (
            parsed.scheme in (("http", "https") if DEBUG else ("https",))
            and domain and not domain.startswith(".")
            and (parsed.port is None or parsed.port > 0)
            and origin == f"{parsed.scheme}://{parsed.netloc}"
        )
    except ValueError:
        return False


ALLOWED_HOSTS = env.list("ALLOWED_HOSTS")
CSRF_TRUSTED_ORIGINS = env.list("CSRF_TRUSTED_ORIGINS", default=[])
if not ALLOWED_HOSTS or any(
    not host or host.startswith(".") or split_domain_port(host) != (host.lower(), "")
    for host in ALLOWED_HOSTS
):
    raise ImproperlyConfigured("List explicit ALLOWED_HOSTS.")
if not all(_explicit_origin(origin) for origin in CSRF_TRUSTED_ORIGINS):
    raise ImproperlyConfigured("Use explicit trusted origins and HTTPS in production.")

DEMO_MODE = env.bool("DEMO_MODE", default=False)
# Keep passwords out of the public account metadata. Only seed_demo reads them.
DEMO_STUDENTS = {
    "requester_1": "Amber Kite",
    "requester_2": "Blue Finch",
    "runner_1": "Silver Fox",
    "runner_2": "Green Comet",
}

database = env.db("DATABASE_URL")
if database.get("ENGINE") != "django.db.backends.postgresql" or not database.get("NAME"):
    raise ImproperlyConfigured("DATABASE_URL must name a PostgreSQL database.")
database.setdefault("OPTIONS", {}).setdefault("connect_timeout", 5)
DATABASES = {"default": database}

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "rest_framework",
    "drf_spectacular",
    "drf_spectacular_sidecar",
    "core",
    "comms",
]
MIDDLEWARE = [
    "core.middleware.ApiResponseMiddleware",
    "django.middleware.security.SecurityMiddleware",
    *([] if DEBUG else ["whitenoise.middleware.WhiteNoiseMiddleware"]),
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]
ROOT_URLCONF = "config.urls"
WSGI_APPLICATION = "config.wsgi.application"
TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": f"django.contrib.auth.password_validation.{name}"}
    for name in (
        "UserAttributeSimilarityValidator",
        "MinimumLengthValidator",
        "CommonPasswordValidator",
        "NumericPasswordValidator",
    )
]
TIME_ZONE = "UTC"
USE_TZ = True
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
# Django's default request logs can contain URLs, submitted values and SQL diagnostics.
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {"safe": {"()": "config.logging.SafeRequestFormatter"}},
    "handlers": {"safe": {"class": "logging.StreamHandler", "formatter": "safe"}},
    "loggers": {
        name: {"handlers": ["safe"], "level": "WARNING", "propagate": False}
        for name in ("django.request", "django.server", "django.security", "django.db.backends")
    },
}
STATIC_URL = "/static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
# Fresh development and CI checkouts use Django's static file finders.
# Only production builds run collectstatic and have a hashed manifest.
if not DEBUG:
    STORAGES = {
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {"BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage"},
    }

SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = CSRF_COOKIE_SAMESITE = "Lax"
SESSION_COOKIE_SECURE = CSRF_COOKIE_SECURE = not DEBUG
SECURE_SSL_REDIRECT = not DEBUG
SECURE_HSTS_PRELOAD = not DEBUG and env.bool("HSTS_PRELOAD", default=False)
SECURE_HSTS_SECONDS = 0 if DEBUG else (31536000 if SECURE_HSTS_PRELOAD else 3600)
SECURE_HSTS_INCLUDE_SUBDOMAINS = not DEBUG
if env.bool("TRUST_PROXY_HTTPS", default=False):
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    # Render accepts redirects as healthy. A direct probe must actually query Postgres.
    SECURE_REDIRECT_EXEMPT = [r"^api/v1/health$"]

REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": ["core.authentication.StudentSessionAuthentication"],
    "DEFAULT_PERMISSION_CLASSES": ["rest_framework.permissions.IsAuthenticated"],
    "DEFAULT_PARSER_CLASSES": ["rest_framework.parsers.JSONParser"],
    "DEFAULT_RENDERER_CLASSES": ["rest_framework.renderers.JSONRenderer"],
    "URL_FORMAT_OVERRIDE": None,
    "EXCEPTION_HANDLER": "core.api.exception_handler",
    "DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema",
}
SPECTACULAR_SETTINGS = {
    "ENUM_NAME_OVERRIDES": {"ConsentEnum": [(True, True)]},
    "POSTPROCESSING_HOOKS": [
        "drf_spectacular.hooks.postprocess_schema_enums",
        "core.schema.contract_objects",
    ],
    "TITLE": "Pingo API",
    "VERSION": "1.0",
    "DESCRIPTION": (
        "Use same-origin cookies. GET /api/v1/auth/session first. Send its csrfToken "
        "in X-CSRFToken on every POST, including login. Replace it after login and "
        "logout. Swagger reads the current CSRF cookie automatically. "
        "Student sessions only. Use a UUID Idempotency-Key for each non-auth POST intent. "
        "Retry with the same key and JSON within 24 hours. Lists return up to 100 newest "
        "items. All timestamps are UTC. Examples use synthetic identifiers and values."
    ),
    "SERVE_INCLUDE_SCHEMA": False,
    "SWAGGER_UI_DIST": "SIDECAR",
    "SWAGGER_UI_FAVICON_HREF": "SIDECAR",
    # The default Swagger interceptor embeds a token at page load, stale after login.
    "SWAGGER_UI_SETTINGS": """
    {
      validatorUrl: null,
      requestInterceptor: request => {
        if (request.method === "POST" && new URL(request.url, location.href).origin === location.origin) {
          const token = document.cookie.split("; ").find(c => c.startsWith("csrftoken="));
          if (token) request.headers["X-CSRFToken"] = token.slice("csrftoken=".length);
        }
        return request;
      }
    }
    """,
}
