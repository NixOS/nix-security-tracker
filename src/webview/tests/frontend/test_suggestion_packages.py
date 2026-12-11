from collections.abc import Callable

import pytest
from playwright.sync_api import Locator, Page, expect
from pytest_django.live_server_helper import LiveServer

from shared.cache_suggestions import cache_suggestion
from shared.models.linkage import CVEDerivationClusterProposal, ProvenanceFlags
from shared.models.nix_evaluation import NixDerivation, NixMaintainer
from shared.package_clustering import cluster_packages

from .routes import SUGGESTION_DETAIL, SUGGESTION_LIST
from .waits import saved

PACKAGE_ATTRIBUTE = "package1"


@pytest.fixture
def suggestion_with_package(
    make_drv: Callable[..., NixDerivation],
    make_cached_suggestion: Callable[..., CVEDerivationClusterProposal],
) -> Callable[..., CVEDerivationClusterProposal]:
    def wrapped(**kwargs: object) -> CVEDerivationClusterProposal:
        drv = make_drv(pname=PACKAGE_ATTRIBUTE)
        return make_cached_suggestion(
            drvs={drv: ProvenanceFlags.PACKAGE_NAME_MATCH}, **kwargs
        )

    return wrapped


@pytest.mark.django_db
def test_package_no_ignore_button_for_anonymous(
    live_server: LiveServer,
    page: Page,
    suggestion_with_package: Callable[..., CVEDerivationClusterProposal],
) -> None:
    suggestion = suggestion_with_package()
    page.goto(live_server.url + SUGGESTION_DETAIL + f"/{suggestion.pk}")
    packages = page.get_by_test_id(f"suggestion-{suggestion.pk}-packages")
    expect(packages.get_by_text(PACKAGE_ATTRIBUTE)).to_be_visible()
    expect(packages.get_by_role("button", name="Ignore", exact=True)).to_be_hidden()


@pytest.mark.django_db
def test_package_ignore_button_visible_for_committer(
    live_server: LiveServer,
    as_committer: Page,
    suggestion_with_package: Callable[..., CVEDerivationClusterProposal],
) -> None:
    """Committers see the Ignore action for an active package on an editable suggestion."""
    suggestion = suggestion_with_package(
        status=CVEDerivationClusterProposal.Status.PENDING
    )
    as_committer.goto(live_server.url + SUGGESTION_DETAIL + f"/{suggestion.pk}")
    packages = as_committer.get_by_test_id(f"suggestion-{suggestion.pk}-packages")
    expect(packages.get_by_role("button", name="Ignore", exact=True)).to_be_visible()


@pytest.mark.django_db
def test_package_ignore_button_hidden_when_suggestion_rejected(
    live_server: LiveServer,
    as_committer: Page,
    suggestion_with_package: Callable[..., CVEDerivationClusterProposal],
) -> None:
    """Once a suggestion is rejected (frozen), packages can no longer be edited."""
    suggestion = suggestion_with_package(
        status=CVEDerivationClusterProposal.Status.REJECTED
    )
    as_committer.goto(live_server.url + SUGGESTION_DETAIL + f"/{suggestion.pk}")
    packages = as_committer.get_by_test_id(f"suggestion-{suggestion.pk}-packages")
    expect(packages.get_by_text(PACKAGE_ATTRIBUTE)).to_be_visible()
    expect(packages.get_by_role("button", name="Ignore", exact=True)).to_be_hidden()


@pytest.mark.django_db
def test_package_ignore_moves_to_ignored_section_and_logs_activity(
    live_server: LiveServer,
    as_committer: Page,
    suggestion_with_package: Callable[..., CVEDerivationClusterProposal],
) -> None:
    """Clicking Ignore hides the package among ignored ones
    and records an activity log entry."""
    suggestion = suggestion_with_package(
        status=CVEDerivationClusterProposal.Status.PENDING
    )
    as_committer.goto(live_server.url + SUGGESTION_DETAIL + f"/{suggestion.pk}")
    packages = as_committer.get_by_test_id(f"suggestion-{suggestion.pk}-packages")

    packages.get_by_role("button", name="Ignore", exact=True).click()

    expect(
        packages.get_by_role("button", name="Ignored (1)", exact=True)
    ).to_be_visible()
    packages.get_by_role("button", name="Ignored (").click()
    expect(packages.get_by_role("button", name="Restore")).to_be_visible()

    activity_log_toggle = as_committer.get_by_test_id(
        f"suggestion-{suggestion.pk}-activity-log-toggle"
    )
    activity_log_toggle.click()
    activity_log = as_committer.get_by_test_id(
        f"suggestion-{suggestion.pk}-activity-log"
    )
    expect(activity_log.get_by_text("ignored package", exact=False)).to_be_visible()


