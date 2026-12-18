from collections.abc import Callable

import pytest
from django.test import override_settings
from rest_framework.reverse import reverse
from rest_framework.test import APIClient

from shared.models.cve import Container
from shared.models.linkage import CVEDerivationClusterProposal, ProvenanceFlags
from shared.models.nix_evaluation import NixDerivation, NixMaintainer

REFERENCE_URL = "https://example.com/advisory"
REFERENCE_NAME = "Advisory"

LIST_URL = reverse("cvederivationclusterproposal-list")
SHARED_STATE_URL = reverse("cvederivationclusterproposal-bulk-shared-state")
PACKAGES_URL = reverse("cvederivationclusterproposal-bulk-packages")

# A filter that selects everything, since an unfiltered selection has no shared state.
EVERYTHING = "created_at_after=2000-01-01"


def shared_state(client: APIClient, query: str = EVERYTHING) -> dict:
    """The shared state reported for a selection."""
    response = client.get(f"{SHARED_STATE_URL}?{query}")
    assert response.status_code == 200
    return response.data


def package_statuses(state: dict) -> dict[str, str]:
    """The status of each shared package, by attribute."""
    return {
        attribute: entry["status"] for attribute, entry in state["packages"].items()
    }


def test_shared_state_of_unfiltered_selection_is_refused(
    make_cached_suggestion: Callable[..., CVEDerivationClusterProposal],
    anonymous_client: APIClient,
) -> None:
    make_cached_suggestion()
    response = anonymous_client.get(SHARED_STATE_URL)
    assert response.status_code == 400
    assert "requires at least one filter" in response.data["detail"]


def test_shared_state_of_a_single_suggestion(
    make_cached_suggestion: Callable[..., CVEDerivationClusterProposal],
    drv: NixDerivation,
    anonymous_client: APIClient,
) -> None:
    """A selection of one shares everything it holds."""
    make_cached_suggestion(comment="foo")
    state = shared_state(anonymous_client)
    assert state is not None
    assert state["comment"] == "foo"
    assert package_statuses(state) == {drv.attribute: "active"}


def test_shared_state_of_an_empty_selection(
    db: None,
    anonymous_client: APIClient,
) -> None:
    assert shared_state(anonymous_client) == {
        "status": None,
        "editable": True,
        "in_issue_draft": None,
        "comment": None,
        "packages": {},
        "package_groups": [],
        "maintainers": {},
        "url_references": {},
    }


@override_settings(API_BULK_MAX_AFFECTED=1)
def test_shared_state_of_a_selection_larger_than_the_bulk_cap(
    make_cached_suggestion: Callable[..., CVEDerivationClusterProposal],
    anonymous_client: APIClient,
) -> None:
    """Beyond what a bulk operation may affect, the shared state is refused."""
    for _ in range(2):
        make_cached_suggestion()
    response = anonymous_client.get(f"{SHARED_STATE_URL}?{EVERYTHING}")
    assert response.status_code == 400
    assert "more than the 1" in response.data["detail"]


@override_settings(API_BULK_MAX_AFFECTED=1)
def test_shared_state_of_a_selection_narrowed_down_to_the_bulk_cap(
    make_cached_suggestion: Callable[..., CVEDerivationClusterProposal],
    anonymous_client: APIClient,
) -> None:
    make_cached_suggestion()
    make_cached_suggestion(status=CVEDerivationClusterProposal.Status.ACCEPTED)
    assert shared_state(anonymous_client, "status=accepted")["status"] == (
        CVEDerivationClusterProposal.Status.ACCEPTED
    )


def test_shared_status_of_a_uniform_selection(
    make_cached_suggestion: Callable[..., CVEDerivationClusterProposal],
    anonymous_client: APIClient,
) -> None:
    for _ in range(2):
        make_cached_suggestion(status=CVEDerivationClusterProposal.Status.ACCEPTED)
    assert shared_state(anonymous_client)["status"] == (
        CVEDerivationClusterProposal.Status.ACCEPTED
    )


def test_shared_status_of_a_mixed_selection(
    make_cached_suggestion: Callable[..., CVEDerivationClusterProposal],
    anonymous_client: APIClient,
) -> None:
    make_cached_suggestion()
    make_cached_suggestion(status=CVEDerivationClusterProposal.Status.ACCEPTED)
    assert shared_state(anonymous_client)["status"] is None


