from collections.abc import Callable
from urllib.parse import urlencode

import pytest
from django.contrib.auth.models import User
from playwright.sync_api import Page, Request, expect
from pytest_django.live_server_helper import LiveServer

from shared.models.cve import Container
from shared.models.linkage import CVEDerivationClusterProposal, ProvenanceFlags
from shared.models.nix_evaluation import NixDerivation, NixMaintainer

from .routes import SUGGESTION_LIST


@pytest.fixture
def pending_suggestions(
    make_container: Callable[..., Container],
    make_cached_suggestion: Callable[..., CVEDerivationClusterProposal],
) -> list[CVEDerivationClusterProposal]:
    return [
        make_cached_suggestion(container=make_container(cve_id=f"CVE-2026-40{i}"))
        for i in range(2)
    ]


def list_url(live_server: LiveServer, **filters: str) -> str:
    query = f"?{urlencode(filters)}" if filters else ""
    return live_server.url + SUGGESTION_LIST + query


@pytest.mark.django_db
def test_count_of_matching_suggestions_without_bulk_operations_for_anonymous(
    live_server: LiveServer,
    page: Page,
    pending_suggestions: list[CVEDerivationClusterProposal],
) -> None:
    page.goto(list_url(live_server, status="pending"))
    expect(page.get_by_test_id("suggestion-count")).to_have_text("2 suggestions found")
    expect(page.get_by_role("region", name="Bulk operations")).to_be_hidden()


@pytest.mark.django_db
def test_no_bulk_operations_for_a_user_who_cannot_edit(
    logged_in_as: Callable,
    user: User,
    live_server: LiveServer,
    pending_suggestions: list[CVEDerivationClusterProposal],
) -> None:
    with logged_in_as(user) as page:
        page.goto(list_url(live_server, status="pending"))
        expect(page.get_by_test_id("suggestion-count")).to_have_text(
            "2 suggestions found"
        )
        expect(page.get_by_role("region", name="Bulk operations")).to_be_hidden()


@pytest.mark.django_db
def test_no_bulk_operations_without_a_filter(
    live_server: LiveServer,
    as_committer: Page,
    pending_suggestions: list[CVEDerivationClusterProposal],
) -> None:
    """Bulk operations refuse an unfiltered selection, so none is offered."""
    as_committer.goto(list_url(live_server))
    bar = as_committer.get_by_test_id("bulk-operations-bar")
    expect(bar.get_by_text("Add a filter to enable bulk operations")).to_be_visible()
    expect(bar.get_by_role("button", name="Bulk operations")).to_be_hidden()


@pytest.mark.django_db
def test_bulk_operations_offer_what_the_selection_has_in_common(
    live_server: LiveServer,
    as_committer: Page,
    drv: NixDerivation,
    pending_suggestions: list[CVEDerivationClusterProposal],
) -> None:
    as_committer.goto(list_url(live_server, status="pending"))
    panel = as_committer.get_by_test_id("bulk-operations-panel")
    expect(panel).to_be_hidden()

    as_committer.get_by_role("button", name="Bulk operations").click()

    status = panel.get_by_test_id("bulk-status")
    expect(status.get_by_role("button", name="Accept")).to_be_visible()
    expect(status.get_by_role("button", name="Dismiss")).to_be_visible()
    # Only accepted suggestions can be bundled.
    expect(status.get_by_role("button", name="Bundle")).to_be_hidden()
    packages = panel.get_by_test_id("bulk-packages")
    expect(packages.get_by_text(drv.attribute)).to_be_visible()


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("frozen", "status_filter", "accept"),
    [
        (
            {
                "status": CVEDerivationClusterProposal.Status.REJECTED,
                "rejection_reason": CVEDerivationClusterProposal.RejectionReason.NOT_IN_NIXPKGS,
            },
            "rejected",
            True,
        ),
        ({"status": CVEDerivationClusterProposal.Status.PUBLISHED}, "published", False),
    ],
    ids=["dismissed", "published"],
)
def test_bulk_operations_offer_no_edits_of_dismissed_or_published_suggestions(
    live_server: LiveServer,
    as_committer: Page,
    make_container: Callable[..., Container],
    make_cached_suggestion: Callable[..., CVEDerivationClusterProposal],
    frozen: dict,
    status_filter: str,
    accept: bool,
) -> None:
    """Like a single suggestion, they keep their references, packages and maintainers as they are."""
    for index in range(2):
        make_cached_suggestion(
            container=make_container(
                cve_id=f"CVE-2026-42{index}",
                references=[("Advisory", "https://example.com/advisory", [])],
            ),
            **frozen,
        )

    as_committer.goto(list_url(live_server, status=status_filter))
    as_committer.get_by_role("button", name="Bulk operations").click()
    panel = as_committer.get_by_test_id("bulk-operations-panel")

    expect(
        panel.get_by_text("Some selected suggestions are dismissed or published")
    ).to_be_visible()
    expect(panel.get_by_test_id("bulk-references")).to_be_hidden()
    expect(panel.get_by_test_id("bulk-packages")).to_be_hidden()
    expect(panel.get_by_test_id("bulk-maintainers")).to_be_hidden()
    expect(panel.get_by_role("textbox", name="Shared comment")).to_be_visible()
    # Dismissed suggestions can still be accepted, published ones cannot change status.
    accept_button = panel.get_by_role("button", name="Accept")
    if accept:
        expect(accept_button).to_be_visible()
    else:
        expect(accept_button).to_be_hidden()


