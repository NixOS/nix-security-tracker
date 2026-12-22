from collections.abc import Callable

import pytest
from rest_framework import status
from rest_framework.reverse import reverse
from rest_framework.test import APIClient

from shared.models.nix_evaluation import NixDerivation
from shared.models.package import Package, PackageAttrpath
from shared.package_clustering import cluster_packages


@pytest.fixture
def make_clustered_package(
    make_drv: Callable[..., NixDerivation],
    make_package: Callable[..., Package],
) -> Callable[..., Package]:
    """
    Make a package with a derivation for each of these `attribute: pname` pairs, linked by clustering.
    """

    def wrapped(name: str, **attributes: str) -> Package:
        drvs = [
            make_drv(pname=pname, attribute=attribute)
            for attribute, pname in attributes.items()
        ]
        package = make_package(*drvs, name=name)
        cluster_packages(NixDerivation.objects.filter(pk__in=[drv.pk for drv in drvs]))
        return package

    return wrapped


def attrpaths(package: Package) -> set[str]:
    return set(
        PackageAttrpath.objects.filter(package=package).values_list(
            "attrpath", flat=True
        )
    )


def test_split_endpoint(
    committer_client: APIClient,
    make_clustered_package: Callable[..., Package],
) -> None:
    package = make_clustered_package("foo", foo="foo", bar="bar", baz="baz")

    response = committer_client.post(
        reverse("package-split"),
        {"package_id": package.pk, "attrpaths": ["foo"]},
        format="json",
    )

    assert response.status_code == status.HTTP_201_CREATED, response.data
    assert response.data["attrpaths"] == ["foo"]
    assert response.data["name"] == "foo"
    assert attrpaths(package) == {"bar", "baz"}


def test_split_endpoint_invalid(
    committer_client: APIClient,
    make_clustered_package: Callable[..., Package],
) -> None:
    package = make_clustered_package("foo", foo="foo", bar="bar")

    response = committer_client.post(
        reverse("package-split"),
        {"package_id": package.pk, "attrpaths": ["foo", "bar"]},
        format="json",
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert attrpaths(package) == {"foo", "bar"}


def test_merge_endpoint(
    committer_client: APIClient,
    make_clustered_package: Callable[..., Package],
) -> None:
    target_package = make_clustered_package("foo", foo="foo", bar="bar")
    source_package = make_clustered_package("baz", baz="baz", qux="qux")

    response = committer_client.post(
        reverse("package-merge"),
        {
            "source_package_id": source_package.pk,
            "target_package_id": target_package.pk,
        },
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK, response.data
    assert response.data["id"] == target_package.pk
    assert response.data["attrpaths"] == ["bar", "baz", "foo", "qux"]
    assert not Package.objects.filter(pk=source_package.pk).exists()


@pytest.mark.parametrize(
    "url_name, body",
    [
        pytest.param(
            "package-split", {"package_id": 0, "attrpaths": ["foo"]}, id="split"
        ),
        pytest.param(
            "package-merge",
            {"source_package_id": 0, "target_package_id": 0},
            id="merge",
        ),
    ],
)
def test_endpoint_missing_package(
    committer_client: APIClient, url_name: str, body: dict
) -> None:
    response = committer_client.post(reverse(url_name), body, format="json")

    assert response.status_code == status.HTTP_404_NOT_FOUND


@pytest.mark.parametrize("url_name", ["package-split", "package-merge"])
def test_endpoint_requires_edit_permission(
    client: APIClient,
    anonymous_client: APIClient,
    url_name: str,
) -> None:
    assert client.post(reverse(url_name), {}, format="json").status_code == (
        status.HTTP_403_FORBIDDEN
    )
    assert anonymous_client.post(reverse(url_name), {}, format="json").status_code in (
        status.HTTP_401_UNAUTHORIZED,
        status.HTTP_403_FORBIDDEN,
    )
