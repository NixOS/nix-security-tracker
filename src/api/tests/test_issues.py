from collections.abc import Callable
from contextlib import AbstractContextManager
from datetime import UTC, datetime, timedelta

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.reverse import reverse
from rest_framework.test import APIClient

from shared.models.cve import Container
from shared.models.issue import EventType, GitHubItem, NixpkgsIssue
from shared.models.linkage import CVEDerivationClusterProposal


def list_url() -> str:
    return reverse("nixpkgsissue-list")


def detail_url(code: str) -> str:
    return reverse("nixpkgsissue-detail", kwargs={"code": code})


def test_list_issues_anonymous(
    make_issue: Callable[..., NixpkgsIssue],
) -> None:
    """Anonymous users can list issues."""
    client = APIClient()
    make_issue()
    response = client.get(list_url())
    assert response.status_code == 200


def test_list_issues_paginated_shape(
    make_issue: Callable[..., NixpkgsIssue],
) -> None:
    """The response is paginated and `suggestions` defaults to a list of ids."""
    client = APIClient()
    issue = make_issue()
    response = client.get(list_url())
    assert response.status_code == 200
    assert set(response.data.keys()) == {"count", "next", "previous", "results"}
    assert response.data["count"] == 1
    result = response.data["results"][0]
    assert result["id"] == issue.pk
    assert result["code"] == issue.code
    assert result["title"] == issue.title
    assert result["status"] == issue.status
    assert result["github_issue"] is None
    assert result["suggestions"] == [s.pk for s in issue.suggestions.all()]


@pytest.mark.parametrize(
    "params, expected_size",
    [
        ({}, 10),
        ({"page_size": "25"}, 25),
        ({"page_size": "101"}, 100),
        ({"page_size": "0"}, 10),
        ({"page_size": "-1"}, 10),
        ({"page_size": "2.5"}, 10),
        ({"page_size": "abc"}, 10),
    ],
)
def test_list_issues_page_size(
    db: None, params: dict[str, str], expected_size: int
) -> None:
    """
    `?page_size=` sets the number of issues per page up to the limit.
    An invalid value keeps the default.
    """
    NixpkgsIssue.objects.bulk_create(
        [
            NixpkgsIssue(code=f"NIXPKGS-2026-{i:04d}")
            for i in range(1, expected_size + 2)
        ]
    )

    response = APIClient().get(list_url(), params)

    assert response.status_code == 200
    assert response.data["count"] == expected_size + 1
    assert len(response.data["results"]) == expected_size


def test_list_issues_page_links_with_expanded_suggestions(
    make_container: Callable[..., Container],
    make_issue: Callable[..., NixpkgsIssue],
) -> None:
    """
    Links to the next and previous page keep the page size and the expansion.
    """
    client = APIClient()
    older = make_issue(container=make_container(cve_id="CVE-2026-1111"))
    newer = make_issue(container=make_container(cve_id="CVE-2026-2222"))

    now = timezone.now()
    NixpkgsIssue.objects.filter(pk=older.pk).update(created_at=now - timedelta(days=2))
    NixpkgsIssue.objects.filter(pk=newer.pk).update(created_at=now - timedelta(days=1))

    first = client.get(list_url(), {"page_size": 1, "expand": "suggestions"})
    assert first.status_code == 200
    assert first.data["count"] == 2
    assert first.data["previous"] is None
    [issue] = first.data["results"]
    assert issue["suggestions"][0]["id"] == newer.suggestions.get().pk

    second = client.get(first.data["next"])
    assert second.status_code == 200
    assert second.data["count"] == 2
    assert second.data["next"] is None
    [issue] = second.data["results"]
    assert issue["suggestions"][0]["id"] == older.suggestions.get().pk
    assert client.get(second.data["previous"]).data == first.data


