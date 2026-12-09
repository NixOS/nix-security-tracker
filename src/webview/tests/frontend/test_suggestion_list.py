import re
from collections.abc import Callable
from datetime import datetime, timedelta
from urllib.parse import urlencode

import pytest
from django.utils import timezone
from playwright.sync_api import Page, expect
from pytest_django.live_server_helper import LiveServer

from shared.models.cve import Container
from shared.models.linkage import CVEDerivationClusterProposal, ProvenanceFlags
from shared.models.nix_evaluation import NixDerivation

from .routes import SUGGESTION_DETAIL, SUGGESTION_LIST


def make_suggestions(
    count: int,
    make_container: Callable[..., Container],
    make_cached_suggestion: Callable[..., CVEDerivationClusterProposal],
) -> list[CVEDerivationClusterProposal]:
    """Create `count` distinct, cached suggestions, oldest (index 0) to newest (index count - 1)."""
    now = timezone.now()
    suggestions = []
    for i in range(count):
        container = make_container(
            cve_id=f"CVE-2026-{1000 + i}", title=f"Suggestion {i}"
        )
        suggestion = make_cached_suggestion(container=container)
        # Deterministic ordering, independent of wall-clock timing between creations.
        CVEDerivationClusterProposal.objects.filter(pk=suggestion.pk).update(
            created_at=now - timedelta(days=count - i),
            updated_at=now - timedelta(days=count - i),
        )
        suggestion.refresh_from_db()
        suggestions.append(suggestion)
    return suggestions


def test_suggestion_list_loads(
    live_server: LiveServer,
    page: Page,
    cached_suggestion: CVEDerivationClusterProposal,
) -> None:
    """The suggestion list page loads and shows a suggestion."""
    page.goto(live_server.url + SUGGESTION_LIST)
    expect(page.get_by_test_id(f"suggestion-{cached_suggestion.pk}")).to_be_visible()


def test_suggestion_list_no_pagination_controls_for_single_page(
    live_server: LiveServer,
    page: Page,
    cached_suggestion: CVEDerivationClusterProposal,
) -> None:
    """Pagination controls are hidden when there's only one page of results."""
    page.goto(live_server.url + SUGGESTION_LIST)
    expect(page.get_by_test_id(f"suggestion-{cached_suggestion.pk}")).to_be_visible()
    expect(page.get_by_role("button", name="Next page")).not_to_be_visible()


def test_suggestion_list_pagination_controls_appear_with_multiple_pages(
    live_server: LiveServer,
    page: Page,
    make_container: Callable[..., Container],
    make_cached_suggestion: Callable[..., CVEDerivationClusterProposal],
) -> None:
    """Pagination controls appear once there's more than one page of results."""
    make_suggestions(15, make_container, make_cached_suggestion)
    page.goto(live_server.url + SUGGESTION_LIST)
    expect(page.get_by_role("button", name="Next page")).to_be_visible()


def test_suggestion_list_page_navigation_shows_different_suggestions(
    live_server: LiveServer,
    page: Page,
    make_container: Callable[..., Container],
    make_cached_suggestion: Callable[..., CVEDerivationClusterProposal],
) -> None:
    """Navigating to the next page shows different suggestions, most recent first."""
    suggestions = make_suggestions(15, make_container, make_cached_suggestion)
    newest = suggestions[-1]
    oldest = suggestions[0]

    page.goto(live_server.url + SUGGESTION_LIST)
    expect(page.get_by_test_id(f"suggestion-{newest.pk}")).to_be_visible()
    expect(page.get_by_test_id(f"suggestion-{oldest.pk}")).not_to_be_visible()

    page.get_by_role("button", name="Next page").click()
    expect(page.get_by_test_id(f"suggestion-{oldest.pk}")).to_be_visible()
    expect(page.get_by_test_id(f"suggestion-{newest.pk}")).not_to_be_visible()