@pytest.mark.django_db
def test_package_restore_moves_back_to_active_section(
    live_server: LiveServer,
    as_committer: Page,
    suggestion_with_package: Callable[..., CVEDerivationClusterProposal],
) -> None:
    """Clicking Restore on an ignored package moves it back to the active list."""
    suggestion = suggestion_with_package(
        status=CVEDerivationClusterProposal.Status.PENDING
    )
    as_committer.goto(live_server.url + SUGGESTION_DETAIL + f"/{suggestion.pk}")
    packages = as_committer.get_by_test_id(f"suggestion-{suggestion.pk}-packages")

    packages.get_by_role("button", name="Ignore", exact=True).click()
    packages.get_by_role("button", name="Ignored (").click()
    expect(packages.get_by_role("button", name="Restore")).to_be_visible()

    packages.get_by_role("button", name="Restore").click()

    expect(packages.get_by_role("button", name="Ignore", exact=True)).to_be_visible()
    expect(
        packages.get_by_role("button", name="Ignored (0)", exact=True)
    ).to_be_visible()


@pytest.mark.django_db
def test_package_ignore_shows_error_toast_on_backend_mismatch(
    live_server: LiveServer,
    as_committer: Page,
    suggestion_with_package: Callable[..., CVEDerivationClusterProposal],
) -> None:
    """If the package was already ignored server-side (e.g. by another
    committer, or a stale tab) by the time the user clicks Ignore, the
    optimistic update is rolled back and an error message is shown."""
    suggestion = suggestion_with_package(
        status=CVEDerivationClusterProposal.Status.PENDING
    )
    as_committer.goto(live_server.url + SUGGESTION_DETAIL + f"/{suggestion.pk}")
    packages = as_committer.get_by_test_id(f"suggestion-{suggestion.pk}-packages")
    expect(packages.get_by_role("button", name="Ignore", exact=True)).to_be_visible()

    # Simulate a UI/backend mismatch
    suggestion.ignore_packages([PACKAGE_ATTRIBUTE])

    packages.get_by_role("button", name="Ignore", exact=True).click()

    expect(as_committer.get_by_text("Package already ignored")).to_be_visible()
    expect(
        as_committer.get_by_text("The suggestion might have been stale.", exact=False)
    ).to_be_visible()

    # The suggestion is supposed to have been refreshed so the package should be ignored now
    expect(
        packages.get_by_role("button", name="Ignored (1)", exact=True)
    ).to_be_visible()


