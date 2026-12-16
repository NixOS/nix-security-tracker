from collections.abc import Callable
from datetime import datetime, timedelta

import pytest
from django.db import connection
from django.utils import timezone
from freezegun import freeze_time
from pytest_mock import MockerFixture

from shared.cache_suggestions import cache_suggestion
from shared.models import CVEDerivationClusterProposalStatusEvent  # type: ignore
from shared.models.cve import Container
from shared.models.issue import EventType as E
from shared.models.issue import GitHubEvent, GitHubItem, IssueStatus, NixpkgsIssue
from shared.models.linkage import CVEDerivationClusterProposal
from shared.models.nix_evaluation import NixMaintainer

MICROSECOND = timedelta(microseconds=1)
PACKAGE = "foo"
REFERENCE = "https://example.org/advisory"

# FIXME(@fricklerhandwerk): We currently don't allow changing published issues, but may want to in the future.
published_issues_are_immutable = pytest.mark.skip(
    reason="changing published issues is currently not allowed"
)


@pytest.fixture
def before(db: None) -> datetime:
    """
    A time after the start of the transaction that spans the test.
    The database dates status changes of suggestions itself, at the start of that transaction, which a frozen clock does not change.
    So everything recorded at or after this time is the test's own doing.
    """
    with connection.cursor() as cursor:
        cursor.execute("SELECT now()")
        row = cursor.fetchone()
    assert row is not None
    return row[0] + timedelta(days=1)


@pytest.fixture
def after(before: datetime) -> datetime:
    return before + timedelta(days=7)


@pytest.fixture
def make_issue_with_events(
    make_issue: Callable[..., NixpkgsIssue],
    make_container: Callable[..., Container],
    make_github_item: Callable[..., GitHubItem],
) -> Callable[[], NixpkgsIssue]:
    """
    An issue with a URL reference, a GitHub issue and a closing pull request.
    """

    def wrapped() -> NixpkgsIssue:
        issue = make_issue(
            container=make_container(
                cve_id="CVE-2026-1111", references=[("Advisory", REFERENCE, [])]
            )
        )
        github_issue = make_github_item(1, GitHubItem.Kind.ISSUE, E.ISSUE_OPENED)
        issue.github_items.add(github_issue)
        pull_request = make_github_item(
            2, GitHubItem.Kind.PULL_REQUEST, E.PULL_REQUEST_OPENED
        )
        pull_request.closes.create(issue=github_issue)
        return issue

    return wrapped


def changed_since(issue: NixpkgsIssue, since: datetime) -> bool:
    return 1 == NixpkgsIssue.objects.changed_since(since).filter(pk=issue.pk).count()


def edit_issue(issue: NixpkgsIssue) -> None:
    issue.status = IssueStatus.WONTFIX
    issue.save()


def ignore_package(issue: NixpkgsIssue) -> None:
    issue.suggestions.get().ignore_packages([PACKAGE])


def ignore_maintainer(issue: NixpkgsIssue) -> None:
    issue.suggestions.get().ignore_maintainer(NixMaintainer.objects.get().github_id)


def ignore_reference(issue: NixpkgsIssue) -> None:
    issue.suggestions.get().ignore_reference(REFERENCE)


def close_github_issue(issue: NixpkgsIssue) -> None:
    github_issue = issue.github_items.get()
    github_issue.add_events(
        [GitHubEvent(event_type=E.ISSUE_COMPLETED, occurred_at=timezone.now())]
    )


def merge_pull_request(issue: NixpkgsIssue) -> None:
    pull_request = GitHubItem.objects.get(closes__issue__nixpkgs_issues=issue)
    pull_request.add_events(
        [GitHubEvent(event_type=E.PULL_REQUEST_MERGED, occurred_at=timezone.now())]
    )


@pytest.mark.parametrize(
    "change",
    [
        edit_issue,
        pytest.param(ignore_package, marks=published_issues_are_immutable),
        pytest.param(ignore_maintainer, marks=published_issues_are_immutable),
        pytest.param(ignore_reference, marks=published_issues_are_immutable),
        close_github_issue,
        merge_pull_request,
    ],
)
def test_issue_changed_since(
    make_issue_with_events: Callable[[], NixpkgsIssue],
    make_issue: Callable[..., NixpkgsIssue],
    make_container: Callable[..., Container],
    change: Callable[[NixpkgsIssue], None],
    before: datetime,
    after: datetime,
) -> None:
    """
    A change counts from the exact instant it was recorded, and only for the issue it belongs to.
    """
    with freeze_time(before):
        issue = make_issue_with_events()
        unrelated = make_issue(container=make_container(cve_id="CVE-2026-2222"))
    with freeze_time(after):
        change(issue)

    with timezone.override("America/Los_Angeles"):
        assert changed_since(issue, after - MICROSECOND)
        assert changed_since(issue, after)
        assert not changed_since(issue, after + MICROSECOND)
        assert not changed_since(unrelated, before + MICROSECOND)