def test_suggestion_list_status_filter_via_query_param(
    live_server: LiveServer,
    page: Page,
    make_container: Callable[..., Container],
    make_cached_suggestion: Callable[..., CVEDerivationClusterProposal],
) -> None:
    """A `status` query param only shows suggestions in that status."""
    pending = make_cached_suggestion(
        container=make_container(cve_id="CVE-2026-3001"),
        status=CVEDerivationClusterProposal.Status.PENDING,
    )
    accepted = make_cached_suggestion(
        container=make_container(cve_id="CVE-2026-3002"),
        status=CVEDerivationClusterProposal.Status.ACCEPTED,
    )

    page.goto(
        live_server.url + SUGGESTION_LIST + "?" + urlencode({"status": "accepted"})
    )
    expect(page.get_by_test_id(f"suggestion-{accepted.pk}")).to_be_visible()
    expect(page.get_by_test_id(f"suggestion-{pending.pk}")).not_to_be_visible()


def test_suggestion_list_status_toggle_click_filters_and_updates_url(
    live_server: LiveServer,
    page: Page,
    make_container: Callable[..., Container],
    make_cached_suggestion: Callable[..., CVEDerivationClusterProposal],
) -> None:
    """Clicking a status toggle solo-selects it, filtering the list and the URL."""
    pending = make_cached_suggestion(
        container=make_container(cve_id="CVE-2026-3011"),
        status=CVEDerivationClusterProposal.Status.PENDING,
    )
    accepted = make_cached_suggestion(
        container=make_container(cve_id="CVE-2026-3012"),
        status=CVEDerivationClusterProposal.Status.ACCEPTED,
    )

    page.goto(live_server.url + SUGGESTION_LIST)
    expect(page.get_by_test_id(f"suggestion-{pending.pk}")).to_be_visible()
    expect(page.get_by_test_id(f"suggestion-{accepted.pk}")).to_be_visible()

    filters = page.get_by_test_id("suggestion-filters")
    filters.get_by_role("button", name="Accepted").click()

    expect(page.get_by_test_id(f"suggestion-{accepted.pk}")).to_be_visible()
    expect(page.get_by_test_id(f"suggestion-{pending.pk}")).not_to_be_visible()
    expect(page).to_have_url(re.compile(r"[?&]status=accepted"))


def test_suggestion_list_status_shift_click_adds_to_multi_selection(
    live_server: LiveServer,
    page: Page,
    make_container: Callable[..., Container],
    make_cached_suggestion: Callable[..., CVEDerivationClusterProposal],
) -> None:
    """Shift-clicking a second status adds it to the selection; a plain click then solos back."""
    pending = make_cached_suggestion(
        container=make_container(cve_id="CVE-2026-3021"),
        status=CVEDerivationClusterProposal.Status.PENDING,
    )
    accepted = make_cached_suggestion(
        container=make_container(cve_id="CVE-2026-3022"),
        status=CVEDerivationClusterProposal.Status.ACCEPTED,
    )
    rejected = make_cached_suggestion(
        container=make_container(cve_id="CVE-2026-3023"),
        status=CVEDerivationClusterProposal.Status.REJECTED,
        rejection_reason=CVEDerivationClusterProposal.RejectionReason.NOT_IN_NIXPKGS,
    )

    page.goto(live_server.url + SUGGESTION_LIST)
    filters = page.get_by_test_id("suggestion-filters")

    filters.get_by_role("button", name="Accepted").click()
    filters.get_by_role("button", name="Dismissed").click(modifiers=["Shift"])

    expect(page.get_by_test_id(f"suggestion-{accepted.pk}")).to_be_visible()
    expect(page.get_by_test_id(f"suggestion-{rejected.pk}")).to_be_visible()
    expect(page.get_by_test_id(f"suggestion-{pending.pk}")).not_to_be_visible()

    # A plain click back on "Accepted" solos back to just that status.
    filters.get_by_role("button", name="Accepted").click()
    expect(page.get_by_test_id(f"suggestion-{accepted.pk}")).to_be_visible()
    expect(page.get_by_test_id(f"suggestion-{rejected.pk}")).not_to_be_visible()


def test_suggestion_list_in_issue_draft_filter(
    live_server: LiveServer,
    page: Page,
    make_container: Callable[..., Container],
    make_cached_suggestion: Callable[..., CVEDerivationClusterProposal],
) -> None:
    """Toggling "Issue draft" only shows suggestions in the draft."""
    in_draft = make_cached_suggestion(
        container=make_container(cve_id="CVE-2026-3031"),
        status=CVEDerivationClusterProposal.Status.ACCEPTED,
        in_issue_draft=True,
    )
    not_in_draft = make_cached_suggestion(
        container=make_container(cve_id="CVE-2026-3032"),
        status=CVEDerivationClusterProposal.Status.ACCEPTED,
        in_issue_draft=False,
    )

    page.goto(live_server.url + SUGGESTION_LIST)
    filters = page.get_by_test_id("suggestion-filters")
    filters.get_by_role("button", name="Issue draft").click()

    expect(page.get_by_test_id(f"suggestion-{in_draft.pk}")).to_be_visible()
    expect(page.get_by_test_id(f"suggestion-{not_in_draft.pk}")).not_to_be_visible()
    expect(page).to_have_url(re.compile(r"[?&]in_issue_draft=true"))


