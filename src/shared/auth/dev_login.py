"""
Log in without GitHub, for development setups with dummy credentials.

`manage dev_login` prints a single-use link to the view below.
The view is only routed when `PRODUCTION` is off.
"""

from urllib.parse import urljoin

from django.conf import settings
from django.contrib.auth import login
from django.contrib.auth.models import User
from django.contrib.auth.tokens import PasswordResetTokenGenerator
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import redirect
from django.urls import reverse
from django.utils.encoding import force_bytes, force_str
from django.utils.http import urlsafe_base64_decode, urlsafe_base64_encode


class DevLoginTokenGenerator(PasswordResetTokenGenerator):
    # The token covers `last_login`, so logging in invalidates it.
    key_salt = "shared.auth.dev_login.DevLoginTokenGenerator"


token_generator = DevLoginTokenGenerator()


def dev_login_url(user: User) -> str:
    path = reverse(
        "dev_login",
        kwargs={
            "uidb64": urlsafe_base64_encode(force_bytes(user.pk)),
            "token": token_generator.make_token(user),
        },
    )
    return urljoin(str(settings.BASE_URL), path)


def dev_login(request: HttpRequest, uidb64: str, token: str) -> HttpResponse:
    if settings.PRODUCTION:
        raise Http404
    try:
        user = User.objects.get(pk=force_str(urlsafe_base64_decode(uidb64)))
    except ValueError, User.DoesNotExist:
        raise Http404
    if not user.is_active or not token_generator.check_token(user, token):
        raise Http404
    login(request, user, backend=settings.AUTHENTICATION_BACKENDS[0])
    return redirect("/")