def test_list_issues_expand_suggestions(
    make_issue: Callable[..., NixpkgsIssue],
) -> None:
    """`?expand=suggestions` returns full suggestion objects instead of ids."""
    client = APIClient()
    issue = make_issue()
    suggestion = issue.suggestions.get()

    response = client.get(list_url(), {"expand": "suggestions"})
    assert response.status_code == 200
    suggestions = response.data["results"][0]["suggestions"]
    assert len(suggestions) == 1
    assert suggestions[0]["id"] == suggestion.pk
    assert suggestions[0]["cve_id"] == suggestion.cve.cve_id


def test_list_issues_orders_by_most_recently_created_first(
    make_container: Callable[..., Container],
    make_issue: Callable[..., NixpkgsIssue],
) -> None:
    """Issues are sorted by most recently created first."""
    client = APIClient()
    older = make_issue(container=make_container(cve_id="CVE-2025-1111"))
    newer = make_issue(container=make_container(cve_id="CVE-2025-2222"))

    now = timezone.now()
    NixpkgsIssue.objects.filter(pk=older.pk).update(created_at=now - timedelta(days=2))
    NixpkgsIssue.objects.filter(pk=newer.pk).update(created_at=now - timedelta(days=1))

    response = client.get(list_url())
    assert response.status_code == 200
    codes = [item["code"] for item in response.data["results"]]
    assert codes == [newer.code, older.code]


def test_list_issues_pages_issues_created_at_the_same_time(db: None) -> None:
    """
    Paging through issues with the same creation time lists each one exactly once.
    """
    now = timezone.now()
    issues = NixpkgsIssue.objects.bulk_create(
        [NixpkgsIssue(code=f"NIXPKGS-2026-{i:04d}") for i in range(1, 8)]
    )
    NixpkgsIssue.objects.update(created_at=now)

    client = APIClient()
    codes = [
        item["code"]
        for page in range(1, 4)
        for item in client.get(list_url(), {"page_size": 3, "page": page}).data[
            "results"
        ]
    ]

    assert codes == [issue.code for issue in reversed(issues)]


@pytest.mark.parametrize(
    "state, expected",
    [
        ("open", {"open"}),
        ("closed", {"closed"}),
        (None, {"open", "closed"}),
    ],
)
def test_list_issues_filter_by_state(
    make_container: Callable[..., Container],
    make_issue: Callable[..., NixpkgsIssue],
    make_github_item: Callable[..., GitHubItem],
    state: str | None,
    expected: set[str],
) -> None:
    issues = {
        "open": make_issue(container=make_container(cve_id="CVE-2026-0001")),
        "closed": make_issue(container=make_container(cve_id="CVE-2026-0002")),
    }
    issues["closed"].github_items.add(
        make_github_item(
            1,
            GitHubItem.Kind.ISSUE,
            EventType.ISSUE_OPENED,
            EventType.ISSUE_COMPLETED,
        )
    )

    response = APIClient().get(list_url(), {"state": state} if state else {})

    assert response.status_code == 200
    assert {r["code"] for r in response.data["results"]} == {
        issues[name].code for name in expected
    }


def test_list_issues_rejects_unknown_state(db: None) -> None:
    response = APIClient().get(list_url(), {"state": "bogus"})
    assert response.status_code == 400


@pytest.mark.parametrize(
    "since",
    [
        "2026-03-10T12:34:56.123456Z",
        "2026-03-10T14:34:56.123456+02:00",
        "2026-03-10T07:34:56.123456-05:00",
    ],
)
def test_list_issues_filter_by_change(
    since: str,
    make_container: Callable[..., Container],
    make_issue: Callable[..., NixpkgsIssue],
    recorded_at: Callable[[datetime], AbstractContextManager[None]],
) -> None:
    """
    Equivalent timestamps include the boundary and exclude changes one microsecond earlier.
    """
    client = APIClient()
    with recorded_at(datetime(2026, 3, 3, tzinfo=UTC)):
        edited = make_issue(container=make_container(cve_id="CVE-2026-1111"))
        earlier = make_issue(container=make_container(cve_id="CVE-2026-2222"))
    with recorded_at(datetime(2026, 3, 10, 12, 34, 56, 123455, tzinfo=UTC)):
        earlier.title = "Earlier edit"
        earlier.save()
    with recorded_at(datetime(2026, 3, 10, 12, 34, 56, 123456, tzinfo=UTC)):
        edited.title = "Edited title"
        edited.save()

    with timezone.override("America/Los_Angeles"):
        response = client.get(list_url(), {"changed_since": since})
    assert response.status_code == 200
    assert [item["code"] for item in response.data["results"]] == [edited.code]

    response = client.get(list_url(), {"changed_since": "2026-03-03T00:00:00Z"})
    assert response.status_code == 200
    assert response.data["count"] == 2