def test_suggestion_list_package_filter(
    live_server: LiveServer,
    page: Page,
    make_drv: Callable[..., NixDerivation],
    make_container: Callable[..., Container],
    make_cached_suggestion: Callable[..., CVEDerivationClusterProposal],
) -> None:
    """Typing in the package filter only shows suggestions with that active package."""
    package1 = make_drv(pname="foo")
    package2 = make_drv(pname="bar")
    matching = make_cached_suggestion(
        container=make_container(cve_id="CVE-2026-3041"),
        drvs={package1: ProvenanceFlags.PACKAGE_NAME_MATCH},
    )
    other = make_cached_suggestion(
        container=make_container(cve_id="CVE-2026-3042"),
        drvs={package2: ProvenanceFlags.PACKAGE_NAME_MATCH},
    )

    page.goto(live_server.url + SUGGESTION_LIST)
    page.get_by_label("Filter by matching package").fill(package1.attribute)

    expect(page.get_by_test_id(f"suggestion-{matching.pk}")).to_be_visible()
    expect(page.get_by_test_id(f"suggestion-{other.pk}")).not_to_be_visible()


def test_suggestion_list_feed_link_shown_for_existing_package(
    live_server: LiveServer,
    page: Page,
    make_drv: Callable[..., NixDerivation],
) -> None:
    """The atom feed link is shown for a package that exists."""
    package = make_drv(pname="foo")

    page.goto(live_server.url + SUGGESTION_LIST)
    page.get_by_label("Filter by matching package").fill(package.attribute)

    expect(
        page.get_by_role("link", name=f"Atom feed for package '{package.attribute}'")
    ).to_be_visible()


def test_suggestion_list_feed_link_hidden_for_nonexistent_package(
    live_server: LiveServer,
    page: Page,
) -> None:
    """The atom feed link is hidden for a package name that doesn't exist."""
    page.goto(live_server.url + SUGGESTION_LIST)
    page.get_by_label("Filter by matching package").fill("nonexistent-package-xyz")

    expect(
        page.get_by_role("link", name=re.compile(r"^Atom feed for package"))
    ).not_to_be_visible()


def test_suggestion_list_deep_link_preselects_filter_widgets(
    live_server: LiveServer,
    page: Page,
    make_drv: Callable[..., NixDerivation],
    make_container: Callable[..., Container],
    make_cached_suggestion: Callable[..., CVEDerivationClusterProposal],
) -> None:
    """Loading the list with filter query params pre-selects the corresponding widgets."""
    package = make_drv(pname="foo")
    make_cached_suggestion(
        container=make_container(cve_id="CVE-2026-3051"),
        drvs={package: ProvenanceFlags.PACKAGE_NAME_MATCH},
        status=CVEDerivationClusterProposal.Status.ACCEPTED,
        in_issue_draft=True,
    )

    query = urlencode(
        {"status": "accepted", "in_issue_draft": "true", "package": package.attribute}
    )
    page.goto(live_server.url + SUGGESTION_LIST + "?" + query)

    filters = page.get_by_test_id("suggestion-filters")
    expect(filters.get_by_role("button", name="Accepted")).to_have_attribute(
        "data-state", "on"
    )
    expect(filters.get_by_role("button", name="Issue draft")).to_have_attribute(
        "data-state", "on"
    )
    expect(page.get_by_label("Filter by matching package")).to_have_value(
        package.attribute
    )


