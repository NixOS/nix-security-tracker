import logging
import sys
from collections.abc import Iterable
from datetime import datetime
from enum import STRICT, IntFlag, auto
from typing import Any
from urllib.parse import urljoin

from django.core.exceptions import ValidationError
from django.db import IntegrityError, models, transaction
from django.db.models.functions import Coalesce
from django.db.models.signals import post_save
from django.dispatch import receiver
from django.utils import timezone
from django.utils.functional import classproperty
from django.utils.translation import gettext_lazy as _

from shared.models.linkage import CVEDerivationClusterProposal
from shared.models.nix_evaluation import TimeStampMixin

logger = logging.getLogger(__name__)

###
#
# Nixpkgs related models
#
##


class IssueStatus(models.TextChoices):
    UNKNOWN = "U", _("unknown")
    AFFECTED = "A", _("affected")
    NOTAFFECTED = "NA", _("notaffected")
    NOTFORUS = "O", _("notforus")
    WONTFIX = "W", _("wontfix")


NIXPKGS_ISSUE_CODE_REGEX = r"NIXPKGS-[0-9]{4}-[0-9]{4,19}"


def closed_flag(item: str) -> models.Expression:
    return Coalesce(
        models.Subquery(
            GitHubEvent.objects.filter(item=models.OuterRef(item))
            .order_by("-occurred_at")
            .values("event_type")[:1]
        ),
        0,
    ).bitand(EventType.CLOSED)


class GitHubItemQuerySet(models.QuerySet):
    def closed(self) -> "GitHubItemQuerySet":
        return self.alias(closed=closed_flag("pk")).exclude(closed=0)

    def open(self) -> "GitHubItemQuerySet":
        return self.alias(closed=closed_flag("pk")).filter(closed=0)


class GitHubItem(models.Model):
    objects = GitHubItemQuerySet.as_manager()

    class Kind(models.TextChoices):
        # GitHub's own type names, as its API reports them.
        ISSUE = "Issue", _("issue")
        PULL_REQUEST = "PullRequest", _("pull request")

    owner = models.CharField(max_length=255)
    repository = models.CharField(max_length=255)
    # Issues and pull requests share one number sequence per repository.
    number = models.PositiveIntegerField()
    kind = models.CharField(max_length=64, choices=Kind.choices)

    class Meta:  # type: ignore[override]
        constraints = [
            models.UniqueConstraint(
                fields=["owner", "repository", "number"],
                name="githubitem_unique",
            ),
        ]

    @property
    def url(self) -> str:
        path = {
            self.Kind.ISSUE: "issues",
            self.Kind.PULL_REQUEST: "pull",
        }[self.Kind(self.kind)]
        return f"https://github.com/{self.owner}/{self.repository}/{path}/{self.number}"

    @property
    def state(self) -> "EventType":
        latest = max(self.events.all(), key=lambda e: e.occurred_at, default=None)
        if latest is None:
            return {
                self.Kind.ISSUE: EventType.ISSUE,
                self.Kind.PULL_REQUEST: EventType.PULL_REQUEST,
            }[self.Kind(self.kind)] | EventType.OPENED
        return EventType(latest.event_type)

    def add_events(self, events: Iterable["GitHubEvent"]) -> None:
        events = list(events)
        for event in events:
            event.item = self
            event.clean_fields(exclude=["item"])
        GitHubEvent.objects.bulk_create(events, ignore_conflicts=True)


class NixpkgsIssueQuerySet(models.QuerySet):
    def closed(self) -> "NixpkgsIssueQuerySet":
        return self.filter(
            models.Exists(
                GitHubItem.objects.closed()
                .filter(
                    kind=GitHubItem.Kind.ISSUE, nixpkgs_issues=models.OuterRef("pk")
                )
                .filter(
                    ~models.Exists(
                        GitHubClosingReference.objects.alias(
                            closed=closed_flag("pull_request")
                        ).filter(issue=models.OuterRef("pk"), closed=0)
                    )
                )
            )
        )

    def open(self) -> "NixpkgsIssueQuerySet":
        return self.exclude(pk__in=self.closed())

    def changed_since(self, since: datetime) -> "NixpkgsIssueQuerySet":
        # Imported here, since at the top they would be re-exported through the models package, where the type checker cannot resolve them.
        from shared.models import (
            CVEDerivationClusterProposalStatusEvent,  # type: ignore
            MaintainerOverlayEvent,  # type: ignore
            PackageOverlayEvent,  # type: ignore
            ReferenceUrlOverlayEvent,  # type: ignore
        )

        # Overlay events are found through the suggestion they recorded, since the overlay itself may be gone.
        overlay_events = models.Q()
        for overlay_event in (
            PackageOverlayEvent,
            MaintainerOverlayEvent,
            ReferenceUrlOverlayEvent,
        ):
            overlay_events |= models.Exists(
                overlay_event.objects.filter(
                    suggestion__nixpkgs_issue=models.OuterRef("pk"),
                    pgh_created_at__gte=since,
                )
            )

        return self.filter(
            models.Q(updated_at__gte=since)
            | models.Exists(
                CVEDerivationClusterProposalStatusEvent.objects.filter(
                    pgh_obj__nixpkgs_issue=models.OuterRef("pk"),
                    pgh_created_at__gte=since,
                )
            )
            | overlay_events
            | models.Exists(
                GitHubEvent.objects.filter(
                    item__nixpkgs_issues=models.OuterRef("pk"),
                    created_at__gte=since,
                )
            )
            | models.Exists(
                GitHubEvent.objects.filter(
                    item__closes__issue__nixpkgs_issues=models.OuterRef("pk"),
                    created_at__gte=since,
                )
            )
            | models.Exists(
                GitHubClosingReference.objects.filter(
                    issue__nixpkgs_issues=models.OuterRef("pk"),
                    created_at__gte=since,
                )
            )
        )


