from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import pgtrigger
import pytest
from django.utils import timezone
from freezegun import freeze_time

from shared.cache_suggestions import cache_suggestion
from shared.models import CVEDerivationClusterProposalStatusEvent  # type: ignore
from shared.models.cve import Container
from shared.models.issue import EventType as E
from shared.models.issue import GitHubEvent, GitHubItem, IssueStatus, NixpkgsIssue
from shared.models.linkage import CVEDerivationClusterProposal
from shared.models.nix_evaluation import NixMaintainer

BEFORE = datetime(2026, 3, 3, 12, tzinfo=UTC)
AFTER = datetime(2026, 3, 10, 12, 34, 56, 123456, tzinfo=UTC)
MICROSECOND = timedelta(microseconds=1)
PACKAGE = "foo"
REFERENCE = "https://example.org/advisory"


@contextmanager
def recorded_at(when: datetime) -> Iterator[None]:
    """
    Record everything done in the block at the given time.
    The database dates status changes of suggestions itself, at the start of the transaction that spans the whole test, and a frozen clock does not change that.
    So the status changes made in the block are dated afterwards.
    """
    earlier = list(
        CVEDerivationClusterProposalStatusEvent.objects.values_list("pk", flat=True)
    )
    with freeze_time(when):
        yield
    with pgtrigger.ignore("shared.CVEDerivationClusterProposalStatusEvent:append_only"):
        CVEDerivationClusterProposalStatusEvent.objects.exclude(pk__in=earlier).update(
            pgh_created_at=when
        )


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
        ignore_package,
        ignore_maintainer,
        ignore_reference,
        close_github_issue,
        merge_pull_request,
    ],
)
def test_issue_changed_since(
    make_issue_with_events: Callable[[], NixpkgsIssue],
    make_issue: Callable[..., NixpkgsIssue],
    make_container: Callable[..., Container],
    change: Callable[[NixpkgsIssue], None],
) -> None:
    """
    A change counts from the exact instant it was recorded, and only for the issue it belongs to.
    """
    with recorded_at(BEFORE):
        issue = make_issue_with_events()
        unrelated = make_issue(container=make_container(cve_id="CVE-2026-2222"))
    with recorded_at(AFTER):
        change(issue)

    with timezone.override("America/Los_Angeles"):
        assert changed_since(issue, AFTER - MICROSECOND)
        assert changed_since(issue, AFTER)
        assert not changed_since(issue, AFTER + MICROSECOND)
        assert not changed_since(unrelated, BEFORE + MICROSECOND)


def test_issue_changed_since_status_change(
    make_cached_suggestion: Callable[..., CVEDerivationClusterProposal],
    make_issue: Callable[..., NixpkgsIssue],
    make_container: Callable[..., Container],
) -> None:
    """
    A status change of a suggestion counts from when the database recorded it.
    """
    with recorded_at(BEFORE):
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

    assert published > BEFORE
    assert changed_since(issue, published)
    assert not changed_since(issue, published + MICROSECOND)
    assert not changed_since(unrelated, BEFORE + MICROSECOND)


def test_issue_changed_since_overlay_removed(
    make_issue_with_events: Callable[[], NixpkgsIssue],
) -> None:
    """
    Restoring an ignored package of a published suggestion counts, though the overlay that recorded the ignore is gone and the issue itself was not edited.
    """
    with recorded_at(BEFORE):
        issue = make_issue_with_events()
        suggestion = issue.suggestions.get()
        suggestion.ignore_packages([PACKAGE])
    with recorded_at(AFTER):
        suggestion.restore_packages([PACKAGE])

    assert suggestion.status == CVEDerivationClusterProposal.Status.PUBLISHED
    assert not suggestion.package_overlays.exists()
    issue.refresh_from_db()
    assert issue.updated_at == BEFORE
    assert changed_since(issue, AFTER)


def test_issue_not_changed_by_cache_rebuild(
    make_issue_with_events: Callable[[], NixpkgsIssue],
) -> None:
    """
    Rebuilding the cached data of a suggestion is no activity, so it does not count.
    """
    with recorded_at(BEFORE):
        issue = make_issue_with_events()
    with freeze_time(AFTER):
        cache_suggestion(issue.suggestions.get())

    assert not changed_since(issue, AFTER)


@pytest.mark.parametrize("kind", [GitHubItem.Kind.ISSUE, GitHubItem.Kind.PULL_REQUEST])
def test_issue_changed_since_event_recorded(
    make_issue_with_events: Callable[[], NixpkgsIssue], kind: GitHubItem.Kind
) -> None:
    """
    GitHub events count when recorded here, even if they happened earlier.
    """
    with recorded_at(BEFORE):
        issue = make_issue_with_events()
    item = GitHubItem.objects.get(kind=kind)
    with freeze_time(AFTER):
        item.add_events(
            [
                GitHubEvent(
                    event_type=E.ISSUE_COMPLETED
                    if kind == GitHubItem.Kind.ISSUE
                    else E.PULL_REQUEST_MERGED,
                    occurred_at=BEFORE + timedelta(hours=1),
                )
            ]
        )

    assert changed_since(issue, AFTER)


def test_unchanged_issue_not_changed_since(
    make_issue_with_events: Callable[[], NixpkgsIssue],
) -> None:
    """
    An issue nothing happened to only counts from the instant it was last changed.
    """
    with recorded_at(BEFORE):
        issue = make_issue_with_events()

    assert changed_since(issue, BEFORE)
    assert not changed_since(issue, BEFORE + MICROSECOND)