def test_suggestion_list_shows_collapsed_card_after_mutation_stops_matching_filter(
    live_server: LiveServer,
    as_committer: Page,
    make_container: Callable[..., Container],
    make_cached_suggestion: Callable[..., CVEDerivationClusterProposal],
) -> None:
    """Accepting a suggestion while filtered to "pending" collapses its card
    instead of just removing it, showing status/CVE id/title/permalink."""
    suggestion = make_cached_suggestion(
        container=make_container(
            cve_id="CVE-2026-3061", title="Collapsible suggestion"
        ),
        status=CVEDerivationClusterProposal.Status.PENDING,
    )

    as_committer.goto(
        live_server.url + SUGGESTION_LIST + "?" + urlencode({"status": "pending"})
    )
    card = as_committer.get_by_test_id(f"suggestion-{suggestion.pk}")
    expect(card).to_be_visible()

    actions = card.get_by_test_id(f"suggestion-{suggestion.pk}-status-actions")
    actions.get_by_role("button", name="Accept").click()

    collapsed = as_committer.get_by_test_id(f"suggestion-{suggestion.pk}-collapsed")
    expect(collapsed).to_be_visible()
    expect(collapsed).to_contain_text("CVE-2026-3061")
    expect(collapsed).to_contain_text("Collapsible suggestion")
    expect(
        collapsed.get_by_test_id(f"suggestion-{suggestion.pk}-status")
    ).to_be_visible()
    expect(collapsed.get_by_role("link", name="CVE-2026-3061")).to_be_visible()

    # The full card (with status actions, package section, etc.) is gone.
    expect(
        as_committer.get_by_test_id(f"suggestion-{suggestion.pk}-status-actions")
    ).to_have_count(0)


def test_suggestion_list_reload_link_after_mutation_stops_matching_filter(
    live_server: LiveServer,
    as_committer: Page,
    make_container: Callable[..., Container],
    make_cached_suggestion: Callable[..., CVEDerivationClusterProposal],
) -> None:
    """
    Once a suggestion stops matching the filters, a link reloads the current page,
    which drops that suggestion and pulls in the first one of the next page.
    """
    suggestions = make_suggestions(11, make_container, make_cached_suggestion)
    newest = suggestions[-1]
    oldest = suggestions[0]

    as_committer.goto(
        live_server.url + SUGGESTION_LIST + "?" + urlencode({"status": "pending"})
    )
    expect(as_committer.get_by_test_id(f"suggestion-{newest.pk}")).to_be_visible()
    expect(as_committer.get_by_test_id(f"suggestion-{oldest.pk}")).to_have_count(0)
    reload = as_committer.get_by_role("button", name="Reload this page")
    expect(reload).to_have_count(0)

    as_committer.get_by_test_id(f"suggestion-{newest.pk}-status-actions").get_by_role(
        "button", name="Accept"
    ).click()
    expect(
        as_committer.get_by_test_id(f"suggestion-{newest.pk}-collapsed")
    ).to_be_visible()

    reload.click()
    expect(as_committer.get_by_test_id(f"suggestion-{oldest.pk}")).to_be_visible()
    expect(as_committer.get_by_test_id(f"suggestion-{newest.pk}")).to_have_count(0)
    expect(reload).to_have_count(0)


def test_suggestion_list_no_reload_link_on_last_page(
    live_server: LiveServer,
    as_committer: Page,
    make_container: Callable[..., Container],
    make_cached_suggestion: Callable[..., CVEDerivationClusterProposal],
) -> None:
    """
    On the last page, there is no next page to pull suggestions from,
    so no link offers to reload it when a suggestion stops matching the filters.
    """
    suggestions = make_suggestions(11, make_container, make_cached_suggestion)
    oldest = suggestions[0]

    as_committer.goto(
        live_server.url
        + SUGGESTION_LIST
        + "?"
        + urlencode({"status": "pending", "page": 2})
    )
    as_committer.get_by_test_id(f"suggestion-{oldest.pk}-status-actions").get_by_role(
        "button", name="Accept"
    ).click()
    expect(
        as_committer.get_by_test_id(f"suggestion-{oldest.pk}-collapsed")
    ).to_be_visible()
    expect(as_committer.get_by_role("button", name="Reload this page")).to_have_count(0)