class NixpkgsIssue(TimeStampMixin):
    """The Nixpkgs version of a cve."""

    objects = NixpkgsIssueQuerySet.as_manager()

    code = models.CharField(max_length=len("NIXPKGS-YYYY-") + 19, unique=True)

    title = models.CharField(max_length=500, default="")

    # `suggestions` is defined in NixpkgsIssue as the related name to the nixpkgs_issue FK in CVEDerivationClusterProposal

    status = models.CharField(
        max_length=126,
        choices=IssueStatus.choices,
        default=IssueStatus.UNKNOWN,
    )

    github_items = models.ManyToManyField(GitHubItem, related_name="nixpkgs_issues")

    def __str__(self) -> str:
        return self.code

    @property
    def github_issue(self) -> GitHubItem | None:
        return next(
            (
                item
                for item in self.github_items.all()
                if item.kind == GitHubItem.Kind.ISSUE
            ),
            None,
        )

    @property
    def github_issue_url(self) -> str | None:
        item = self.github_issue
        return item.url if item else None

    @property
    def status_string(self) -> str:
        mapping = {
            IssueStatus.UNKNOWN: "unknown",
            IssueStatus.AFFECTED: "affected",
            IssueStatus.NOTAFFECTED: "not affected",
            IssueStatus.NOTFORUS: "not relevant for us",
            IssueStatus.WONTFIX: "won't fix",
        }
        return mapping.get(self.status, mapping[IssueStatus.UNKNOWN])  # type: ignore

    @classmethod
    def create_nixpkgs_issue(
        cls, suggestions: list[CVEDerivationClusterProposal], title: str
    ) -> "NixpkgsIssue":
        """
        Create a NixpkgsIssue from a list of suggestions and save it in the database. Note
        that this doesn't create a corresponding GitHub issue; interaction with
        GitHub is handled separately in `shared.github`.
        """
        issue = cls.objects.create(
            title=title,
            # By default we set the status to affected; a human might later
            # change the status if it turns out we're not affected in the
            # end.
            status=IssueStatus.AFFECTED,
        )
        issue.suggestions.set(suggestions)
        return issue

    def publish(self) -> None:
        """
        Create a corresponding GitHub issue for this NixpkgsIssue and log the event.
        """
        from django.conf import settings

        from shared.github import create_gh_issue

        if not self.title:
            raise ValueError("Cannot publish a NixpkgsIssue with no title")

        tracker_issue_path = f"/issues/{self.code}"
        tracker_issue_link = urljoin(str(settings.BASE_URL), tracker_issue_path)

        suggestions = list(self.suggestions.select_related("cached").all())
        if not suggestions:
            raise ValueError("Cannot publish a NixpkgsIssue with no suggestions")

        # NOTE(@florentc): The issue body is built from the cached suggestions.
        # Their payload must follow the current cache schema.
        for suggestion in suggestions:
            suggestion.ensure_fresh_cache()

        github_issue = create_gh_issue(
            [s.cached for s in suggestions],
            self.title,
            tracker_issue_link,
        )

        self.github_items.add(
            GitHubItem.objects.create(
                owner=settings.GH_ORGANIZATION,
                repository=settings.GH_ISSUES_REPO,
                number=github_issue.number,
                kind=GitHubItem.Kind.ISSUE,
            )
        )

    @classmethod
    def publish_suggestions(
        cls, suggestions: list[CVEDerivationClusterProposal], title: str
    ) -> "NixpkgsIssue":
        with transaction.atomic():
            issue = cls.create_nixpkgs_issue(suggestions, title)
            issue.publish()
            # QuerySet.update() bypasses Model.save(), so Django's auto_now on
            # updated_at is never triggered here; set it explicitly so published
            # suggestions sort correctly (the suggestion list orders by -updated_at).
            CVEDerivationClusterProposal.objects.filter(
                pk__in=[s.pk for s in suggestions]
            ).update(
                status=CVEDerivationClusterProposal.Status.PUBLISHED,
                in_issue_draft=False,
                updated_at=timezone.now(),
            )
            # The issue becomes visible only when this transaction commits, after the round trip to GitHub.
            # Dating it now, rather than at its creation, keeps clients that poll for changes from missing it.
            issue.save(update_fields=["updated_at"])
        return issue


