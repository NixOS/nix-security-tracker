from collections.abc import Callable
from typing import Any

import pytest
from rest_framework import status
from rest_framework.reverse import reverse
from rest_framework.test import APIClient

from shared.models.package import Package, PackageAttrpath


def search(client: APIClient, **params: Any) -> Any:
    return client.get(reverse("package-search"), params)


PY3 = "python3Packages.requests"
PY312 = "python312Packages.requests"


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("query", "expected_attributes"),
    [
        pytest.param(PY3, [PY3, PY312], id="exact-attribute"),
        pytest.param("reque", [PY312, PY3], id="prefix"),
        pytest.param("reqests", [PY312, PY3], id="typo"),
        pytest.param("requests", [PY312, PY3], id="package-name"),
    ],
)
def test_search_finds_package(
    anonymous_client: APIClient,
    make_package: Callable[..., Package],
    query: str,
    expected_attributes: list[str],
) -> None:
    pkg = make_package(
        name="requests",
        homepage="https://requests.readthedocs.io",
        description="HTTP library for Python",
        attrpath=PY3,
    )
    PackageAttrpath.objects.create(package=pkg, attrpath=PY312)
    make_package(name="curl", attrpath="curl", description="Transfer tool")

    response = search(anonymous_client, q=query)
    assert response.status_code == status.HTTP_200_OK
    details = {
        "homepage": "https://requests.readthedocs.io",
        "description": "HTTP library for Python",
    }
    assert response.data == {
        "packages": {attribute: details for attribute in expected_attributes},
        "attribute_package_groups": [
            {
                "package_id": pkg.pk,
                "name": "requests",
                **details,
                "attributes": expected_attributes,
            }
        ],
    }
    assert list(response.data["packages"]) == expected_attributes


@pytest.mark.django_db
def test_search_orders_by_best_match(
    anonymous_client: APIClient, make_package: Callable[..., Package]
) -> None:
    make_package(name="curlie", attrpath="curlie")
    exact = make_package(name="curl", attrpath="curl")
    response = search(anonymous_client, q="curl")
    assert response.data["attribute_package_groups"][0]["package_id"] == exact.pk


@pytest.mark.django_db
def test_search_respects_limit(
    anonymous_client: APIClient, make_package: Callable[..., Package]
) -> None:
    for i in range(3):
        make_package(name=f"libfoo{i}", attrpath=f"libfoo{i}")
    response = search(anonymous_client, q="libfoo", limit=2)
    assert len(response.data["attribute_package_groups"]) == 2


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("params", "expected_status"),
    [
        pytest.param({"q": "zzzzzz"}, status.HTTP_200_OK, id="no-match"),
        pytest.param(
            {"q": "foo'&|!():*%_\\"}, status.HTTP_200_OK, id="special-characters"
        ),
        pytest.param({}, status.HTTP_400_BAD_REQUEST, id="missing-q"),
        pytest.param({"q": "a"}, status.HTTP_400_BAD_REQUEST, id="q-too-short"),
        pytest.param(
            {"q": "ab", "limit": 0}, status.HTTP_400_BAD_REQUEST, id="limit-too-low"
        ),
        pytest.param(
            {"q": "ab", "limit": 51}, status.HTTP_400_BAD_REQUEST, id="limit-too-high"
        ),
    ],
)
def test_search_without_results(
    anonymous_client: APIClient,
    make_package: Callable[..., Package],
    params: dict[str, Any],
    expected_status: int,
) -> None:
    make_package(name="requests", attrpath="python3Packages.requests")
    response = search(anonymous_client, **params)
    assert response.status_code == expected_status
    if expected_status == status.HTTP_200_OK:
        assert response.data == {"packages": {}, "attribute_package_groups": []}