@pytest.fixture
def make_suggestion_created_on(
    make_container: Callable[..., Container],
    make_cached_suggestion: Callable[..., CVEDerivationClusterProposal],
) -> Callable[[str, str], CVEDerivationClusterProposal]:
    """Factory of cached suggestions whose creation date is `day` (YYYY-MM-DD), at noon local time."""

    def _make(cve_id: str, day: str) -> CVEDerivationClusterProposal:
        suggestion = make_cached_suggestion(container=make_container(cve_id=cve_id))
        # `created_at` is auto_now_add, so it can only be backdated with a direct UPDATE.
        created_at = timezone.make_aware(
            datetime.strptime(day, "%Y-%m-%d").replace(hour=12)
        )
        CVEDerivationClusterProposal.objects.filter(pk=suggestion.pk).update(
            created_at=created_at
        )
        suggestion.refresh_from_db()
        return suggestion

    return _make


def select_date_filter_mode(page: Page, mode: str) -> None:
    """Pick a creation date filtering mode (anytime/before/after/on/between)."""
    page.get_by_role("combobox", name="Creation date filter mode").click()
    page.get_by_role("option", name=mode, exact=True).click()


def fill_day(page: Page, label: str, day: str) -> None:
    """Type a day into a date picker input, which commits the value on Enter."""
    # Exact match: the calendar trigger next to the input is labelled after it.
    field = page.get_by_label(label, exact=True)
    field.fill(day)
    field.press("Enter")


def test_suggestion_list_created_at_after_filter(
    live_server: LiveServer,
    page: Page,
    make_suggestion_created_on: Callable[[str, str], CVEDerivationClusterProposal],
) -> None:
    """The "after" mode keeps the suggestions created on or after the picked day."""
    old = make_suggestion_created_on("CVE-2026-3101", "2026-03-09")
    recent = make_suggestion_created_on("CVE-2026-3102", "2026-03-11")

    page.goto(live_server.url + SUGGESTION_LIST)
    select_date_filter_mode(page, "after")
    fill_day(page, "Created on or after", "2026-03-10")

    expect(page.get_by_test_id(f"suggestion-{recent.pk}")).to_be_visible()
    expect(page.get_by_test_id(f"suggestion-{old.pk}")).not_to_be_visible()
    expect(page).to_have_url(re.compile(r"[?&]created_at_after=2026-03-10"))


def test_suggestion_list_created_at_before_filter(
    live_server: LiveServer,
    page: Page,
    make_suggestion_created_on: Callable[[str, str], CVEDerivationClusterProposal],
) -> None:
    """The "before" mode keeps the suggestions created on or before the picked day."""
    old = make_suggestion_created_on("CVE-2026-3111", "2026-03-09")
    recent = make_suggestion_created_on("CVE-2026-3112", "2026-03-11")

    page.goto(live_server.url + SUGGESTION_LIST)
    select_date_filter_mode(page, "before")
    fill_day(page, "Created on or before", "2026-03-10")

    expect(page.get_by_test_id(f"suggestion-{old.pk}")).to_be_visible()
    expect(page.get_by_test_id(f"suggestion-{recent.pk}")).not_to_be_visible()
    expect(page).to_have_url(re.compile(r"[?&]created_at_before=2026-03-10"))


def test_suggestion_list_created_at_single_day(
    live_server: LiveServer,
    page: Page,
    make_suggestion_created_on: Callable[[str, str], CVEDerivationClusterProposal],
) -> None:
    """The "on" mode selects the suggestions created that very day."""
    before = make_suggestion_created_on("CVE-2026-3121", "2026-03-09")
    matching = make_suggestion_created_on("CVE-2026-3122", "2026-03-10")
    after = make_suggestion_created_on("CVE-2026-3123", "2026-03-11")

    page.goto(live_server.url + SUGGESTION_LIST)
    select_date_filter_mode(page, "on")
    fill_day(page, "Created on", "2026-03-10")

    expect(page.get_by_test_id(f"suggestion-{matching.pk}")).to_be_visible()
    expect(page.get_by_test_id(f"suggestion-{before.pk}")).not_to_be_visible()
    expect(page.get_by_test_id(f"suggestion-{after.pk}")).not_to_be_visible()


