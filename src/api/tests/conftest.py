from collections.abc import Callable

import pytest
from django.contrib.auth.models import User
from rest_framework.test import APIClient
from rest_framework.views import APIView

from api.packages.views import PackageSearchView
from api.suggestions.views import SuggestionViewSet
from shared.models.linkage import CVEDerivationClusterProposal

pytest_plugins = ["shared.tests.conftest"]


@pytest.fixture(autouse=True)
def disable_api_throttling(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(APIView, "throttle_classes", [])
    monkeypatch.setattr(SuggestionViewSet, "bulk_throttle_classes", [])
    monkeypatch.setattr(PackageSearchView, "throttle_classes", [])


@pytest.fixture
def client(user: User, make_client: Callable[..., APIClient]) -> APIClient:
    return make_client(user)


@pytest.fixture
def staff_client(staff: User, make_client: Callable[..., APIClient]) -> APIClient:
    return make_client(staff)


@pytest.fixture
def committer_client(
    committer: User, make_client: Callable[..., APIClient]
) -> APIClient:
    return make_client(committer)


@pytest.fixture
def anonymous_client() -> APIClient:
    return APIClient()


@pytest.fixture
def make_client() -> Callable[..., APIClient]:
    def wrapped(user: User, authenticated: bool = True) -> APIClient:
        c = APIClient()
        if authenticated:
            c.force_login(user)
        return c

    return wrapped


@pytest.fixture(
    params=[
        {
            "status": CVEDerivationClusterProposal.Status.REJECTED,
            "rejection_reason": CVEDerivationClusterProposal.RejectionReason.NOT_IN_NIXPKGS,
        },
        {"status": CVEDerivationClusterProposal.Status.PUBLISHED},
    ],
    ids=["rejected", "published"],
)
def frozen(request: pytest.FixtureRequest) -> dict:
    """
    How to make a suggestion that no longer accepts changes to its references, packages and maintainers.
    """
    return request.param