@published_issues_are_immutable
@pytest.mark.django_db(transaction=True)
def test_issue_changed_since_status_change(
    make_cached_suggestion: Callable[..., CVEDerivationClusterProposal],
    make_issue: Callable[..., NixpkgsIssue],
    make_container: Callable[..., Container],
) -> None:
    """
    A status change of a suggestion counts from when the database recorded it.
    The database dates status changes at the start of their transaction, so this test commits each step to tell them apart.
    """
    suggestion = make_cached_suggestion(
        status=CVEDerivationClusterProposal.Status.ACCEPTED
    )
    issue = NixpkgsIssue.create_nixpkgs_issue([suggestion], "Issue title")
    unrelated = make_issue(container=make_container(cve_id="CVE-2026-2222"))

    CVEDerivationClusterProposal.objects.filter(pk=suggestion.pk).update(
        status=CVEDerivationClusterProposal.Status.PUBLISHED
    )
    published = (
        CVEDerivationClusterProposalStatusEvent.objects.filter(pgh_obj=suggestion)
        .latest("pgh_created_at")
        .pgh_created_at
    )

    assert changed_since(issue, published)
    assert not changed_since(issue, published + MICROSECOND)
    assert not changed_since(unrelated, published)


def test_issue_changed_since_published(
    make_cached_suggestion: Callable[..., CVEDerivationClusterProposal],
    mocker: MockerFixture,
    before: datetime,
    after: datetime,
) -> None:
    """
    A published issue counts from the end of its publication, however long GitHub took, since it only becomes visible then.
    """
    suggestion = make_cached_suggestion(
        status=CVEDerivationClusterProposal.Status.ACCEPTED
    )
    with freeze_time(before) as clock:

        def create_gh_issue(*args: object, **kwargs: object) -> object:
            clock.move_to(after)
            return mocker.Mock(number=1234)

        mocker.patch("shared.github.create_gh_issue", side_effect=create_gh_issue)
        issue = NixpkgsIssue.publish_suggestions([suggestion], "Issue title")

    assert changed_since(issue, after)


@published_issues_are_immutable
def test_issue_changed_since_overlay_removed(
    make_issue_with_events: Callable[[], NixpkgsIssue],
    before: datetime,
    after: datetime,
) -> None:
    """
    Restoring an ignored package of a published suggestion counts, though the overlay that recorded the ignore is gone and the issue itself was not edited.
    """
    with freeze_time(before):
        issue = make_issue_with_events()
        suggestion = issue.suggestions.get()
        suggestion.ignore_packages([PACKAGE])
    with freeze_time(after):
        suggestion.restore_packages([PACKAGE])

    assert suggestion.status == CVEDerivationClusterProposal.Status.PUBLISHED
    assert not suggestion.package_overlays.exists()
    issue.refresh_from_db()
    assert issue.updated_at == before
    assert changed_since(issue, after)


def test_issue_not_changed_by_cache_rebuild(
    make_issue_with_events: Callable[[], NixpkgsIssue],
    before: datetime,
    after: datetime,
) -> None:
    """
    Rebuilding the cached data of a suggestion is no activity, so it does not count.
    """
    with freeze_time(before):
        issue = make_issue_with_events()
    with freeze_time(after):
        cache_suggestion(issue.suggestions.get())

    assert not changed_since(issue, after)


@pytest.mark.parametrize("kind", [GitHubItem.Kind.ISSUE, GitHubItem.Kind.PULL_REQUEST])
def test_issue_changed_since_event_recorded(
    make_issue_with_events: Callable[[], NixpkgsIssue],
    kind: GitHubItem.Kind,
    before: datetime,
    after: datetime,
) -> None:
    """
    GitHub events count when recorded here, even if they happened earlier.
    """
    with freeze_time(before):
        issue = make_issue_with_events()
    item = GitHubItem.objects.get(kind=kind)
    with freeze_time(after):
        item.add_events(
            [
                GitHubEvent(
                    event_type=E.ISSUE_COMPLETED
                    if kind == GitHubItem.Kind.ISSUE
                    else E.PULL_REQUEST_MERGED,
                    occurred_at=before + timedelta(hours=1),
                )
            ]
        )

    assert changed_since(issue, after)


def test_unchanged_issue_not_changed_since(
    make_issue_with_events: Callable[[], NixpkgsIssue],
    before: datetime,
) -> None:
    """
    An issue nothing happened to only counts from the instant it was last changed.
    """
    with freeze_time(before):
        issue = make_issue_with_events()

    assert changed_since(issue, before)
    assert not changed_since(issue, before + MICROSECOND)
