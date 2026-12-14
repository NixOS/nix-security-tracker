from io import StringIO
from urllib.parse import urlparse

import pytest
from allauth.socialaccount.models import SocialAccount
from django.conf import settings
from django.contrib.auth.models import User
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import Client, override_settings


def dev_login(*args: str) -> str:
    out = StringIO()
    call_command("dev_login", *args, stdout=out)
    return urlparse(out.getvalue().strip()).path


def test_link_logs_in_once(db: None, client: Client) -> None:
    path = dev_login("alice")

    response = client.get(path)
    assert response.status_code == 302
    assert response.url == "/"
    assert client.session["_auth_user_id"] == str(User.objects.get(username="alice").pk)

    assert Client().get(path).status_code == 404


def test_rejects_bad_tokens(db: None, client: Client) -> None:
    path = dev_login("alice")
    assert client.get(path[:-2] + "x/").status_code == 404
    assert client.get("/dev/login/Zm9v/abc/").status_code == 404


def test_rejects_inactive_users(db: None, client: Client) -> None:
    path = dev_login("alice")
    User.objects.filter(username="alice").update(is_active=False)
    assert client.get(path).status_code == 404
    with pytest.raises(CommandError):
        dev_login("alice")


def test_sets_up_user(db: None) -> None:
    dev_login("alice", "--security-team", "--committer", "--superuser")
    user = User.objects.get(username="alice")
    assert set(user.groups.values_list("name", flat=True)) == {
        settings.DB_SECURITY_TEAM,
        settings.DB_COMMITTERS_TEAM,
    }
    assert user.is_staff and user.is_superuser
    social = SocialAccount.objects.get(user=user, provider="github")
    assert int(social.uid) < 0

    # Running it again keeps what was set up, and can change the GitHub ID.
    dev_login("alice", "--github-id", "42")
    user.refresh_from_db()
    assert user.groups.count() == 2
    assert user.is_superuser
    social.refresh_from_db()
    assert social.uid == "42"


def test_refused_in_production(db: None, client: Client) -> None:
    path = dev_login("alice")
    with override_settings(PRODUCTION=True):
        with pytest.raises(CommandError):
            dev_login("bob")
        assert client.get(path).status_code == 404
    assert not User.objects.filter(username="bob").exists()
