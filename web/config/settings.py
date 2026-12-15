"""Django settings for the Campus Lost & Found project.

All secrets and runtime paths are loaded from environment variables (see
``.env.example``). The same settings module is reused by the web, bot and
worker services so every process talks to the identical SQLite database
through the Django ORM.
"""
import os
import sys
from pathlib import Path

from dotenv import load_dotenv

# BASE_DIR = web/ (contains manage.py); REPO_ROOT = repository root.
BASE_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = BASE_DIR.parent

load_dotenv(REPO_ROOT / ".env")


def env(key, default=""):
    return os.environ.get(key, default)


SECRET_KEY = env("DJANGO_SECRET_KEY", "dev-only-insecure-secret-key")
DEBUG = env("DJANGO_DEBUG", "False").lower() in ("1", "true", "yes")
ALLOWED_HOSTS = [
    host.strip()
    for host in env("DJANGO_ALLOWED_HOSTS", "localhost,127.0.0.1,web").split(",")
    if host.strip()
]
if "test" in sys.argv:  # Django test client requests arrive from server "testserver"
    ALLOWED_HOSTS.append("testserver")

# --- Public deployment (HTTPS reverse proxy) --------------------------------
# The web service is expected to run behind Caddy/nginx or the host's proxy.
# The proxy terminates TLS and forwards ``X-Forwarded-Proto: https``; without
# this header Django would build http:// absolute URLs behind an https site.
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")

# Full origins (scheme + host) that may submit CSRF-protected forms, e.g.
# DJANGO_CSRF_TRUSTED_ORIGINS=https://lostfound.example.com
CSRF_TRUSTED_ORIGINS = [
    origin.strip()
    for origin in env("DJANGO_CSRF_TRUSTED_ORIGINS").split(",")
    if origin.strip()
]

# Enable when the site is served over HTTPS. The proxy owns the HTTP→HTTPS
# redirect (a Django redirect would break the container health check), so
# only the cookie/HSTS hardening is toggled here.
HTTPS_ONLY = env("DJANGO_HTTPS", "False").lower() in ("1", "true", "yes")
if HTTPS_ONLY:
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    try:
        SECURE_HSTS_SECONDS = int(env("DJANGO_HSTS_SECONDS", "31536000"))
    except (TypeError, ValueError):
        SECURE_HSTS_SECONDS = 31536000
    SECURE_HSTS_INCLUDE_SUBDOMAINS = True
    SECURE_HSTS_PRELOAD = True

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    # Campus Lost & Found domain apps
    "catalog",
    "bot_app",
    "reports",
    "storage",
    "matching",
    # Office staff web interface (Milestone 5)
    "office",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    # Interface language for the office panel (uz/ru/en).
    "django.middleware.locale.LocaleMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                # LANGUAGES / LANGUAGE_CODE in templates (language dropdown)
                "django.template.context_processors.i18n",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"

# SQLite on a shared Docker volume; concurrency is handled by the PRAGMAs
# registered in config/db_hooks.py (WAL journal mode + busy_timeout).
SQLITE_PATH = env("SQLITE_PATH") or str(BASE_DIR / "data" / "db.sqlite3")
os.makedirs(Path(SQLITE_PATH).parent, exist_ok=True)

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": SQLITE_PATH,
        "OPTIONS": {
            "init_command": "PRAGMA journal_mode=WAL; PRAGMA busy_timeout=5000;",
            "transaction_mode": "IMMEDIATE",
            "timeout": 5,
        },
    }
}

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LANGUAGE_CODE = "uz"  # Uzbek is the default interface language
TIME_ZONE = env("DJANGO_TIMEZONE", "Asia/Tashkent")
USE_I18N = True
USE_TZ = True

# Office panel languages: Uzbek (default), Russian, English.
from django.utils.translation import gettext_lazy as _  # noqa: E402

LANGUAGES = [
    ("uz", _("Uzbek")),
    ("ru", _("Russian")),
    ("en", _("English")),
]
LANGUAGE_COOKIE_NAME = "office_language"
LOCALE_PATHS = [BASE_DIR / "locale"]

MEDIA_ROOT = env("MEDIA_ROOT") or str(BASE_DIR / "media")
MEDIA_URL = "/media/"
os.makedirs(MEDIA_ROOT, exist_ok=True)

STATIC_URL = "static/"
STATIC_ROOT = env("STATIC_ROOT") or str(BASE_DIR / "staticfiles")
STATICFILES_DIRS = [BASE_DIR / "static"]

# WhiteNoise serves static files (admin CSS/JS) straight from Django/gunicorn
# while DEBUG=False, so no reverse proxy is needed for the static mount.
STORAGES = {
    "default": {
        "BACKEND": "django.core.files.storage.FileSystemStorage",
    },
    "staticfiles": {
        "BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage",
    },
}

if "test" in sys.argv:
    # The manifest storage needs `collectstatic` first; tests render
    # templates without it.
    STORAGES["staticfiles"] = {
        "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage",
    }

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# Shared cache for the login brute-force counters. File-based so every
# gunicorn worker in the web container sees the same counts (the default
# per-process LocMemCache would let each worker grant its own quota).
# Tests get an isolated in-memory cache.
if "test" in sys.argv:
    CACHES = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}
else:
    CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.filebased.FileBasedCache",
            "LOCATION": env("CACHE_DIR") or str(Path(SQLITE_PATH).parent / "cache"),
        }
    }

# Auto-translate blank reference-data fields (Category/Color/Location) on save
# using an online translator. When disabled, staff fills translations by hand.
AUTO_TRANSLATE = env("AUTO_TRANSLATE", "True").lower() in ("1", "true", "yes")

# MyMemory contact email: raises the free daily quota from 5,000 to 50,000
# characters. Optional — when unset, translation runs anonymously.
MYMEMORY_EMAIL = env("MYMEMORY_EMAIL")

# Bot / office integration values (used by bot and worker services).
BOT_TOKEN = env("BOT_TOKEN")
OFFICE_GROUP_ID = env("OFFICE_GROUP_ID")
# Public @handle of the bot, linked from the public found-items page.
BOT_USERNAME = env("BOT_USERNAME", "lost_and_found_ttpu_bot").lstrip("@")

# Register connection hooks that enforce WAL mode / busy_timeout PRAGMAs
# on every new SQLite connection in every process (web, bot, worker).
import config.db_hooks  # noqa: E402,F401  (registration on import)