def test_selection_is_editable_unless_it_holds_a_frozen_suggestion(
    make_cached_suggestion: Callable[..., CVEDerivationClusterProposal],
    frozen: dict,
    anonymous_client: APIClient,
) -> None:
    make_cached_suggestion()
    make_cached_suggestion(status=CVEDerivationClusterProposal.Status.ACCEPTED)
    assert shared_state(anonymous_client)["editable"] is True
    make_cached_suggestion(**frozen)
    assert shared_state(anonymous_client)["editable"] is False


def test_shared_issue_draft_membership(
    make_cached_suggestion: Callable[..., CVEDerivationClusterProposal],
    anonymous_client: APIClient,
) -> None:
    for _ in range(2):
        make_cached_suggestion(
            status=CVEDerivationClusterProposal.Status.ACCEPTED,
            in_issue_draft=True,
        )
    assert shared_state(anonymous_client)["in_issue_draft"] is True


def test_shared_issue_draft_membership_of_a_mixed_selection(
    make_cached_suggestion: Callable[..., CVEDerivationClusterProposal],
    anonymous_client: APIClient,
) -> None:
    make_cached_suggestion(
        status=CVEDerivationClusterProposal.Status.ACCEPTED, in_issue_draft=True
    )
    make_cached_suggestion(status=CVEDerivationClusterProposal.Status.ACCEPTED)
    assert shared_state(anonymous_client)["in_issue_draft"] is None


def test_shared_comment(
    make_cached_suggestion: Callable[..., CVEDerivationClusterProposal],
    anonymous_client: APIClient,
) -> None:
    for _ in range(2):
        make_cached_suggestion(comment="foo")
    assert shared_state(anonymous_client)["comment"] == "foo"


def test_shared_absence_of_comment(
    make_cached_suggestion: Callable[..., CVEDerivationClusterProposal],
    anonymous_client: APIClient,
) -> None:
    for _ in range(2):
        make_cached_suggestion()
    assert shared_state(anonymous_client)["comment"] == ""


def test_comment_of_a_selection_saying_different_things(
    make_cached_suggestion: Callable[..., CVEDerivationClusterProposal],
    anonymous_client: APIClient,
) -> None:
    make_cached_suggestion(comment="foo")
    make_cached_suggestion(comment="bar")
    assert shared_state(anonymous_client)["comment"] is None


def test_comment_of_a_selection_only_partly_commented(
    make_cached_suggestion: Callable[..., CVEDerivationClusterProposal],
    anonymous_client: APIClient,
) -> None:
    make_cached_suggestion(comment="foo")
    make_cached_suggestion()
    assert shared_state(anonymous_client)["comment"] is None


def test_shared_active_package(
    make_cached_suggestion: Callable[..., CVEDerivationClusterProposal],
    drv: NixDerivation,
    anonymous_client: APIClient,
) -> None:
    for _ in range(2):
        make_cached_suggestion()
    assert package_statuses(shared_state(anonymous_client)) == {drv.attribute: "active"}


def test_shared_ignored_package(
    make_cached_suggestion: Callable[..., CVEDerivationClusterProposal],
    drv: NixDerivation,
    anonymous_client: APIClient,
) -> None:
    for _ in range(2):
        make_cached_suggestion().ignore_packages([drv.attribute])
    assert package_statuses(shared_state(anonymous_client)) == {
        drv.attribute: "ignored"
    }


def test_package_groups_list_only_shared_attributes(
    make_cached_suggestion: Callable[..., CVEDerivationClusterProposal],
    make_container: Callable[..., Container],
    make_drv: Callable[..., NixDerivation],
    anonymous_client: APIClient,
) -> None:
    shared, other = (
        make_drv(pname="foo", attribute=a) for a in ["foo", "pkgsStatic.foo"]
    )
    make_cached_suggestion(
        container=make_container(cve_id="CVE-2025-1000"),
        drvs={drv: ProvenanceFlags.PACKAGE_NAME_MATCH for drv in [shared, other]},
    )
    make_cached_suggestion(
        container=make_container(cve_id="CVE-2025-1001"),
        drvs={shared: ProvenanceFlags.PACKAGE_NAME_MATCH},
    )
    groups = shared_state(anonymous_client)["package_groups"]
    assert [group["attributes"] for group in groups] == [["foo"]]
    assert groups[0]["name"] == "foo"