@pytest.mark.django_db
def test_package_ignore_removes_solo_maintainer_from_active_list(
    live_server: LiveServer,
    as_committer: Page,
    make_drv: Callable[..., NixDerivation],
    make_maintainer: Callable[..., NixMaintainer],
    make_cached_suggestion: Callable[..., CVEDerivationClusterProposal],
) -> None:
    """Ignoring the only package a maintainer is associated with drops it from the active maintainers.
    Restoring the package brings it back."""
    solo_maintainer = make_maintainer(github_id=999, github="solo")
    other_maintainer = make_maintainer(github_id=998, github="other")
    drv1 = make_drv(pname=PACKAGE_ATTRIBUTE, maintainer=solo_maintainer)
    drv2 = make_drv(pname="package2", maintainer=other_maintainer)
    suggestion = make_cached_suggestion(
        status=CVEDerivationClusterProposal.Status.PENDING,
        drvs={
            drv1: ProvenanceFlags.PACKAGE_NAME_MATCH,
            drv2: ProvenanceFlags.PACKAGE_NAME_MATCH,
        },
    )
    as_committer.goto(live_server.url + SUGGESTION_DETAIL + f"/{suggestion.pk}")
    maintainers = as_committer.get_by_test_id(f"suggestion-{suggestion.pk}-maintainers")
    packages = as_committer.get_by_test_id(f"suggestion-{suggestion.pk}-packages")

    expect(maintainers.get_by_text(f"@{solo_maintainer.github}")).to_be_visible()
    expect(maintainers.get_by_text(f"@{other_maintainer.github}")).to_be_visible()

    package1_item = packages.get_by_role("listitem").filter(has_text=PACKAGE_ATTRIBUTE)
    package1_item.get_by_role("button", name="Ignore", exact=True).click()

    expect(maintainers.get_by_text(f"@{solo_maintainer.github}")).to_be_hidden()
    expect(maintainers.get_by_text(f"@{other_maintainer.github}")).to_be_visible()

    packages.get_by_role("button", name="Ignored (").click()
    package1_item = packages.get_by_role("listitem").filter(has_text=PACKAGE_ATTRIBUTE)
    package1_item.get_by_role("button", name="Restore").click()

    expect(maintainers.get_by_text(f"@{solo_maintainer.github}")).to_be_visible()
    expect(maintainers.get_by_text(f"@{other_maintainer.github}")).to_be_visible()


@pytest.mark.django_db
def test_package_restore_brings_back_maintainer_in_ignored_section_if_it_was_ignored(
    live_server: LiveServer,
    as_committer: Page,
    make_drv: Callable[..., NixDerivation],
    make_maintainer: Callable[..., NixMaintainer],
    make_cached_suggestion: Callable[..., CVEDerivationClusterProposal],
) -> None:
    """Regression test: a maintainer that was ignored, and later becomes an
    orphan (all its packages get ignored), must reappear among ignored
    maintainers — not "active" — once one of its packages is restored."""
    maintainer = make_maintainer(github_id=999, github="solo")
    drv1 = make_drv(pname=PACKAGE_ATTRIBUTE, maintainer=maintainer)
    drv2 = make_drv(pname="package2", maintainer=maintainer)
    suggestion = make_cached_suggestion(
        status=CVEDerivationClusterProposal.Status.PENDING,
        drvs={
            drv1: ProvenanceFlags.PACKAGE_NAME_MATCH,
            drv2: ProvenanceFlags.PACKAGE_NAME_MATCH,
        },
    )
    as_committer.goto(live_server.url + SUGGESTION_DETAIL + f"/{suggestion.pk}")
    maintainers = as_committer.get_by_test_id(f"suggestion-{suggestion.pk}-maintainers")
    packages = as_committer.get_by_test_id(f"suggestion-{suggestion.pk}-packages")

    # Ignore the maintainer while it still has active packages.
    maintainers.get_by_role("button", name="Ignore", exact=True).click()
    expect(
        maintainers.get_by_role("button", name="Ignored (1)", exact=True)
    ).to_be_visible()

    # Ignore both of its packages, making it an orphan: it disappears entirely.
    package1_item = packages.get_by_role("listitem").filter(has_text=PACKAGE_ATTRIBUTE)
    package1_item.get_by_role("button", name="Ignore", exact=True).click()
    expect(
        packages.get_by_role("button", name="Ignored (1)", exact=True)
    ).to_be_visible()
    packages.get_by_role("button", name="Ignored (").click()
    expect(
        packages.get_by_role("listitem")
        .filter(has_text=PACKAGE_ATTRIBUTE)
        .get_by_role("button", name="Restore")
    ).to_be_visible()

    package2_item = packages.get_by_role("listitem").filter(has_text="package2")
    package2_item.get_by_role("button", name="Ignore", exact=True).click()
    expect(
        packages.get_by_role("listitem")
        .filter(has_text="package2")
        .get_by_role("button", name="Restore")
    ).to_be_visible()

    # Both packages ignored: the maintainer is orphan, hidden from both the
    # active and ignored sections (the toggle to show ignored maintainers
    # counts no visible entries left).
    expect(maintainers.get_by_text(f"@{maintainer.github}")).to_be_hidden()
    expect(
        maintainers.get_by_role("button", name="Ignored (0)", exact=True)
    ).to_be_visible()

    # Restore one of the packages: the maintainer must reappear as ignored.
    ignored_package1_item = packages.get_by_role("listitem").filter(
        has_text=PACKAGE_ATTRIBUTE
    )
    ignored_package1_item.get_by_role("button", name="Restore").click()

    expect(
        maintainers.get_by_role("button", name="Ignored (1)", exact=True)
    ).to_be_visible()
    maintainers.get_by_role("button", name="Ignored (").click()
    ignored_maintainer_item = maintainers.get_by_role("listitem").filter(
        has_text=f"@{maintainer.github}"
    )
    expect(ignored_maintainer_item).to_be_visible()
    expect(
        ignored_maintainer_item.get_by_role("button", name="Restore")
    ).to_be_visible()