def test_list_issues_edited_published_suggestion(
    make_container: Callable[..., Container],
    make_issue: Callable[..., NixpkgsIssue],
    committer_client: APIClient,
    recorded_at: Callable[[datetime], AbstractContextManager[None]],
) -> None:
    """
    Editing the packages of a published suggestion lists its issue, though the issue itself was not edited.
    """
    with recorded_at(datetime(2026, 3, 3, tzinfo=UTC)):
        issue = make_issue(container=make_container(cve_id="CVE-2026-1111"))
        make_issue(container=make_container(cve_id="CVE-2026-2222"))
    original_updated_at = issue.updated_at
    with recorded_at(datetime(2026, 3, 10, tzinfo=UTC)):
        response = committer_client.patch(
            reverse(
                "cvederivationclusterproposal-packages",
                kwargs={"pk": issue.suggestions.get().pk},
            ),
            {"package_attributes": ["foo"], "ignored": True},
            format="json",
        )
    assert response.status_code == 204

    response = APIClient().get(
        list_url(),
        {"changed_since": "2026-03-10T00:00:00Z"},
    )
    assert response.status_code == 200
    assert [item["code"] for item in response.data["results"]] == [issue.code]
    issue.refresh_from_db()
    assert issue.updated_at == original_updated_at


@pytest.mark.parametrize(
    "since",
    ["not-a-timestamp", "2026-02-30T12:00:00Z", "2026-03-10", "2026-03-10T12:34:56"],
)
def test_list_issues_rejects_invalid_change_timestamp(db: None, since: str) -> None:
    response = APIClient().get(list_url(), {"changed_since": since})
    assert response.status_code == 400
    assert "changed_since" in response.data


def test_issue_detail_by_code(
    make_issue: Callable[..., NixpkgsIssue],
) -> None:
    """The detail endpoint is looked up by issue code and defaults to ids-only suggestions."""
    client = APIClient()
    issue = make_issue()

    response = client.get(detail_url(issue.code))
    assert response.status_code == 200
    assert response.data["code"] == issue.code
    assert response.data["suggestions"] == [s.pk for s in issue.suggestions.all()]


def test_issue_detail_expand_suggestions(
    make_issue: Callable[..., NixpkgsIssue],
) -> None:
    """`?expand=suggestions` on the detail endpoint returns full suggestion objects."""
    client = APIClient()
    issue = make_issue()
    suggestion = issue.suggestions.get()

    response = client.get(detail_url(issue.code), {"expand": "suggestions"})
    assert response.status_code == 200
    suggestions = response.data["suggestions"]
    assert len(suggestions) == 1
    assert suggestions[0]["id"] == suggestion.pk
    assert suggestions[0]["cve_id"] == suggestion.cve.cve_id


def test_issue_detail_github_issue(
    make_issue: Callable[..., NixpkgsIssue],
    make_github_item: Callable[..., GitHubItem],
) -> None:
    client = APIClient()
    issue = make_issue()
    issue.github_items.add(
        make_github_item(
            1,
            GitHubItem.Kind.ISSUE,
            EventType.ISSUE_COMPLETED,
        )
    )

    response = client.get(detail_url(issue.code))
    assert response.status_code == 200
    assert response.data["github_issue"] == {
        "url": "https://github.com/NixOS/nixpkgs/issues/1",
        "number": 1,
        "state": "ISSUE_COMPLETED",
        "closed_by": [],
    }


def test_issue_detail_not_found(db: None) -> None:
    client = APIClient()
    response = client.get(detail_url("NIXPKGS-2099-9999"))
    assert response.status_code == 404
    assert "detail" in response.data


