from collections.abc import Callable
from contextlib import AbstractContextManager
from datetime import UTC, datetime, timedelta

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

LAST_WEEK = datetime(2026, 3, 3, 12, tzinfo=UTC)
SINCE = datetime(2026, 3, 10, 12, 34, 56, 123456, tzinfo=UTC)
PACKAGE = "foo"
REFERENCE = "https://example.org/advisory"

RecordedAt = Callable[[datetime], AbstractContextManager[None]]


@pytest.fixture
def issue_from_last_week(
    make_issue: Callable[..., NixpkgsIssue],
    make_container: Callable[..., Container],
    make_github_item: Callable[..., GitHubItem],
    recorded_at: RecordedAt,
) -> NixpkgsIssue:
    """
    An issue with a GitHub issue and a closing pull request, all recorded last week.
    """
    with recorded_at(LAST_WEEK):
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


@pytest.fixture
def unrelated_issue(
    make_issue: Callable[..., NixpkgsIssue],
    make_container: Callable[..., Container],
    recorded_at: RecordedAt,
) -> NixpkgsIssue:
    with recorded_at(LAST_WEEK):
        return make_issue(container=make_container(cve_id="CVE-2026-2222"))


def changed_since(issue: NixpkgsIssue, since: datetime) -> bool:
    matches = NixpkgsIssue.objects.changed_since(since).filter(pk=issue.pk).count()
    assert matches <= 1
    return matches == 1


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
@pytest.mark.parametrize(
    "instant, included",
    [(SINCE - timedelta(microseconds=1), False), (SINCE, True)],
)
def test_issue_changed_since(
    issue_from_last_week: NixpkgsIssue,
    unrelated_issue: NixpkgsIssue,
    change: Callable[[NixpkgsIssue], None],
    instant: datetime,
    included: bool,
    recorded_at: RecordedAt,
) -> None:
    """
    Changes count from the exact instant and only for the issue they belong to.
    """
    with recorded_at(instant):
        change(issue_from_last_week)

    with timezone.override("America/Los_Angeles"):
        assert changed_since(issue_from_last_week, SINCE) is included
        assert not changed_since(
            issue_from_last_week, SINCE + timedelta(microseconds=1)
        )
        assert not changed_since(unrelated_issue, SINCE)


def test_issue_changed_since_status_change(
    make_cached_suggestion: Callable[..., CVEDerivationClusterProposal],
    unrelated_issue: NixpkgsIssue,
    recorded_at: RecordedAt,
) -> None:
    """
    A status change of a suggestion counts from when the database recorded it.
    """
    with recorded_at(LAST_WEEK):
        suggestion = make_cached_suggestion(
            status=CVEDerivationClusterProposal.Status.ACCEPTED
        )
        issue = NixpkgsIssue.create_nixpkgs_issue([suggestion], "Issue title")

    CVEDerivationClusterProposal.objects.filter(pk=suggestion.pk).update(
        status=CVEDerivationClusterProposal.Status.PUBLISHED
    )
    published = (
        CVEDerivationClusterProposalStatusEvent.objects.filter(pgh_obj=suggestion)
        .latest("pgh_created_at")
        .pgh_created_at
    )

    assert published > LAST_WEEK
    assert changed_since(issue, published)
    assert not changed_since(issue, published + timedelta(microseconds=1))
    assert not changed_since(unrelated_issue, LAST_WEEK + timedelta(microseconds=1))


def test_issue_changed_since_overlay_removed(
    issue_from_last_week: NixpkgsIssue,
    recorded_at: RecordedAt,
) -> None:
    """
    Restoring an ignored package counts, even though the overlay that recorded the ignore is gone.
    """
    suggestion = issue_from_last_week.suggestions.get()
    with recorded_at(LAST_WEEK):
        suggestion.ignore_packages([PACKAGE])
    with recorded_at(SINCE):
        suggestion.restore_packages([PACKAGE])

    assert not suggestion.package_overlays.exists()
    assert changed_since(issue_from_last_week, SINCE)


def test_issue_not_changed_by_cache_rebuild(
    issue_from_last_week: NixpkgsIssue,
) -> None:
    """
    Rebuilding the cached data of a suggestion is no activity, so it does not count.
    """
    with freeze_time(SINCE):
        cache_suggestion(issue_from_last_week.suggestions.get())

    assert not changed_since(issue_from_last_week, SINCE)


@pytest.mark.parametrize("kind", [GitHubItem.Kind.ISSUE, GitHubItem.Kind.PULL_REQUEST])
def test_issue_changed_since_event_recorded(
    issue_from_last_week: NixpkgsIssue, kind: GitHubItem.Kind
) -> None:
    """
    GitHub events count when recorded here, even if they happened earlier.
    """
    item = GitHubItem.objects.get(kind=kind)
    with freeze_time(SINCE):
        item.add_events(
            [
                GitHubEvent(
                    event_type=E.ISSUE_COMPLETED
                    if kind == GitHubItem.Kind.ISSUE
                    else E.PULL_REQUEST_MERGED,
                    occurred_at=LAST_WEEK + timedelta(hours=1),
                )
            ]
        )

    assert changed_since(issue_from_last_week, SINCE)


def test_unchanged_issue_not_changed_since(
    issue_from_last_week: NixpkgsIssue,
) -> None:
    """
    An issue nothing happened to only counts from the instant it was last changed.
    """
    assert changed_since(issue_from_last_week, LAST_WEEK)
    assert not changed_since(issue_from_last_week, SINCE)