@pytest.mark.django_db
def test_package_ignore_from_list_updates_the_list_card(
    live_server: LiveServer,
    as_committer: Page,
    suggestion_with_package: Callable[..., CVEDerivationClusterProposal],
) -> None:
    suggestion = suggestion_with_package(
        status=CVEDerivationClusterProposal.Status.PENDING
    )
    as_committer.goto(live_server.url + SUGGESTION_LIST)
    card = as_committer.get_by_test_id(f"suggestion-{suggestion.pk}")
    packages = card.get_by_test_id(f"suggestion-{suggestion.pk}-packages")

    packages.get_by_role("button", name="Ignore", exact=True).click()

    expect(
        packages.get_by_role("button", name="Ignored (1)", exact=True)
    ).to_be_visible()
    packages.get_by_role("button", name="Ignored (").click()
    expect(packages.get_by_role("button", name="Restore")).to_be_visible()


GROUP_PACKAGE = "foo"
GROUP_ATTRIBUTES = ["foo", "pkgsStatic.foo"]
LONE_ATTRIBUTE = "bar"


@pytest.fixture
def suggestion_with_package_group(
    make_drv: Callable[..., NixDerivation],
    make_cached_suggestion: Callable[..., CVEDerivationClusterProposal],
) -> CVEDerivationClusterProposal:
    """
    Two attributes of the same package, and one attribute of another package.
    """
    drvs = [make_drv(pname=GROUP_PACKAGE, attribute=a) for a in GROUP_ATTRIBUTES]
    drvs.append(make_drv(pname=LONE_ATTRIBUTE))
    return make_cached_suggestion(
        status=CVEDerivationClusterProposal.Status.PENDING,
        drvs={drv: ProvenanceFlags.PACKAGE_NAME_MATCH for drv in drvs},
    )


def fold_toggle(page: Page, name: str) -> Locator:
    """
    Button to unfold a group of attributes.
    """
    return page.get_by_role(
        "button", name=f"attributes of package '{name}'", exact=False
    )


@pytest.mark.django_db
def test_package_group_folded_by_default(
    live_server: LiveServer,
    as_committer: Page,
    suggestion_with_package_group: CVEDerivationClusterProposal,
) -> None:
    """
    Attributes of the same package take one folded slot, which unfolds to the attributes.
    """
    suggestion = suggestion_with_package_group
    as_committer.goto(live_server.url + SUGGESTION_DETAIL + f"/{suggestion.pk}")
    packages = as_committer.get_by_test_id(f"suggestion-{suggestion.pk}-packages")

    expect(
        packages.get_by_role("heading", name=GROUP_PACKAGE, exact=True)
    ).to_be_visible()
    expect(packages.get_by_text("pkgsStatic.foo", exact=True)).to_be_hidden()
    # A package with a single attribute is a plain row.
    expect(
        packages.get_by_role("heading", name=LONE_ATTRIBUTE, exact=True)
    ).to_be_visible()
    expect(fold_toggle(as_committer, LONE_ATTRIBUTE)).to_have_count(0)
    expect(packages.get_by_text("(2)", exact=True)).to_be_visible()
    # One button per slot.
    expect(packages.get_by_role("button", name="Ignore", exact=True)).to_have_count(2)

    toggle = fold_toggle(as_committer, GROUP_PACKAGE)
    expect(toggle).to_have_attribute("aria-expanded", "false")
    toggle.click()
    expect(toggle).to_have_attribute("aria-expanded", "true")
    expect(packages.get_by_text("pkgsStatic.foo", exact=True)).to_be_visible()
    expect(packages.get_by_role("button", name="Ignore", exact=True)).to_have_count(4)

    toggle.click()
    expect(packages.get_by_text("pkgsStatic.foo", exact=True)).to_be_hidden()