def test_suggestion_list_created_at_between_filter(
    live_server: LiveServer,
    page: Page,
    make_suggestion_created_on: Callable[[str, str], CVEDerivationClusterProposal],
) -> None:
    """The "between" mode selects the suggestions created within the inclusive range."""
    before = make_suggestion_created_on("CVE-2026-3151", "2026-03-08")
    matching = make_suggestion_created_on("CVE-2026-3152", "2026-03-10")
    after = make_suggestion_created_on("CVE-2026-3153", "2026-03-13")

    page.goto(live_server.url + SUGGESTION_LIST)
    select_date_filter_mode(page, "between")
    fill_day(page, "Created on or after", "2026-03-09")
    # The first bound must have landed before the second is typed: committing a
    # bound re-syncs both inputs from the URL.
    expect(page).to_have_url(re.compile(r"[?&]created_at_after=2026-03-09"))
    fill_day(page, "Created on or before", "2026-03-11")

    expect(page.get_by_test_id(f"suggestion-{matching.pk}")).to_be_visible()
    expect(page.get_by_test_id(f"suggestion-{before.pk}")).not_to_be_visible()
    expect(page.get_by_test_id(f"suggestion-{after.pk}")).not_to_be_visible()


def test_suggestion_list_created_at_deep_link_preselects_inputs(
    live_server: LiveServer,
    page: Page,
    make_suggestion_created_on: Callable[[str, str], CVEDerivationClusterProposal],
) -> None:
    """Equal creation date bounds in the URL restore the "on" mode and its day."""
    matching = make_suggestion_created_on("CVE-2026-3131", "2026-03-10")

    query = urlencode(
        {"created_at_after": "2026-03-10", "created_at_before": "2026-03-10"}
    )
    page.goto(live_server.url + SUGGESTION_LIST + "?" + query)

    expect(page.get_by_test_id(f"suggestion-{matching.pk}")).to_be_visible()
    expect(page.get_by_role("combobox", name="Creation date filter mode")).to_have_text(
        "on"
    )
    expect(page.get_by_label("Created on", exact=True)).to_have_value("2026-03-10")


def test_suggestion_list_created_at_clear_resets_both_bounds(
    live_server: LiveServer,
    page: Page,
    make_suggestion_created_on: Callable[[str, str], CVEDerivationClusterProposal],
) -> None:
    """Clearing the creation date filter restores all results and the "anytime" mode."""
    excluded = make_suggestion_created_on("CVE-2026-3141", "2026-03-09")
    matching = make_suggestion_created_on("CVE-2026-3142", "2026-03-10")

    query = urlencode(
        {"created_at_after": "2026-03-10", "created_at_before": "2026-03-10"}
    )
    page.goto(live_server.url + SUGGESTION_LIST + "?" + query)
    expect(page.get_by_test_id(f"suggestion-{excluded.pk}")).not_to_be_visible()

    page.get_by_role("button", name="Clear creation date filter").click()

    expect(page.get_by_test_id(f"suggestion-{excluded.pk}")).to_be_visible()
    expect(page.get_by_test_id(f"suggestion-{matching.pk}")).to_be_visible()
    expect(page.get_by_role("combobox", name="Creation date filter mode")).to_have_text(
        "anytime"
    )
    expect(page.get_by_label("Created on", exact=True)).to_have_count(0)


def test_suggestion_list_affected_product_filter(
    live_server: LiveServer,
    page: Page,
    make_container: Callable[..., Container],
    make_cached_suggestion: Callable[..., CVEDerivationClusterProposal],
) -> None:
    """Typing an affected product only shows suggestions whose CVE lists that product."""
    matching = make_cached_suggestion(
        container=make_container(cve_id="CVE-2026-3201", package_name="libfoo")
    )
    other = make_cached_suggestion(
        container=make_container(cve_id="CVE-2026-3202", package_name="libbar")
    )

    page.goto(live_server.url + SUGGESTION_LIST)
    page.get_by_label("Filter by affected product", exact=True).fill("libfoo")

    expect(page.get_by_test_id(f"suggestion-{matching.pk}")).to_be_visible()
    expect(page.get_by_test_id(f"suggestion-{other.pk}")).not_to_be_visible()
    expect(page).to_have_url(re.compile(r"[?&]affected_product=libfoo"))


def test_suggestion_list_affected_product_version_filter(
    live_server: LiveServer,
    page: Page,
    make_container: Callable[..., Container],
    make_cached_suggestion: Callable[..., CVEDerivationClusterProposal],
) -> None:
    """A version narrows the affected product filter down to suggestions where that product carries it."""
    matching = make_cached_suggestion(
        container=make_container(
            cve_id="CVE-2026-3211", package_name="libfoo", affected_version="1.0"
        )
    )
    other = make_cached_suggestion(
        container=make_container(
            cve_id="CVE-2026-3212", package_name="libfoo", affected_version="2.0"
        )
    )

    page.goto(live_server.url + SUGGESTION_LIST)
    page.get_by_label("Filter by affected product", exact=True).fill("libfoo")
    page.get_by_label("Filter by affected product version").fill("1.0")

    expect(page.get_by_test_id(f"suggestion-{matching.pk}")).to_be_visible()
    expect(page.get_by_test_id(f"suggestion-{other.pk}")).not_to_be_visible()
    expect(page).to_have_url(re.compile(r"[?&]affected_product_version=1\.0"))