@pytest.mark.django_db
def test_bulk_operations_describe_packages_and_maintainers_like_a_suggestion(
    live_server: LiveServer,
    as_committer: Page,
    drv: NixDerivation,
    maintainer: NixMaintainer,
    pending_suggestions: list[CVEDerivationClusterProposal],
) -> None:
    as_committer.goto(list_url(live_server, status="pending"))
    as_committer.get_by_role("button", name="Bulk operations").click()
    panel = as_committer.get_by_test_id("bulk-operations-panel")

    assert drv.metadata and drv.metadata.description
    packages = panel.get_by_test_id("bulk-packages")
    expect(packages.get_by_text(drv.metadata.description)).to_be_visible()
    maintainers = panel.get_by_test_id("bulk-maintainers")
    expect(
        maintainers.get_by_role("link", name=f"@{maintainer.github}")
    ).to_be_visible()
    expect(maintainers.locator(f'a[href="mailto:{maintainer.email}"]')).to_be_visible()


@pytest.mark.django_db
def test_bulk_operations_hide_orphan_maintainers_like_a_suggestion(
    live_server: LiveServer,
    as_committer: Page,
    drv: NixDerivation,
    maintainer: NixMaintainer,
    pending_suggestions: list[CVEDerivationClusterProposal],
) -> None:
    """A maintainer whose packages are all ignored in every selected suggestion isn't listed."""
    for suggestion in pending_suggestions:
        suggestion.ignore_packages([drv.attribute])
    as_committer.goto(list_url(live_server, status="pending"))
    as_committer.get_by_role("button", name="Bulk operations").click()
    panel = as_committer.get_by_test_id("bulk-operations-panel")

    expect(
        panel.get_by_test_id("bulk-packages").get_by_role("button", name="Ignored (1)")
    ).to_be_visible()
    expect(panel.get_by_role("link", name=f"@{maintainer.github}")).to_have_count(0)


@pytest.mark.django_db
def test_bulk_operations_describe_references_like_a_suggestion(
    live_server: LiveServer,
    as_committer: Page,
    make_container: Callable[..., Container],
    make_cached_suggestion: Callable[..., CVEDerivationClusterProposal],
) -> None:
    """A shared reference shows its name and the tags of every selected suggestion."""
    url = "https://example.com/advisory"
    for index, tags in enumerate([["patch"], ["vendor-advisory"]]):
        make_cached_suggestion(
            container=make_container(
                cve_id=f"CVE-2026-41{index}", references=[("Advisory", url, tags)]
            )
        )

    as_committer.goto(list_url(live_server, status="pending"))
    as_committer.get_by_role("button", name="Bulk operations").click()
    references = as_committer.get_by_test_id("bulk-references")

    expect(references.get_by_role("link", name="Advisory")).to_have_attribute(
        "href", url
    )
    expect(references.get_by_text("patch", exact=True)).to_be_visible()
    expect(references.get_by_text("vendor-advisory", exact=True)).to_be_visible()


