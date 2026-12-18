"""Just enough Django settings to apply the migrations without the application."""

import dj_database_url

SECRET_KEY = "unused"
DATABASES = {"default": dj_database_url.config()}
USE_TZ = True
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# The applications that have migrations, and those their migrations need.
# One missing here only makes its migrations run when the dump is restored.
INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.postgres",
    "allauth",
    "allauth.account",
    "allauth.socialaccount",
    "pgpubsub",
    "pgtrigger",
    "pghistory",
    "knox",
    "shared",
    "webview",
]

# allauth refuses to start without it.
MIDDLEWARE = ["allauth.account.middleware.AccountMiddleware"]