def test_package_in_different_states_is_not_shared(
    make_cached_suggestion: Callable[..., CVEDerivationClusterProposal],
    drv: NixDerivation,
    anonymous_client: APIClient,
) -> None:
    make_cached_suggestion()
    make_cached_suggestion().ignore_packages([drv.attribute])
    assert shared_state(anonymous_client)["packages"] == {}


def test_package_missing_from_a_suggestion_is_not_shared(
    make_cached_suggestion: Callable[..., CVEDerivationClusterProposal],
    make_drv: Callable[..., NixDerivation],
    anonymous_client: APIClient,
) -> None:
    make_cached_suggestion()
    make_cached_suggestion(
        drvs={make_drv(pname="other"): ProvenanceFlags.PACKAGE_NAME_MATCH}
    )
    assert shared_state(anonymous_client)["packages"] == {}


def test_package_missing_from_the_describing_suggestion_has_no_description(
    make_cached_suggestion: Callable[..., CVEDerivationClusterProposal],
) -> None:
    """
    The suggestion describing the shared packages may have changed since they were computed.
    A package it no longer holds is left without a description rather than failing.
    """
    make_cached_suggestion()
    shared_packages = {"missing": {"status": "active"}}
    groups = CVEDerivationClusterProposal.objects.all().shared_package_descriptions(
        shared_packages
    )
    assert groups == []
    assert shared_packages["missing"]["description"] is None


def test_shared_active_maintainer(
    make_cached_suggestion: Callable[..., CVEDerivationClusterProposal],
    maintainer: NixMaintainer,
    anonymous_client: APIClient,
) -> None:
    for _ in range(2):
        make_cached_suggestion()
    maintainers = shared_state(anonymous_client)["maintainers"]
    assert list(maintainers) == [str(maintainer.github_id)]
    assert maintainers[str(maintainer.github_id)]["status"] == "active"
    assert not maintainers[str(maintainer.github_id)]["orphan"]
    assert (
        maintainers[str(maintainer.github_id)]["maintainer"]["github_id"]
        == maintainer.github_id
    )


def test_shared_ignored_maintainer(
    make_cached_suggestion: Callable[..., CVEDerivationClusterProposal],
    maintainer: NixMaintainer,
    anonymous_client: APIClient,
) -> None:
    for _ in range(2):
        make_cached_suggestion().ignore_maintainer(maintainer.github_id)
    maintainers = shared_state(anonymous_client)["maintainers"]
    assert list(maintainers) == [str(maintainer.github_id)]
    assert maintainers[str(maintainer.github_id)]["status"] == "ignored"


def test_maintainer_in_different_states_is_not_shared(
    make_cached_suggestion: Callable[..., CVEDerivationClusterProposal],
    maintainer: NixMaintainer,
    anonymous_client: APIClient,
) -> None:
    make_cached_suggestion()
    make_cached_suggestion().ignore_maintainer(maintainer.github_id)
    assert shared_state(anonymous_client)["maintainers"] == {}


def test_orphan_maintainer_is_shared_as_orphan(
    make_cached_suggestion: Callable[..., CVEDerivationClusterProposal],
    drv: NixDerivation,
    maintainer: NixMaintainer,
    anonymous_client: APIClient,
) -> None:
    """
    A maintainer whose packages are all ignored is shared as an orphan, as it is on each suggestion.
    """
    for _ in range(2):
        make_cached_suggestion().ignore_packages([drv.attribute])
    maintainers = shared_state(anonymous_client)["maintainers"]
    assert list(maintainers) == [str(maintainer.github_id)]
    assert maintainers[str(maintainer.github_id)]["status"] == "active"
    assert maintainers[str(maintainer.github_id)]["orphan"]


def test_maintainer_orphan_in_one_suggestion_is_not_shared(
    make_cached_suggestion: Callable[..., CVEDerivationClusterProposal],
    drv: NixDerivation,
    maintainer: NixMaintainer,
    anonymous_client: APIClient,
) -> None:
    """
    Being an orphan is part of a maintainer's state, so a maintainer orphan in some suggestions only isn't shared.
    """
    make_cached_suggestion()
    make_cached_suggestion().ignore_packages([drv.attribute])
    assert shared_state(anonymous_client)["maintainers"] == {}