@pytest.mark.django_db
def test_package_group_ignore_and_restore_all(
    live_server: LiveServer,
    as_committer: Page,
    suggestion_with_package_group: CVEDerivationClusterProposal,
) -> None:
    """
    Ignoring a group ignores all its attributes, restoring it restores them all.
    """
    suggestion = suggestion_with_package_group
    as_committer.goto(live_server.url + SUGGESTION_DETAIL + f"/{suggestion.pk}")
    packages = as_committer.get_by_test_id(f"suggestion-{suggestion.pk}-packages")
    group = packages.get_by_role("listitem").filter(
        has=fold_toggle(as_committer, GROUP_PACKAGE)
    )

    with saved(as_committer):
        group.get_by_role("button", name="Ignore", exact=True).click()

    expect(
        packages.get_by_role("button", name="Ignored (2)", exact=True)
    ).to_be_visible()
    expect(group).to_be_hidden()
    # The server applied it too.
    as_committer.reload()
    expect(
        packages.get_by_role("button", name="Ignored (2)", exact=True)
    ).to_be_visible()

    packages.get_by_role("button", name="Ignored (").click()
    expect(group.get_by_text("(2)", exact=True)).to_be_visible()
    with saved(as_committer):
        group.get_by_role("button", name="Restore", exact=True).first.click()

    expect(
        packages.get_by_role("button", name="Ignored (0)", exact=True)
    ).to_be_visible()
    as_committer.reload()
    expect(
        packages.get_by_role("button", name="Ignored (0)", exact=True)
    ).to_be_visible()


@pytest.mark.django_db
def test_package_group_partially_ignored(
    live_server: LiveServer,
    as_committer: Page,
    suggestion_with_package_group: CVEDerivationClusterProposal,
) -> None:
    """
    Ignoring one attribute of a group leaves the group active.
    Ignoring the group then ignores only the remaining attributes.
    """
    suggestion = suggestion_with_package_group
    as_committer.goto(live_server.url + SUGGESTION_DETAIL + f"/{suggestion.pk}")
    packages = as_committer.get_by_test_id(f"suggestion-{suggestion.pk}-packages")
    group = packages.get_by_role("listitem").filter(
        has=fold_toggle(as_committer, GROUP_PACKAGE)
    )

    fold_toggle(as_committer, GROUP_PACKAGE).click()
    with saved(as_committer):
        group.get_by_role("listitem").filter(has_text="pkgsStatic.foo").get_by_role(
            "button", name="Ignore", exact=True
        ).click()

    expect(
        packages.get_by_role("button", name="Ignored (1)", exact=True)
    ).to_be_visible()
    expect(group.get_by_text("(1 of 2)", exact=True)).to_be_visible()
    # Ignored attributes are hidden in the unfolded group, like ignored slots.
    expect(group.get_by_text("pkgsStatic.foo", exact=True)).to_be_hidden()

    with saved(as_committer):
        group.get_by_role("button", name="Ignore", exact=True).first.click()

    expect(
        packages.get_by_role("button", name="Ignored (2)", exact=True)
    ).to_be_visible()
    expect(as_committer.get_by_text("already ignored", exact=False)).to_be_hidden()
    as_committer.reload()
    expect(
        packages.get_by_role("button", name="Ignored (2)", exact=True)
    ).to_be_visible()