def test_suggestion_list_affected_product_deep_link_preselects_inputs(
    live_server: LiveServer,
    page: Page,
) -> None:
    """Loading the list with affected product query params fills both inputs."""
    query = urlencode({"affected_product": "libfoo", "affected_product_version": "1.0"})
    page.goto(live_server.url + SUGGESTION_LIST + "?" + query)

    expect(page.get_by_label("Filter by affected product", exact=True)).to_have_value(
        "libfoo"
    )
    expect(page.get_by_label("Filter by affected product version")).to_have_value("1.0")


def test_suggestion_list_affected_product_clear_resets_both_inputs(
    live_server: LiveServer,
    page: Page,
    make_container: Callable[..., Container],
    make_cached_suggestion: Callable[..., CVEDerivationClusterProposal],
) -> None:
    """Clearing the affected product filter empties both inputs and restores all results."""
    matching = make_cached_suggestion(
        container=make_container(
            cve_id="CVE-2026-3221", package_name="libfoo", affected_version="1.0"
        )
    )
    excluded = make_cached_suggestion(
        container=make_container(cve_id="CVE-2026-3222", package_name="libbar")
    )

    query = urlencode({"affected_product": "libfoo", "affected_product_version": "1.0"})
    page.goto(live_server.url + SUGGESTION_LIST + "?" + query)
    expect(page.get_by_test_id(f"suggestion-{excluded.pk}")).not_to_be_visible()

    page.get_by_role("button", name="Clear affected product filter").click()

    expect(page.get_by_test_id(f"suggestion-{excluded.pk}")).to_be_visible()
    expect(page.get_by_test_id(f"suggestion-{matching.pk}")).to_be_visible()
    expect(page.get_by_label("Filter by affected product", exact=True)).to_have_value(
        ""
    )
    expect(page.get_by_label("Filter by affected product version")).to_have_value("")
    expect(page).not_to_have_url(re.compile(r"affected_product"))


def test_suggestion_list_package_shortcut_sets_package_filter(
    live_server: LiveServer,
    page: Page,
    make_drv: Callable[..., NixDerivation],
    make_container: Callable[..., Container],
    make_cached_suggestion: Callable[..., CVEDerivationClusterProposal],
) -> None:
    """The shortcut next to a matching package filters the list by that package."""
    package1 = make_drv(pname="foo")
    package2 = make_drv(pname="bar")
    matching = make_cached_suggestion(
        container=make_container(cve_id="CVE-2026-3301"),
        drvs={package1: ProvenanceFlags.PACKAGE_NAME_MATCH},
    )
    other = make_cached_suggestion(
        container=make_container(cve_id="CVE-2026-3302"),
        drvs={package2: ProvenanceFlags.PACKAGE_NAME_MATCH},
    )

    page.goto(live_server.url + SUGGESTION_LIST)
    page.get_by_test_id(f"suggestion-{matching.pk}").get_by_role(
        "link", name=f"Filter suggestions by package '{package1.attribute}'"
    ).click()

    expect(page).to_have_url(
        re.compile(rf"[?&]package={re.escape(package1.attribute)}(&|$)")
    )
    expect(page.get_by_label("Filter by matching package")).to_have_value(
        package1.attribute
    )
    expect(page.get_by_test_id(f"suggestion-{matching.pk}")).to_be_visible()
    expect(page.get_by_test_id(f"suggestion-{other.pk}")).not_to_be_visible()