@pytest.fixture
def container_with_reference(
    make_container: Callable[..., Container],
) -> Container:
    return make_container(references=[(REFERENCE_NAME, REFERENCE_URL, [])])


def test_shared_active_reference(
    make_cached_suggestion: Callable[..., CVEDerivationClusterProposal],
    container_with_reference: Container,
    anonymous_client: APIClient,
) -> None:
    for _ in range(2):
        make_cached_suggestion(container=container_with_reference)
    references = shared_state(anonymous_client)["url_references"]
    assert list(references) == [REFERENCE_URL]
    assert references[REFERENCE_URL]["status"] == "active"
    assert references[REFERENCE_URL]["reference"]["url"] == REFERENCE_URL


def test_shared_ignored_reference(
    make_cached_suggestion: Callable[..., CVEDerivationClusterProposal],
    container_with_reference: Container,
    anonymous_client: APIClient,
) -> None:
    for _ in range(2):
        make_cached_suggestion(container=container_with_reference).ignore_reference(
            REFERENCE_URL
        )
    references = shared_state(anonymous_client)["url_references"]
    assert list(references) == [REFERENCE_URL]
    assert references[REFERENCE_URL]["status"] == "ignored"


def test_reference_in_different_states_is_not_shared(
    make_cached_suggestion: Callable[..., CVEDerivationClusterProposal],
    container_with_reference: Container,
    anonymous_client: APIClient,
) -> None:
    make_cached_suggestion(container=container_with_reference)
    make_cached_suggestion(container=container_with_reference).ignore_reference(
        REFERENCE_URL
    )
    assert shared_state(anonymous_client)["url_references"] == {}


def test_a_shared_reference_is_identified_by_its_url_alone(
    make_cached_suggestion: Callable[..., CVEDerivationClusterProposal],
    make_container: Callable[..., Container],
    anonymous_client: APIClient,
) -> None:
    """
    The same URL named differently across the selection is still shared.

    Names and tags are merged like the references of a single suggestion: the name is
    kept only if the suggestions agree on it, and tags are combined.
    """
    for index, (name, tags) in enumerate(
        [(REFERENCE_NAME, ["patch"]), ("Other name", ["vendor-advisory"])]
    ):
        make_cached_suggestion(
            container=make_container(
                cve_id=f"CVE-2025-100{index}",
                references=[(name, REFERENCE_URL, tags)],
            )
        )
    references = shared_state(anonymous_client)["url_references"]
    assert list(references) == [REFERENCE_URL]
    assert references[REFERENCE_URL]["status"] == "active"
    assert references[REFERENCE_URL]["reference"]["name"] == ""
    assert references[REFERENCE_URL]["reference"]["tags"] == [
        "patch",
        "vendor-advisory",
    ]


def test_a_shared_reference_keeps_the_name_the_suggestions_agree_on(
    make_cached_suggestion: Callable[..., CVEDerivationClusterProposal],
    make_container: Callable[..., Container],
    anonymous_client: APIClient,
) -> None:
    for index, name in enumerate([REFERENCE_NAME, "", REFERENCE_NAME]):
        make_cached_suggestion(
            container=make_container(
                cve_id=f"CVE-2025-100{index}",
                references=[(name, REFERENCE_URL, [])],
            )
        )
    references = shared_state(anonymous_client)["url_references"]
    assert references[REFERENCE_URL]["reference"]["name"] == REFERENCE_NAME


def test_a_shared_package_is_accepted_by_the_bulk_operation(
    make_cached_suggestion: Callable[..., CVEDerivationClusterProposal],
    drv: NixDerivation,
    staff_client: APIClient,
) -> None:
    suggestions = [make_cached_suggestion() for _ in range(2)]
    packages = package_statuses(shared_state(staff_client, "status=pending"))
    assert packages == {drv.attribute: "active"}

    response = staff_client.patch(
        f"{PACKAGES_URL}?status=pending",
        {"package_attributes": list(packages), "ignored": True},
        format="json",
    )
    assert response.status_code == 200
    assert response.data == {"affected": len(suggestions)}