@pytest.fixture
def suggestion_with_inconsistent_package_group(
    make_drv: Callable[..., NixDerivation],
    make_cached_suggestion: Callable[..., CVEDerivationClusterProposal],
) -> CVEDerivationClusterProposal:
    """
    Two attributes of the same package with different versions.
    """
    drvs = [
        make_drv(pname=GROUP_PACKAGE, attribute=attribute, version=version)
        for attribute, version in zip(GROUP_ATTRIBUTES, ["1.0", "2.0"], strict=True)
    ]
    return make_cached_suggestion(
        status=CVEDerivationClusterProposal.Status.PENDING,
        drvs={drv: ProvenanceFlags.PACKAGE_NAME_MATCH for drv in drvs},
    )


@pytest.mark.django_db
def test_package_group_consistent_versions_on_group(
    live_server: LiveServer,
    as_committer: Page,
    suggestion_with_package_group: CVEDerivationClusterProposal,
) -> None:
    """
    When all attributes of a package have the same versions, they are shown once for the group.
    """
    suggestion = suggestion_with_package_group
    as_committer.goto(live_server.url + SUGGESTION_DETAIL + f"/{suggestion.pk}")
    packages = as_committer.get_by_test_id(f"suggestion-{suggestion.pk}-packages")
    group = packages.get_by_role("listitem").filter(
        has=fold_toggle(as_committer, GROUP_PACKAGE)
    )

    expect(group.get_by_text("1.0", exact=True)).to_have_count(1)
    expect(group.get_by_text("1.0", exact=True)).to_be_visible()

    fold_toggle(as_committer, GROUP_PACKAGE).click()
    expect(packages.get_by_text("pkgsStatic.foo", exact=True)).to_be_visible()
    expect(group.get_by_text("1.0", exact=True)).to_have_count(1)


@pytest.mark.django_db
def test_package_group_inconsistent_versions_per_attribute(
    live_server: LiveServer,
    as_committer: Page,
    suggestion_with_inconsistent_package_group: CVEDerivationClusterProposal,
) -> None:
    """
    When attributes of a package have different versions, each attribute shows its own.
    """
    suggestion = suggestion_with_inconsistent_package_group
    as_committer.goto(live_server.url + SUGGESTION_DETAIL + f"/{suggestion.pk}")
    packages = as_committer.get_by_test_id(f"suggestion-{suggestion.pk}-packages")
    group = packages.get_by_role("listitem").filter(
        has=fold_toggle(as_committer, GROUP_PACKAGE)
    )

    expect(
        packages.get_by_role("heading", name=GROUP_PACKAGE, exact=True)
    ).to_be_visible()
    expect(group.get_by_text("1.0", exact=True)).to_be_hidden()
    expect(group.get_by_text("2.0", exact=True)).to_be_hidden()

    fold_toggle(as_committer, GROUP_PACKAGE).click()
    for attribute, version in zip(GROUP_ATTRIBUTES, ["1.0", "2.0"], strict=True):
        attribute_item = group.get_by_role("listitem").filter(
            has=as_committer.get_by_role("heading", name=attribute, exact=True)
        )
        expect(attribute_item.get_by_text(version, exact=True)).to_be_visible()


@pytest.fixture
def extra_package(make_drv: Callable[..., NixDerivation]) -> NixDerivation:
    """A derivation the matcher did not link to the suggestion."""
    drv = make_drv(pname="extra")
    cluster_packages(NixDerivation.objects.filter(pk=drv.pk))
    return drv


@pytest.mark.django_db
def test_package_add_form_hidden_for_anonymous(
    live_server: LiveServer,
    page: Page,
    suggestion_with_package: Callable[..., CVEDerivationClusterProposal],
) -> None:
    suggestion = suggestion_with_package()
    page.goto(live_server.url + SUGGESTION_DETAIL + f"/{suggestion.pk}")
    packages = page.get_by_test_id(f"suggestion-{suggestion.pk}-packages")
    expect(packages.get_by_text(PACKAGE_ATTRIBUTE, exact=True)).to_be_visible()
    expect(packages.get_by_placeholder("Attribute path")).to_be_hidden()