def test_issue_detail_only_lists_its_own_suggestions(
    make_container: Callable[..., Container],
    make_issue: Callable[..., NixpkgsIssue],
) -> None:
    client = APIClient()
    issue1 = make_issue(container=make_container(cve_id="CVE-2025-1111"))
    issue2 = make_issue(container=make_container(cve_id="CVE-2025-2222"))

    response = client.get(detail_url(issue1.code))
    assert response.status_code == 200
    ids = response.data["suggestions"]
    assert ids == [s.pk for s in issue1.suggestions.all()]
    assert not set(ids) & {s.pk for s in issue2.suggestions.all()}


def test_issue_detail_github_closing_pull_requests(
    make_issue: Callable[..., NixpkgsIssue],
    make_github_item: Callable[..., GitHubItem],
) -> None:
    client = APIClient()
    issue = make_issue()
    github_issue = make_github_item(
        1,
        GitHubItem.Kind.ISSUE,
        EventType.ISSUE_OPENED,
        EventType.ISSUE_COMPLETED,
    )
    issue.github_items.add(github_issue)
    pull_request = make_github_item(
        2,
        GitHubItem.Kind.PULL_REQUEST,
        EventType.PULL_REQUEST_OPENED,
        EventType.PULL_REQUEST_MERGED,
    )
    pull_request.closes.create(issue=github_issue)

    response = client.get(detail_url(issue.code))
    assert response.status_code == 200
    assert response.data["github_issue"]["closed_by"] == [
        {
            "url": "https://github.com/NixOS/nixpkgs/pull/2",
            "number": 2,
            "state": "PULL_REQUEST_MERGED",
        }
    ]


def test_list_issues_query_count_independent_of_issue_count(
    make_container: Callable[..., Container],
    make_issue: Callable[..., NixpkgsIssue],
    make_github_item: Callable[..., GitHubItem],
) -> None:
    client = APIClient()

    def add_closed_issue(number: int) -> None:
        issue = make_issue(container=make_container(cve_id=f"CVE-2025-{1000 + number}"))
        item = issue.github_items.create(
            owner="NixOS",
            repository="nixpkgs",
            number=number,
            kind=GitHubItem.Kind.ISSUE,
        )
        item.events.create(
            event_type=EventType.ISSUE_COMPLETED,
            occurred_at=timezone.now(),
        )
        make_github_item(
            100 + number,
            GitHubItem.Kind.PULL_REQUEST,
            EventType.PULL_REQUEST_OPENED,
        ).closes.create(issue=item)

    def count_queries() -> int:
        with CaptureQueriesContext(connection) as queries:
            assert client.get(list_url()).status_code == 200
        return len(queries)

    add_closed_issue(1)
    one = count_queries()
    add_closed_issue(2)
    add_closed_issue(3)
    assert count_queries() == one


def test_issue_detail_title_falls_back_to_sole_suggestion(
    make_container: Callable[..., Container],
    make_cached_suggestion: Callable[..., CVEDerivationClusterProposal],
) -> None:
    """
    Issues published before bundling have no title of their own.
    """
    client = APIClient()
    suggestion = make_cached_suggestion(
        container=make_container(title="Suggestion title"),
        status=CVEDerivationClusterProposal.Status.PUBLISHED,
    )
    issue = NixpkgsIssue.create_nixpkgs_issue([suggestion], title="")

    response = client.get(detail_url(issue.code))
    assert response.data["title"] == "Suggestion title"


def test_issue_detail_title_falls_back_to_sole_suggestion_description(
    make_container: Callable[..., Container],
    make_cached_suggestion: Callable[..., CVEDerivationClusterProposal],
) -> None:
    client = APIClient()
    suggestion = make_cached_suggestion(
        container=make_container(
            title=None,
            description="Some description",
        ),
        status=CVEDerivationClusterProposal.Status.PUBLISHED,
    )
    issue = NixpkgsIssue.create_nixpkgs_issue([suggestion], title="")

    response = client.get(detail_url(issue.code))
    assert response.data["title"] == "Some description"
