import os
import time
from collections.abc import Callable, Generator
from contextlib import AbstractContextManager, contextmanager
from typing import Any
from unittest.mock import _patch, patch

import pytest
from allauth.account.utils import get_login_redirect_url
from allauth.socialaccount.providers.github.provider import GitHubProvider
from allauth.socialaccount.providers.oauth2.views import OAuth2LoginView
from django.contrib.auth import login
from django.contrib.auth.models import User
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect
from django.urls import reverse
from playwright.sync_api import Page, Request, Response
from pytest_django.live_server_helper import LiveServer

pytest_plugins = ["shared.tests.conftest"]

# NOTE(@fricklerhandwerk): Allows mixing async `live_server` with sync `db` fixtures.
# There seems to be no better way to make that work.
os.environ["DJANGO_ALLOW_ASYNC_UNSAFE"] = "true"


@pytest.fixture
def mock_oauth_login(
    db: None,
) -> Callable[[User], _patch]:
    def wrapped(user: User) -> _patch:
        def mock_dispatch(
            self: OAuth2LoginView, request: HttpRequest, *args: Any, **kwargs: Any
        ) -> HttpResponse:
            login(
                request,
                user,
                backend="allauth.account.auth_backends.AuthenticationBackend",
            )
            return redirect(get_login_redirect_url(request))

        return patch.object(OAuth2LoginView, "dispatch", mock_dispatch)

    return wrapped


@pytest.fixture
def as_staff(
    logged_in_as: Callable[..., AbstractContextManager[Page]],
    staff: User,
) -> Generator[Page]:
    with logged_in_as(staff) as page:
        yield page


@pytest.fixture
def as_committer(
    logged_in_as: Callable[..., AbstractContextManager[Page]],
    committer: User,
) -> Generator[Page]:
    with logged_in_as(committer) as page:
        yield page


@pytest.fixture
def logged_in_as(
    live_server: LiveServer,
    mock_oauth_login: Callable[[User], _patch],
    page: Page,
) -> Callable[..., AbstractContextManager[Page]]:
    pending: set[Request] = set()

    def forget_previous_document(response: Response) -> None:
        request = response.request
        if request.is_navigation_request() and request.frame == page.main_frame:
            # A new document replaces the current one, whose requests end without an event.
            pending.clear()

    page.on("request", lambda request: pending.add(request))
    page.on("response", forget_previous_document)
    page.on("requestfinished", lambda request: pending.discard(request))
    page.on("requestfailed", lambda request: pending.discard(request))

    @contextmanager
    def wrapped(user: User) -> Generator[Page]:
        with mock_oauth_login(user):
            # NOTE(@fricklerhandwerk): Login URLs are "{provider.id}_login":
            # https://github.com/pennersr/django-allauth/blob/main/allauth/socialaccount/providers/oauth/urls.py#L11
            page.goto(live_server.url + reverse(f"{GitHubProvider.id}_login"))
            yield page
            # Optimistic updates let a test end while its request still runs on the live server.
            # Wait for it, or it races the database flush at teardown.
            deadline = time.monotonic() + 10
            while pending and time.monotonic() < deadline:
                page.wait_for_timeout(50)

    return wrapped