@pytest.mark.django_db
def test_package_add_and_delete(
    live_server: LiveServer,
    as_committer: Page,
    suggestion_with_package: Callable[..., CVEDerivationClusterProposal],
    extra_package: NixDerivation,
) -> None:
    """A committer can add a package the matcher missed, and delete it again."""
    suggestion = suggestion_with_package()
    as_committer.goto(live_server.url + SUGGESTION_DETAIL + f"/{suggestion.pk}")
    packages = as_committer.get_by_test_id(f"suggestion-{suggestion.pk}-packages")

    packages.get_by_placeholder("Attribute path").fill(extra_package.attribute)
    packages.get_by_role("button", name="Add").click()

    expect(packages.get_by_text(extra_package.attribute, exact=True)).to_be_visible()
    expect(packages.get_by_role("button", name="Delete")).to_be_visible()

    activity_log_toggle = as_committer.get_by_test_id(
        f"suggestion-{suggestion.pk}-activity-log-toggle"
    )
    activity_log_toggle.click()
    activity_log = as_committer.get_by_test_id(
        f"suggestion-{suggestion.pk}-activity-log"
    )
    expect(activity_log.get_by_text("added package", exact=False)).to_be_visible()

    packages.get_by_role("button", name="Delete").click()
    expect(packages.get_by_text(extra_package.attribute, exact=True)).to_be_hidden()
    expect(packages.get_by_text(PACKAGE_ATTRIBUTE, exact=True)).to_be_visible()


@pytest.mark.django_db
def test_package_add_unknown_attribute_shows_inline_error(
    live_server: LiveServer,
    as_committer: Page,
    suggestion_with_package: Callable[..., CVEDerivationClusterProposal],
) -> None:
    suggestion = suggestion_with_package()
    as_committer.goto(live_server.url + SUGGESTION_DETAIL + f"/{suggestion.pk}")
    packages = as_committer.get_by_test_id(f"suggestion-{suggestion.pk}-packages")

    packages.get_by_placeholder("Attribute path").fill("does-not-exist")
    packages.get_by_role("button", name="Add").click()

    expect(packages.get_by_text("Not in any tracked channel")).to_be_visible()


@pytest.mark.django_db
def test_package_added_to_group_is_deleted_not_ignored(
    live_server: LiveServer,
    as_committer: Page,
    suggestion_with_package_group: CVEDerivationClusterProposal,
    make_drv: Callable[..., NixDerivation],
) -> None:
    """
    An attribute added to a group keeps its own delete button, and ignoring the group leaves it out.
    """
    suggestion = suggestion_with_package_group
    added = make_drv(pname=GROUP_PACKAGE, attribute="pkgsMusl.foo")
    suggestion.add_packages([added.attribute])
    as_committer.goto(live_server.url + SUGGESTION_DETAIL + f"/{suggestion.pk}")
    packages = as_committer.get_by_test_id(f"suggestion-{suggestion.pk}-packages")
    group = packages.get_by_role("listitem").filter(
        has=fold_toggle(as_committer, GROUP_PACKAGE)
    )
    expect(group.get_by_text("(3)", exact=True)).to_be_visible()

    group.get_by_role("button", name="Ignore", exact=True).first.click()

    expect(
        packages.get_by_role("button", name="Ignored (2)", exact=True)
    ).to_be_visible()
    expect(group.get_by_text("(1 of 3)", exact=True)).to_be_visible()
    # The group still holds an active package, the added one, so it doesn't fade like ignored ones.
    expect(group.locator("[class*='faded']")).to_have_count(0)
    fold_toggle(as_committer, GROUP_PACKAGE).click()
    expect(
        group.get_by_role("listitem")
        .filter(has_text=added.attribute)
        .get_by_role("button", name="Delete", exact=True)
    ).to_be_visible()


@pytest.mark.django_db
def test_unavailable_added_package_can_be_deleted(
    live_server: LiveServer,
    as_committer: Page,
    suggestion_with_package: Callable[..., CVEDerivationClusterProposal],
    extra_package: NixDerivation,
) -> None:
    """An added package that is in no tracked channel has no data, but is still listed."""
    suggestion = suggestion_with_package()
    suggestion.add_packages([extra_package.attribute])
    # As after a refresh that no longer finds the attribute in any tracked channel.
    suggestion.derivationclusterproposallink_set.manual().delete()
    cache_suggestion(suggestion)

    as_committer.goto(live_server.url + SUGGESTION_DETAIL + f"/{suggestion.pk}")
    packages = as_committer.get_by_test_id(f"suggestion-{suggestion.pk}-packages")
    expect(packages.get_by_text("Not in any tracked channel")).to_be_visible()
    expect(packages.get_by_text(extra_package.attribute, exact=True)).to_be_visible()

    packages.get_by_role("button", name="Delete").click()
    expect(packages.get_by_text(extra_package.attribute, exact=True)).to_be_hidden()


