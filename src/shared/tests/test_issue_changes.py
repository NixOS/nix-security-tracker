from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import pytest
from django.utils import timezone
from freezegun import freeze_time

from shared.cache_suggestions import cache_suggestion
from shared.models.cve import Container
from shared.models.issue import EventType as E
from shared.models.issue import GitHubEvent, GitHubItem, IssueStatus, NixpkgsIssue

LAST_WEEK = datetime(2026, 3, 3, 12, tzinfo=UTC)
SINCE = datetime(2026, 3, 10, 12, 34, 56, 123456, tzinfo=UTC)


@pytest.fixture
def issue_from_last_week(
    make_issue: Callable[..., NixpkgsIssue],
    make_github_item: Callable[..., GitHubItem],
) -> NixpkgsIssue:
    """
    An issue with a GitHub issue and a closing pull request, all recorded last week.
    """
    with freeze_time(LAST_WEEK):
        issue = make_issue()
        github_issue = make_github_item(1, GitHubItem.Kind.ISSUE, E.ISSUE_OPENED)
        issue.github_items.add(github_issue)
        pull_request = make_github_item(
            2, GitHubItem.Kind.PULL_REQUEST, E.PULL_REQUEST_OPENED
        )
        pull_request.closes.create(issue=github_issue)
    return issue


def changed_since(issue: NixpkgsIssue, since: datetime) -> bool:
    return NixpkgsIssue.objects.changed_since(since).filter(pk=issue.pk).exists()


def edit_issue(issue: NixpkgsIssue) -> None:
    issue.status = IssueStatus.WONTFIX
    issue.save()


def refresh_suggestion(issue: NixpkgsIssue) -> None:
    cache_suggestion(issue.suggestions.get())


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
        refresh_suggestion,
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
    change: Callable[[NixpkgsIssue], None],
    instant: datetime,
    included: bool,
    make_issue: Callable[..., NixpkgsIssue],
    make_container: Callable[..., Container],
) -> None:
    """
    Changes count from the exact instant and only for the issue they belong to.
    """
    with freeze_time(LAST_WEEK):
        unrelated = make_issue(container=make_container(cve_id="CVE-2026-2222"))
    with freeze_time(instant):
        change(issue_from_last_week)

    with timezone.override("America/Los_Angeles"):
        assert changed_since(issue_from_last_week, SINCE) is included
        assert not changed_since(
            issue_from_last_week, SINCE + timedelta(microseconds=1)
        )
        assert not changed_since(unrelated, SINCE)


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