def test_suggestion_list_affected_product_shortcut_sets_affected_product_filter(
    live_server: LiveServer,
    page: Page,
    make_container: Callable[..., Container],
    make_cached_suggestion: Callable[..., CVEDerivationClusterProposal],
) -> None:
    """The shortcut next to an affected product filters the list by that product."""
    matching = make_cached_suggestion(
        container=make_container(cve_id="CVE-2026-3311", package_name="libfoo")
    )
    other = make_cached_suggestion(
        container=make_container(cve_id="CVE-2026-3312", package_name="libbar")
    )

    page.goto(live_server.url + SUGGESTION_LIST)
    page.get_by_test_id(f"suggestion-{matching.pk}").get_by_role(
        "link", name="Filter suggestions by affected product 'libfoo'"
    ).click()

    expect(page).to_have_url(re.compile(r"[?&]affected_product=libfoo(&|$)"))
    expect(page.get_by_label("Filter by affected product", exact=True)).to_have_value(
        "libfoo"
    )
    expect(page.get_by_test_id(f"suggestion-{matching.pk}")).to_be_visible()
    expect(page.get_by_test_id(f"suggestion-{other.pk}")).not_to_be_visible()


def test_suggestion_list_shortcut_keeps_other_filters(
    live_server: LiveServer,
    page: Page,
    make_container: Callable[..., Container],
    make_cached_suggestion: Callable[..., CVEDerivationClusterProposal],
) -> None:
    """A shortcut replaces its own filter, keeps the others, and drops the stale version and page."""
    suggestion = make_cached_suggestion(
        container=make_container(
            cve_id="CVE-2026-3321", package_name="libfoo", affected_version="1.0"
        )
    )

    query = urlencode(
        {
            "status": "pending",
            "affected_product": "libfoo",
            "affected_product_version": "1.0",
        }
    )
    page.goto(live_server.url + SUGGESTION_LIST + "?" + query)
    link = page.get_by_test_id(f"suggestion-{suggestion.pk}").get_by_role(
        "link", name="Filter suggestions by affected product 'libfoo'"
    )
    expect(link).to_have_attribute(
        "href", re.compile(r"status=pending&affected_product=libfoo$")
    )
    link.click()

    expect(page).to_have_url(re.compile(r"[?&]status=pending(&|$)"))
    expect(page).not_to_have_url(re.compile(r"affected_product_version"))
    expect(page.get_by_label("Filter by affected product version")).to_have_value("")


def test_suggestion_detail_shortcut_opens_list_with_only_that_filter(
    live_server: LiveServer,
    page: Page,
    make_drv: Callable[..., NixDerivation],
    make_container: Callable[..., Container],
    make_cached_suggestion: Callable[..., CVEDerivationClusterProposal],
) -> None:
    """From a suggestion page, a shortcut opens the suggestion list filtered by that value alone."""
    package = make_drv(pname="foo")
    suggestion = make_cached_suggestion(
        container=make_container(cve_id="CVE-2026-3331"),
        drvs={package: ProvenanceFlags.PACKAGE_NAME_MATCH},
    )

    page.goto(live_server.url + SUGGESTION_DETAIL + f"/{suggestion.pk}?foo=bar")
    page.get_by_role(
        "link", name=f"Filter suggestions by package '{package.attribute}'"
    ).click()

    expect(page).to_have_url(
        live_server.url
        + SUGGESTION_LIST
        + "?"
        + urlencode({"package": package.attribute})
    )


# FIXME(@fricklerhandwerk): Remove when https://github.com/chakra-ui/zag/pull/3586 makes it into our dependencies.
HOLD_TIMERS = """
window.__heldTimers = [];
window.__holdTimers = false;
const realSetTimeout = window.setTimeout.bind(window);
window.setTimeout = (callback, delay, ...args) => {
    if (!window.__holdTimers) return realSetTimeout(callback, delay, ...args);
    window.__heldTimers.push(() => callback(...args));
    return 0;
};
window.__releaseTimers = async () => {
    window.__holdTimers = false;
    window.__heldTimers.splice(0).forEach((run) => run());
    await new Promise((resolve) => queueMicrotask(resolve));
};
"""


def test_date_picker_race_condition(
    live_server: LiveServer,
    page: Page,
) -> None:
    page.add_init_script(HOLD_TIMERS)
    page.goto(live_server.url + SUGGESTION_LIST)
    select_date_filter_mode(page, "between")

    page.evaluate("window.__holdTimers = true")
    start = page.get_by_label("Created on or after", exact=True)
    start.fill("2026-03-09")
    start.press("Enter")
    end = page.get_by_label("Created on or before", exact=True)
    end.focus()
    page.evaluate("window.__releaseTimers()")

    expect(end).to_have_value("")