TOO_MANY_MATCHES_NOTICE = "Too many packages matched this CVE to list them"


@pytest.mark.django_db
def test_too_many_matches_notice_shown_to_anonymous(
    live_server: LiveServer,
    page: Page,
    make_cached_suggestion: Callable[..., CVEDerivationClusterProposal],
) -> None:
    """A suggestion with too many matches shows a notice in place of its packages."""
    suggestion = make_cached_suggestion(
        drvs={}, too_many_matches_count=1234, too_many_matches_limit=100
    )
    page.goto(live_server.url + SUGGESTION_DETAIL + f"/{suggestion.pk}")
    packages = page.get_by_test_id(f"suggestion-{suggestion.pk}-packages")
    expect(packages.get_by_text(TOO_MANY_MATCHES_NOTICE)).to_be_visible()


@pytest.mark.django_db
def test_too_many_matches_notice_absent_otherwise(
    live_server: LiveServer,
    page: Page,
    suggestion_with_package: Callable[..., CVEDerivationClusterProposal],
) -> None:
    suggestion = suggestion_with_package()
    page.goto(live_server.url + SUGGESTION_DETAIL + f"/{suggestion.pk}")
    packages = page.get_by_test_id(f"suggestion-{suggestion.pk}-packages")
    expect(packages.get_by_text(PACKAGE_ATTRIBUTE, exact=True)).to_be_visible()
    expect(packages.get_by_text(TOO_MANY_MATCHES_NOTICE)).to_be_hidden()


@pytest.mark.django_db
def test_too_many_matches_add_package_then_accept(
    live_server: LiveServer,
    as_committer: Page,
    make_cached_suggestion: Callable[..., CVEDerivationClusterProposal],
    extra_package: NixDerivation,
) -> None:
    """A triager adds the affected package by hand, then accepts the suggestion."""
    suggestion = make_cached_suggestion(
        drvs={}, too_many_matches_count=1234, too_many_matches_limit=100
    )
    as_committer.goto(live_server.url + SUGGESTION_DETAIL + f"/{suggestion.pk}")
    packages = as_committer.get_by_test_id(f"suggestion-{suggestion.pk}-packages")
    expect(packages.get_by_text(TOO_MANY_MATCHES_NOTICE)).to_be_visible()

    packages.get_by_placeholder("Attribute path").fill(extra_package.attribute)
    packages.get_by_role("button", name="Add").click()
    expect(packages.get_by_text(extra_package.attribute, exact=True)).to_be_visible()

    actions = as_committer.get_by_test_id(f"suggestion-{suggestion.pk}-status-actions")
    actions.get_by_role("button", name="Accept").click()
    expect(as_committer.get_by_text("Accepted")).to_be_visible()
    expect(packages.get_by_text(extra_package.attribute, exact=True)).to_be_visible()


@pytest.mark.django_db
def test_too_many_matches_dismiss(
    live_server: LiveServer,
    as_committer: Page,
    make_cached_suggestion: Callable[..., CVEDerivationClusterProposal],
) -> None:
    suggestion = make_cached_suggestion(
        drvs={}, too_many_matches_count=1234, too_many_matches_limit=100
    )
    as_committer.goto(live_server.url + SUGGESTION_DETAIL + f"/{suggestion.pk}")
    actions = as_committer.get_by_test_id(f"suggestion-{suggestion.pk}-status-actions")

    actions.get_by_role("button", name="Dismiss").click()
    as_committer.get_by_role("menuitem", name="Not in nixpkgs").click()

    expect(as_committer.get_by_text("Dismissed")).to_be_visible()