@pytest.mark.django_db
def test_bulk_operations_fold_attributes_of_the_same_package(
    live_server: LiveServer,
    as_committer: Page,
    make_drv: Callable[..., NixDerivation],
    make_container: Callable[..., Container],
    make_cached_suggestion: Callable[..., CVEDerivationClusterProposal],
) -> None:
    drvs = [make_drv(pname="foo", attribute=a) for a in ["foo", "pkgsStatic.foo"]]
    for i in range(2):
        make_cached_suggestion(
            container=make_container(cve_id=f"CVE-2026-40{i}"),
            drvs={drv: ProvenanceFlags.PACKAGE_NAME_MATCH for drv in drvs},
        )
    as_committer.goto(list_url(live_server, status="pending"))
    as_committer.get_by_role("button", name="Bulk operations").click()
    packages = as_committer.get_by_test_id("bulk-packages")

    expect(packages.get_by_text("pkgsStatic.foo")).to_be_hidden()
    packages.get_by_role("button", name="Show attributes of package 'foo'").click()
    expect(packages.get_by_text("pkgsStatic.foo")).to_be_visible()


@pytest.mark.django_db
def test_bulk_accept_refreshes_the_list_and_keeps_the_panel_open(
    live_server: LiveServer,
    as_committer: Page,
    pending_suggestions: list[CVEDerivationClusterProposal],
) -> None:
    as_committer.goto(list_url(live_server, status="pending"))
    as_committer.get_by_role("button", name="Bulk operations").click()
    panel = as_committer.get_by_test_id("bulk-operations-panel")

    panel.get_by_test_id("bulk-status").get_by_role("button", name="Accept").click()

    expect(as_committer.get_by_text("Updated 2 suggestions")).to_be_visible()
    expect(as_committer.get_by_text("0 suggestions found")).to_be_visible()
    expect(panel).to_be_visible()
    expect(panel.get_by_test_id("bulk-status")).to_be_hidden()
    assert all(
        suggestion.status == CVEDerivationClusterProposal.Status.ACCEPTED
        for suggestion in CVEDerivationClusterProposal.objects.all()
    )


@pytest.mark.django_db
def test_changing_a_suggestion_refreshes_the_bulk_operations(
    live_server: LiveServer,
    as_committer: Page,
    drv: NixDerivation,
    pending_suggestions: list[CVEDerivationClusterProposal],
) -> None:
    """What the suggestions have in common may no longer hold, so the open operations follow the change."""
    # Filtered by package rather than status, so that the changed suggestion stays in the selection.
    as_committer.goto(list_url(live_server, package=drv.attribute))
    toggle = as_committer.get_by_role("button", name="Bulk operations")
    toggle.click()
    panel = as_committer.get_by_test_id("bulk-operations-panel")
    expect(panel.get_by_text("Untriaged")).to_be_visible()

    as_committer.get_by_test_id(
        f"suggestion-{pending_suggestions[0].pk}-status-actions"
    ).get_by_role("button", name="Accept").click()

    expect(
        panel.get_by_text("The selected suggestions have different statuses.")
    ).to_be_visible()
    expect(toggle).to_have_attribute("aria-expanded", "true")


@pytest.mark.django_db
def test_closed_bulk_operations_fetch_nothing_upon_a_change(
    live_server: LiveServer,
    as_committer: Page,
    drv: NixDerivation,
    pending_suggestions: list[CVEDerivationClusterProposal],
) -> None:
    """What a selection has in common is only computed while the operations are shown."""
    shared_state_requests: list[Request] = []

    def record(request: Request) -> None:
        if "/shared_state" in request.url:
            shared_state_requests.append(request)

    as_committer.on("request", record)
    as_committer.goto(list_url(live_server, package=drv.attribute))
    status_actions = as_committer.get_by_test_id(
        f"suggestion-{pending_suggestions[0].pk}-status-actions"
    )
    status_actions.get_by_role("button", name="Accept").click()
    expect(status_actions.get_by_role("button", name="Bundle")).to_be_visible()

    assert shared_state_requests == []