@receiver(post_save, sender=NixpkgsIssue)
def generate_code(
    sender: type[NixpkgsIssue], instance: NixpkgsIssue, created: bool, **kwargs: Any
) -> None:
    if created:
        for attempt in range(1, 11):
            number = (
                sender.objects.filter(
                    created_at__year=instance.created_at.year,
                ).count()
                + attempt
            )
            instance.code = (
                f"NIXPKGS-{str(instance.created_at.year)}-{str(number).zfill(4)}"
            )
            try:
                instance.save()
                return
            except IntegrityError:
                continue
        raise RuntimeError(
            f"Failed to generate unique issue code for NixpkgsIssue pk={instance.pk}"
        )


def export_composites(cls: type["EventType"]) -> type["EventType"]:
    sys.modules[cls.__module__].__dict__.update(cls.composites)
    return cls


@export_composites
class EventType(IntFlag, boundary=STRICT):
    ISSUE = auto()
    PULL_REQUEST = auto()
    OPENED = auto()
    CLOSED = auto()
    COMPLETED = auto()
    NOT_PLANNED = auto()
    DUPLICATE = auto()
    MERGED = auto()

    ISSUE_OPENED = ISSUE | OPENED
    ISSUE_COMPLETED = ISSUE | CLOSED | COMPLETED
    ISSUE_NOT_PLANNED = ISSUE | CLOSED | NOT_PLANNED
    ISSUE_DUPLICATE = ISSUE | CLOSED | DUPLICATE
    PULL_REQUEST_OPENED = PULL_REQUEST | OPENED
    PULL_REQUEST_CLOSED = PULL_REQUEST | CLOSED
    PULL_REQUEST_MERGED = PULL_REQUEST | CLOSED | MERGED

    @classproperty
    def composites(cls) -> dict[str, "EventType"]:
        return {
            name: member for name, member in cls.__members__.items() if len(member) > 1
        }

    @classmethod
    def valid(cls, value: int) -> bool:
        return value in cls.composites.values()

    @classmethod
    def validator(cls, value: int) -> None:
        if not cls.valid(value):
            raise ValidationError(f"Invalid event type: 0b{value:b}")


class GitHubEvent(models.Model):
    item = models.ForeignKey(
        GitHubItem, on_delete=models.CASCADE, related_name="events"
    )
    event_type = models.IntegerField(validators=[EventType.validator])

    created_at = models.DateTimeField(auto_now_add=True)
    # When the event happened on GitHub, as opposed to when it was recorded here.
    occurred_at = models.DateTimeField()

    class Meta:  # type: ignore[override]
        constraints = [
            models.UniqueConstraint(
                fields=["item", "event_type", "occurred_at"],
                name="githubevent_unique",
            ),
        ]
        indexes = [
            models.Index(fields=["item", "-occurred_at"]),
        ]


class GitHubClosingReference(models.Model):
    pull_request = models.ForeignKey(
        GitHubItem, on_delete=models.CASCADE, related_name="closes"
    )
    issue = models.ForeignKey(
        GitHubItem, on_delete=models.CASCADE, related_name="closed_by"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:  # type: ignore[override]
        constraints = [
            models.UniqueConstraint(
                fields=["pull_request", "issue"],
                name="githubclosingreference_unique",
            ),
        ]


class GitHubSyncError(models.Model):
    item = models.ForeignKey(
        GitHubItem, on_delete=models.CASCADE, related_name="sync_errors"
    )
    error_type = models.CharField(max_length=64)
    message = models.TextField()

    first_seen = models.DateTimeField(auto_now_add=True)
    last_seen = models.DateTimeField(auto_now=True)

    class Meta:  # type: ignore[override]
        constraints = [
            models.UniqueConstraint(
                fields=["item", "error_type"],
                name="githubsyncerror_unique",
            ),
        ]


class NixpkgsAdvisory(models.Model):
    class AdvisoryStatus(models.TextChoices):
        DRAFT = "DRAFT", _("draft")
        RELEASED = "RELEASED", _("released")
        REVISED = "REVISED", _("revised")

    class AdvisorySeverity(models.TextChoices):
        UNKNOWN = "UNKNOWN", _("unknown")
        LOW = "LOW", _("low")
        MEDIUM = "MEDIUM", _("medium")
        HIGH = "HIGH", _("high")
        CRITICAL = "CRITICAL", _("critical")

    issues = models.ManyToManyField(NixpkgsIssue)
