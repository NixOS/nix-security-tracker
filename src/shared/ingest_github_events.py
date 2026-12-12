"""
Record what happened on GitHub to the issues we published.
"""

import logging
import time
from itertools import batched, groupby

import github_graphql as schema
from django.db import transaction
from django.utils import timezone
from github import Github, GithubException
from sgqlc.operation import Operation

from shared.github_events import Repository, TruncatedError
from shared.models.issue import (
    EventType,
    GitHubClosingReference,
    GitHubItem,
    GitHubSyncError,
    NixpkgsIssue,
)

logger = logging.getLogger(__name__)

# Large enough to save requests, small enough to stay clear of GitHub's query timeouts.
BATCH_SIZE = 200


def sync_github_events(github: Github) -> None:
    """
    Fetch the history of every published issue from GitHub and record events not seen before.
    """
    items = (
        GitHubItem.objects.filter(
            kind=GitHubItem.Kind.ISSUE, nixpkgs_issues__isnull=False
        )
        .distinct()
        .order_by("owner", "repository", "number")
        .prefetch_related("nixpkgs_issues")
    )
    repositories = items.order_by().values("owner", "repository").distinct().count()
    logger.info(
        f"Syncing {items.count()} published GitHub issues in {repositories} repositories..."
    )
    synced = 0
    failed = 0
    start = time.monotonic()

    # NOTE(@fricklerhandwerk): While we currently don't support multiple source repositories,
    # item numbering is scoped per repository and thus it makes sense to arrange the query accordingly.
    for (owner, name), group in groupby(
        items, key=lambda item: (item.owner, item.repository)
    ):
        by_number = {item.number: item for item in group}
        logger.info(
            f"{owner}/{name}: Syncing GitHub events for {len(by_number)} issues..."
        )
        for batch in batched(by_number, BATCH_SIZE):
            operation = Operation(schema.github.query_type)
            operation.repository(owner=owner, name=name).__fragment__(
                Repository.fragment(batch)
            )
            batch_start = time.monotonic()
            try:
                _, response = github.requester.graphql_query(str(operation), {})
            except GithubException as e:
                response = e.data
                by_alias = {Repository.alias(number): number for number in batch}
                for error in response.get("errors", []):
                    match error:
                        case {"type": "NOT_FOUND", "path": ["repository", alias]} if (
                            alias in by_alias
                        ):
                            logger.warning(
                                f"Skipping {owner}/{name}#{by_alias[alias]}: {error['message']}"
                            )
                            GitHubSyncError.objects.update_or_create(
                                item=by_number[by_alias[alias]],
                                error_type=error["type"],
                                defaults={"message": error["message"]},
                            )
                        case _:
                            raise
            fetched = time.monotonic()
            data = operation + response
            found = []
            events = 0
            for issue in Repository(data.repository).issues(batch):
                item = by_number[issue.number]
                try:
                    issue_events = list(issue.events())
                    closing_pull_requests = [
                        (closing_pr, list(closing_pr.events()))
                        for closing_pr in issue.closing_pull_requests()
                        if (closing_pr.repository or "").lower()
                        == f"{owner}/{name}".lower()
                    ]
                except TruncatedError as e:
                    message = f"Query result has more items than could be fetched in one page: {e.what} of {owner}/{name}#{e.number}"
                    logger.error(f"Skipping {owner}/{name}#{issue.number}: {message}")
                    GitHubSyncError.objects.update_or_create(
                        item=item,
                        error_type="TRUNCATED",
                        defaults={"message": message},
                    )
                    continue
                logger.debug(
                    f"{owner}/{name}#{issue.number}: "
                    + (
                        ", ".join(
                            f"{EventType(event.event_type).name} at {event.occurred_at.isoformat()}"
                            for event in issue_events
                        )
                        or "no events"
                    )
                )
                item.add_events(issue_events)
                events += len(issue_events)
                pull_requests = []
                for closing_pr, pr_events in closing_pull_requests:
                    pull_request, _ = GitHubItem.objects.get_or_create(
                        owner=owner,
                        repository=name,
                        number=closing_pr.number,
                        defaults={"kind": GitHubItem.Kind.PULL_REQUEST},
                    )
                    pull_request.add_events(pr_events)
                    pull_requests.append(pull_request)
                # A removed reference leaves nothing behind, so its issues are marked as changed together with the removal.
                with transaction.atomic():
                    removed, _ = (
                        GitHubClosingReference.objects.filter(issue=item)
                        .exclude(pull_request__in=pull_requests)
                        .delete()
                    )
                    if removed:
                        NixpkgsIssue.objects.filter(github_items=item).update(
                            updated_at=timezone.now()
                        )
                    GitHubClosingReference.objects.bulk_create(
                        [
                            GitHubClosingReference(
                                pull_request=pull_request, issue=item
                            )
                            for pull_request in pull_requests
                        ],
                        ignore_conflicts=True,
                    )
                found.append(item)
            GitHubSyncError.objects.filter(item__in=found).delete()
            logger.info(
                f"{owner}/{name}: {len(found)} of {len(batch)} issues synced, {len(batch) - len(found)} failed, {events} events fetched"
                f" (fetch {fetched - batch_start:.1f}s, record {time.monotonic() - fetched:.1f}s)"
            )
            synced += len(found)
            failed += len(batch) - len(found)
    logger.info(
        f"Synced {synced} issues, {failed} failed, in {time.monotonic() - start:.1f}s"
    )