@pytest.mark.django_db
def test_bulk_ignore_package(
    live_server: LiveServer,
    as_committer: Page,
    drv: NixDerivation,
    pending_suggestions: list[CVEDerivationClusterProposal],
) -> None:
    as_committer.goto(list_url(live_server, status="pending"))
    as_committer.get_by_role("button", name="Bulk operations").click()
    packages = as_committer.get_by_test_id("bulk-packages")

    packages.get_by_role("button", name="Ignore", exact=True).click()

    expect(as_committer.get_by_text("Updated 2 suggestions")).to_be_visible()
    # Like on a suggestion, ignored packages are hidden until asked for.
    expect(packages.get_by_text(drv.attribute)).to_be_hidden()
    packages.get_by_test_id("bulk-packages-ignored-toggle").click()
    expect(packages.get_by_role("button", name="Restore", exact=True)).to_be_visible()
    for suggestion in pending_suggestions:
        expect(
            as_committer.get_by_test_id(
                f"suggestion-{suggestion.pk}-packages"
            ).get_by_text(drv.attribute)
        ).to_be_hidden()


@pytest.mark.django_db
def test_changing_the_filters_closes_the_bulk_operations(
    live_server: LiveServer,
    as_committer: Page,
    pending_suggestions: list[CVEDerivationClusterProposal],
    make_cached_suggestion: Callable[..., CVEDerivationClusterProposal],
) -> None:
    make_cached_suggestion(status=CVEDerivationClusterProposal.Status.ACCEPTED)
    as_committer.goto(list_url(live_server, status="pending"))
    as_committer.get_by_role("button", name="Bulk operations").click()
    panel = as_committer.get_by_test_id("bulk-operations-panel")
    expect(panel).to_be_visible()

    as_committer.get_by_test_id("suggestion-filters").get_by_role(
        "button", name="Accepted"
    ).click()

    expect(as_committer.get_by_test_id("suggestion-count")).to_have_text(
        "1 suggestion found"
    )
    expect(panel).to_be_hidden()
    expect(
        as_committer.get_by_role("button", name="Bulk operations")
    ).to_have_attribute("aria-expanded", "false")


@pytest.mark.django_db
def test_refused_bulk_operation_modifies_nothing(
    live_server: LiveServer,
    as_committer: Page,
    drv: NixDerivation,
    pending_suggestions: list[CVEDerivationClusterProposal],
) -> None:
    """One suggestion refusing the operation, nothing is modified and the user is told why."""
    as_committer.goto(list_url(live_server, package=drv.attribute))
    as_committer.get_by_role("button", name="Bulk operations").click()
    accept = as_committer.get_by_test_id("bulk-status").get_by_role(
        "button", name="Accept"
    )
    expect(accept).to_be_visible()

    # Someone else accepts one of them in the meantime.
    already_accepted, still_pending = pending_suggestions
    already_accepted.status = CVEDerivationClusterProposal.Status.ACCEPTED
    already_accepted.save()

    accept.click()

    expect(as_committer.get_by_text("Bulk operation failed")).to_be_visible()
    still_pending.refresh_from_db()
    assert still_pending.status == CVEDerivationClusterProposal.Status.PENDING


@pytest.mark.django_db
def test_refused_bulk_operation_refreshes_the_list_and_the_operations(
    live_server: LiveServer,
    as_committer: Page,
    drv: NixDerivation,
    pending_suggestions: list[CVEDerivationClusterProposal],
) -> None:
    """A refused operation usually means the page is out of date, so it shows the suggestions as they now are."""
    as_committer.goto(list_url(live_server, package=drv.attribute))
    as_committer.get_by_role("button", name="Bulk operations").click()
    panel = as_committer.get_by_test_id("bulk-operations-panel")
    accept = panel.get_by_test_id("bulk-status").get_by_role("button", name="Accept")
    expect(accept).to_be_visible()

    # Someone else accepts one of them in the meantime.
    already_accepted = pending_suggestions[0]
    already_accepted.status = CVEDerivationClusterProposal.Status.ACCEPTED
    already_accepted.save()

    accept.click()

    expect(as_committer.get_by_text("Bulk operation failed")).to_be_visible()
    expect(
        panel.get_by_text("The selected suggestions have different statuses.")
    ).to_be_visible()
    expect(
        as_committer.get_by_test_id(
            f"suggestion-{already_accepted.pk}-status-actions"
        ).get_by_role("button", name="Bundle")
    ).to_be_visible()
