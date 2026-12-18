from collections.abc import Callable, Hashable
from copy import copy
from dataclasses import dataclass
from enum import STRICT, IntFlag
from typing import Any

import pghistory
import pgtrigger
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.db.models import Exists, F, OuterRef, Q
from django.db.models.fields.json import KeyTextTransform, KeyTransform
from django.db.models.signals import post_delete, post_save
from django.db.utils import InternalError
from django.dispatch import receiver
from django.utils.functional import classproperty
from django.utils.translation import gettext_lazy as _

import shared.models.cached
from shared.models.cve import AffectedProduct, CveRecord, Version
from shared.models.nix_evaluation import (
    NixDerivation,
    NixEvaluation,
    NixMaintainer,
    TimeStampMixin,
)
from shared.models.package import Package
from shared.package_clustering import cluster_packages


class Overlay(models.Model):
    """
    This is the base model for all Overlay models should inherit from this.
    """

    class Type(models.TextChoices):
        ADDITIONAL = "additional", _("additional")
        IGNORED = "ignored", _("ignored")

    type = models.CharField(max_length=126, choices=Type.choices)

    class Meta:
        abstract = True


class SuggestionStatus(models.TextChoices):
    PENDING = "pending", _("pending")
    REJECTED = "rejected", _("rejected")
    ACCEPTED = "accepted", _("accepted")
    PUBLISHED = "published", _("published")


STATUS_TRANSITIONS: list[tuple[str, str]] = [
    (SuggestionStatus.PENDING, SuggestionStatus.REJECTED),
    (SuggestionStatus.PENDING, SuggestionStatus.ACCEPTED),
    (SuggestionStatus.REJECTED, SuggestionStatus.ACCEPTED),
    (SuggestionStatus.ACCEPTED, SuggestionStatus.REJECTED),
    (SuggestionStatus.ACCEPTED, SuggestionStatus.PUBLISHED),
]


# NOTE(@florentc): Dismissed and published suggestions are frozen: their references, packages and maintainers no longer change.
EDITABLE_STATUSES = {SuggestionStatus.PENDING, SuggestionStatus.ACCEPTED}


class BulkValidationError(Exception):
    """
    Raised when a bulk operation cannot be applied to every selected suggestion.

    Carries the reason why, for each offending suggestion, or a single message when the
    operation is refused because of the selection as a whole rather than because of any
    particular suggestion.
    """

    def __init__(
        self, errors: dict[int, dict[str, list[str]]], detail: str | None = None
    ) -> None:
        self.errors = errors
        self.detail = detail
        super().__init__(detail or "Some suggestions do not accept this operation")


@dataclass(frozen=True)
class SharedState:
    """What a selection of suggestions has in common (see :meth:`shared_state`)."""

    status: str | None
    # Whether every selected suggestion accepts changes to its references, packages and maintainers.
    editable: bool
    in_issue_draft: bool | None
    # Empty string when every suggestion holds no comment, None when they differ.
    comment: str | None
    packages: dict[str, dict]
    # The package groups of the shared packages, limited to them.
    package_groups: list[dict]
    maintainers: dict[str, dict]
    url_references: dict[str, dict]


class JSONObjectStatuses(models.Func):
    """
    The status of each entry of the JSON object nested under `path`, as a JSON object from keys to statuses.

    Lets a query read the status of the packages a cached payload holds without carrying back the
    packages themselves, which are an order of magnitude larger.
    """

    # Split the object into (key, entry) rows, keep each entry's status, and aggregate back into {key: status}.
    # An empty or missing object gives {} rather than NULL.
    template = "(SELECT coalesce(jsonb_object_agg(key, value -> 'status'), '{}') FROM jsonb_each(%(expressions)s -> '%(path)s'))"

    def __init__(self, expression: str, path: str, **extra: Any) -> None:
        super().__init__(
            expression, path=path, output_field=models.JSONField(), **extra
        )


class PackageStatusesWithoutAdded(JSONObjectStatuses):
    """
    The status of each cached package, leaving out those added by hand.
    """

    template = (
        "(SELECT coalesce(jsonb_object_agg(key, value -> 'status'), '{}') FROM jsonb_each(%(expressions)s -> 'packages')"
        " WHERE value -> 'added' IS DISTINCT FROM 'true'::jsonb)"
    )

    def __init__(self, expression: str, **extra: Any) -> None:
        super().__init__(expression, "packages", **extra)


def _shared_entries(
    per_suggestion: list[dict[str, dict]],
    merge: Callable[[list[dict]], dict] = lambda entries: entries[0],
    state: Callable[[dict], Hashable] = lambda entry: entry["status"],
) -> dict[str, dict]:
    """
    Keep the entries every suggestion holds, in the same state (intersection).

    An entry missing from one suggestion, or in different states across suggestions, is left out.
    `state` tells what an entry's state is; by default, its status.

    Only the key identifies an entry, so the copies held by each suggestion may differ
    (a reference carries the name and tags it was given on that suggestion, a maintainer
    the handle known at the time). `merge` combines them into the one reported; by
    default, the first suggestion's copy.
    """
    if not per_suggestion:
        return {}
    keys = set.intersection(*(set(suggestion) for suggestion in per_suggestion))
    shared = {}
    for key in keys:
        entries = [suggestion[key] for suggestion in per_suggestion]
        if len({state(entry) for entry in entries}) == 1:
            shared[key] = merge(entries)
    return shared


class CVEDerivationClusterProposalQuerySet(models.QuerySet):
    def target_proposals(self) -> "CVEDerivationClusterProposalQuerySet":
        """Return the set of proposals eligible for cache regeneration.

        Pending proposals are only regenerated for the current algorithm version —
        outdated-version pending proposals will be superseded by fresh ones once the
        algorithm runs again, so regenerating their caches would be wasted effort.

        Accepted and dismissed proposals are regenerated regardless of algorithm
        version, since triagers have already reviewed them and they must remain
        accessible in the UI.
        """

        return self.filter(
            Q(
                status=CVEDerivationClusterProposal.Status.PENDING,
                algorithm_version=CVEDerivationClusterProposal.CURRENT_ALGORITHM_VERSION,
            )
            | ~Q(status=CVEDerivationClusterProposal.Status.PENDING)
        )

    def untouched(self) -> "CVEDerivationClusterProposalQuerySet":
        """Proposals not yet touched by users or auto-triage (still pending).

        Complement of :meth:`user_curated`. Useful for GC and similar code that
        should only act on suggestions that have never left pending
        (see also the discussion on #1211).
        """
        return self.filter(status=CVEDerivationClusterProposal.Status.PENDING)

    def user_curated(self) -> "CVEDerivationClusterProposalQuerySet":
        """Proposals touched by users or auto-triage (everything except pending).

        Complement of :meth:`untouched`. Includes accepted, rejected (manual and
        auto), and published suggestions used as matching training labels.
        """
        return self.exclude(status=CVEDerivationClusterProposal.Status.PENDING)

    def with_active_package(
        self, attribute: str
    ) -> "CVEDerivationClusterProposalQuerySet":
        """
        Suggestions where this package attribute is present and not ignored.
        """
        # Attributes contain dots, so the key path is built explicitly rather than with a `__` lookup.
        status = KeyTextTransform(
            "status",
            KeyTransform(attribute, KeyTransform("packages", "cached__payload")),
        )
        return self.alias(package_status=status).filter(package_status="active")

    def with_affected_product(
        self, name: str, version: str | None = None
    ) -> "CVEDerivationClusterProposalQuerySet":
        """
        Suggestions whose CVE lists an affected product under this name, optionally with this exact version.

        The name is the one suggestions display: the package name, or the product when there is none.
        The version matches exactly any bound of a version entry of that same product, since versions follow no uniform scheme.
        """
        affected = AffectedProduct.objects.filter(
            Q(package_name=name)
            | ((Q(package_name__isnull=True) | Q(package_name="")) & Q(product=name)),
            container__cve=OuterRef("cve"),
        )
        if version is not None:
            affected = affected.filter(
                Q(versions__version=version)
                | Q(versions__less_than=version)
                | Q(versions__less_equal=version)
            )
        return self.filter(Exists(affected))

    def _apply_to_each(
        self,
        check: "Callable[[CVEDerivationClusterProposal], None]",
        apply: "Callable[[CVEDerivationClusterProposal], None]",
        fresh_cache: bool = False,
        check_selection: "Callable[[CVEDerivationClusterProposalQuerySet], None] | None" = None,
    ) -> int:
        """
        Apply an operation to every selected suggestion, or to none of them.

        The whole selection is checked first, so that an unapplicable operation is
        reported for all the suggestions that refuse it rather than just the first
        one, and so that nothing is written in that case.
        """
        with transaction.atomic():
            if check_selection is not None:
                check_selection(self)

            suggestions = list(self)
            if fresh_cache:
                # NOTE(@florentc): We assume the cache is fresh most of the time.
                # This should only rarely hold the transaction open for long.
                for suggestion in suggestions:
                    suggestion.ensure_fresh_cache()

            errors = {}
            for suggestion in suggestions:
                try:
                    check(suggestion)
                except ValidationError as error:
                    errors[suggestion.pk] = error.message_dict
            if errors:
                raise BulkValidationError(errors)

            for suggestion in suggestions:
                apply(suggestion)
        return len(suggestions)

    def change_status(
        self,
        status: SuggestionStatus,
        rejection_reason: "CVEDerivationClusterProposal.RejectionReason | None" = None,
        comment: str | None = None,
    ) -> int:
        """Move every selected suggestion to the given status."""
        return self._apply_to_each(
            lambda suggestion: suggestion.check_change_status(
                status, rejection_reason, comment
            ),
            lambda suggestion: suggestion.change_status(
                status, rejection_reason, comment
            ),
        )

    def set_comment(self, comment: str | None) -> int:
        """
        Replace the comment every selected suggestion shares.

        Refuses a selection whose suggestions say different things, so that a bulk edit
        cannot silently overwrite comments the caller has not seen.
        """

        def check_shared_comment(
            selection: "CVEDerivationClusterProposalQuerySet",
        ) -> None:
            shared_comments = {
                existing or None
                for existing in selection.values_list("comment", flat=True)
            }
            if len(shared_comments) > 1:
                raise BulkValidationError(
                    {},
                    detail="The selected suggestions do not all hold the same comment, so replacing it would discard what sets them apart. Narrow the selection down to suggestions sharing a single comment.",
                )

        return self._apply_to_each(
            lambda suggestion: None,
            lambda suggestion: suggestion.set_comment(comment),
            check_selection=check_shared_comment,
        )

    def set_in_issue_draft(self, in_issue_draft: bool) -> int:
        """Add every selected suggestion to the issue draft, or remove them all."""
        return self._apply_to_each(
            lambda suggestion: suggestion.check_set_in_issue_draft(in_issue_draft),
            lambda suggestion: suggestion.set_in_issue_draft(in_issue_draft),
        )

    def ignore_packages(self, package_attributes: list[str]) -> int:
        """Ignore packages on every selected suggestion."""
        return self._apply_to_each(
            lambda suggestion: suggestion.check_ignore_packages(package_attributes),
            lambda suggestion: suggestion.ignore_packages(package_attributes),
            fresh_cache=True,
        )

    def restore_packages(self, package_attributes: list[str]) -> int:
        """Restore packages on every selected suggestion."""
        return self._apply_to_each(
            lambda suggestion: suggestion.check_restore_packages(package_attributes),
            lambda suggestion: suggestion.restore_packages(package_attributes),
            fresh_cache=True,
        )

    def ignore_maintainer(self, github_id: int) -> int:
        """Ignore a maintainer on every selected suggestion."""
        return self._apply_to_each(
            lambda suggestion: suggestion.check_ignore_maintainer(github_id),
            lambda suggestion: suggestion.ignore_maintainer(github_id),
            fresh_cache=True,
        )

    def restore_maintainer(self, github_id: int) -> int:
        """Restore a maintainer on every selected suggestion."""
        return self._apply_to_each(
            lambda suggestion: suggestion.check_restore_maintainer(github_id),
            lambda suggestion: suggestion.restore_maintainer(github_id),
            fresh_cache=True,
        )

    def ignore_reference(self, reference_url: str) -> int:
        """Ignore a URL reference on every selected suggestion."""
        return self._apply_to_each(
            lambda suggestion: suggestion.check_ignore_reference(reference_url),
            lambda suggestion: suggestion.ignore_reference(reference_url),
            fresh_cache=True,
        )

    def restore_reference(self, reference_url: str) -> int:
        """Restore a URL reference on every selected suggestion."""
        return self._apply_to_each(
            lambda suggestion: suggestion.check_restore_reference(reference_url),
            lambda suggestion: suggestion.restore_reference(reference_url),
            fresh_cache=True,
        )

    def shared_state(self) -> "SharedState":
        """
        What every selected suggestion has in common, to expose possible bulk operations.

        Packages and maintainers added by hand are left out: the only bulk package and maintainer
        operations ignore and restore the ones a suggestion came with.

        Read from the cache as it stands without refreshing to stay cheap.
        """
        from shared.cache_suggestions import merge_url_references

        def merge_references(entries: list[dict]) -> dict:
            refs = [entry["reference"] for entry in entries]
            merged = merge_url_references(
                refs[0]["url"], ((r["name"], r["tags"]) for r in refs)
            )
            return {
                "reference": {**merged.model_dump(), "tags": sorted(merged.tags)},
                "status": entries[0]["status"],
            }

        rows = self.annotate(
            payload_package_statuses=PackageStatusesWithoutAdded("cached__payload"),
            payload_maintainers=KeyTransform("maintainers", "cached__payload"),
            payload_references=KeyTransform("url_references", "cached__payload"),
        ).values_list(
            "status",
            "in_issue_draft",
            "comment",
            "payload_package_statuses",
            "payload_maintainers",
            "payload_references",
        )

        statuses = set()
        drafts = set()
        comments = set()
        packages: list[dict[str, dict]] = []
        maintainers: list[dict[str, dict]] = []
        references: list[dict[str, dict]] = []
        for (
            status,
            in_issue_draft,
            comment,
            package_statuses,
            payload_maintainers,
            payload_references,
        ) in rows:
            statuses.add(status)
            drafts.add(in_issue_draft)
            comments.add(comment or "")
            packages.append(
                {
                    attribute: {"status": package_status}
                    for attribute, package_status in package_statuses.items()
                }
            )
            maintainers.append(
                {
                    github_id: {
                        "maintainer": entry["maintainer"],
                        "status": entry["status"],
                        "orphan": entry["orphan"],
                    }
                    for github_id, entry in payload_maintainers.items()
                    if entry["status"] != "added"
                }
            )
            references.append(payload_references)

        shared_packages = _shared_entries(packages)
        package_groups = self.shared_package_descriptions(shared_packages)

        return SharedState(
            status=next(iter(statuses)) if len(statuses) == 1 else None,
            editable=statuses <= EDITABLE_STATUSES,
            in_issue_draft=next(iter(drafts)) if len(drafts) == 1 else None,
            comment=next(iter(comments)) if len(comments) == 1 else None,
            packages=shared_packages,
            package_groups=package_groups,
            # NOTE(@florentc): Whether a maintainer is an orphan is part of its state, as on a suggestion.
            maintainers=_shared_entries(
                maintainers, state=lambda entry: (entry["status"], entry["orphan"])
            ),
            url_references=_shared_entries(references, merge=merge_references),
        )

    def shared_package_descriptions(
        self, shared_packages: dict[str, dict]
    ) -> list[dict]:
        """
        To each shared package add its description, and return the package groups they belong to.

        Every selected suggestion holds every shared package, so any one of them describes it.
        Reading a single payload keeps the cost independent of the size of the selection.
        """
        if not shared_packages:
            return []
        payload_packages, payload_groups = self.values_list(
            KeyTransform("packages", "cached__payload"),
            KeyTransform("attribute_package_groups", "cached__payload"),
        ).first() or ({}, [])
        for attribute, entry in shared_packages.items():
            # NOTE(@florentc): The suggestion read here may have changed since the shared packages were computed.
            package = payload_packages.get(attribute, {}).get("package", {})
            entry["description"] = package.get("description")
        groups = []
        for group in payload_groups:
            attributes = [a for a in group["attributes"] if a in shared_packages]
            if attributes:
                groups.append({**group, "attributes": attributes})
        return groups


@pghistory.track(
    pghistory.InsertEvent(),
    pghistory.UpdateEvent(),
    pghistory.ManualEvent("rematch"),
    fields=["status", "rejection_reason"],
    model_name="CVEDerivationClusterProposalStatusEvent",
)
class CVEDerivationClusterProposal(TimeStampMixin):
    """
    A proposal to link a CVE to a set of derivations.
    """

    Status = SuggestionStatus
    objects = CVEDerivationClusterProposalQuerySet.as_manager()

    class RejectionReason(models.TextChoices):
        EXCLUSIVELY_HOSTED_SERVICE = (
            "exclusively_hosted_service",
            _("exclusively hosted service"),
        )
        NOT_IN_NIXPKGS = (
            "not_in_nixpkgs",
            _("not in Nixpkgs"),
        )
        HARDWARE_ONLY_CPE = (
            "hardware_only_cpe",
            _("hardware only"),
        )
        # NOTE(@florentc): Suggestions with too many matches now stay untriaged.
        # This reason only remains on suggestions dismissed automatically before that.
        MAX_MATCHES_EXCEEDED = (
            "max_matches_exceeded",
            _("max. allowed matches exceeded (archived)"),
        )
        KNOWN_VULNERABILITY = (
            "known_vulnerability",
            _("already tracked in derivation metadata"),
        )
        NO_MATCHES = (
            "no_matches",
            _("no matching packages found"),
        )
        FIXED_IN_NIXPKGS = (
            "fixed_in_nixpkgs",
            _("fixed in Nixpkgs"),
        )

    @classproperty
    def CURRENT_ALGORITHM_VERSION(cls) -> int:  # noqa: N802
        return 3

    cached: "shared.models.cached.CachedSuggestions"

    cve = models.ForeignKey(
        CveRecord, related_name="derivation_links_proposals", on_delete=models.CASCADE
    )
    # NixDerivations of the same product and with a version in the affected range
    derivations = models.ManyToManyField(
        NixDerivation,
        related_name="cve_links_proposals",
        through="DerivationClusterProposalLink",
    )

    status = models.CharField(
        max_length=126, choices=Status.choices, default=Status.PENDING
    )

    # Only suggstions in status ACCEPTED can be in issue_draft
    in_issue_draft = models.BooleanField(default=False)

    nixpkgs_issue = models.ForeignKey(
        "NixpkgsIssue",  # In quotes to postpone to runtime and avoid circular dependency
        null=True,
        blank=True,
        related_name="suggestions",
        on_delete=models.SET_NULL,
    )

    comment = models.CharField(
        max_length=1000,
        null=True,
        blank=True,
        help_text=_(
            "Optional free text comment for additional notes, context, dismissal reason"
        ),
    )

    # Absence of rejection reason either means the suggestion is not is REJECTED status,
    # or that the rejection reason is provided in the free form comment section (implying it's non empty)
    rejection_reason = models.CharField(
        max_length=126,
        choices=RejectionReason.choices,
        null=True,
        blank=True,
        help_text=_("Reason for rejection (automatic or manual)"),
    )

    # Set only when the matcher last found more derivations than the limit, so it linked none.
    too_many_matches_count = models.PositiveIntegerField(null=True, blank=True)
    too_many_matches_limit = models.PositiveIntegerField(null=True, blank=True)

    algorithm_version = models.IntegerField(
        default=0,
        help_text=_("Version of the matching algorithm that generated this proposal"),
    )

    @property
    def too_many_matches(self) -> bool:
        return self.too_many_matches_count is not None

    def check_not_frozen(self) -> None:
        """
        Raise if this suggestion no longer accepts changes to its references, packages and maintainers.

        Locks the suggestion until the end of the transaction, so that its status cannot change before the edit is committed.
        """
        self.status = (
            CVEDerivationClusterProposal.objects.select_for_update()
            .values_list("status", flat=True)
            .get(pk=self.pk)
        )
        self._raise_if_frozen()

    def _raise_if_frozen(self) -> None:
        """
        Raise if the status last read for this suggestion no longer accepts changes.
        """
        if self.status not in EDITABLE_STATUSES:
            raise ValidationError(
                {"status": f"Suggestions in status '{self.status}' cannot be edited"}
            )

    def affected_version_constraints(self) -> models.QuerySet[Version]:
        """
        All version constraints of the products affected by the suggestion's CVE.
        Lazy, so it costs nothing unless used.
        """
        return Version.objects.filter(
            Q(affectedproduct__package_name__isnull=False)
            | Q(affectedproduct__product__isnull=False),
            affectedproduct__container__cve=self.cve,
        )

    @property
    def is_cache_stale(self) -> bool:
        return not getattr(self, "cached", None) or self.cached.is_stale

    def ensure_fresh_cache(self) -> None:
        """Regenerate stale or missing cache for this suggestion."""
        if self.is_cache_stale:
            from shared.cache_suggestions import cache_suggestion

            cache_suggestion(self)
            self.refresh_from_db()

    def added_package_attributes(self) -> set[str]:
        return {
            overlay.package_attribute
            for overlay in self.package_overlays.all()
            if overlay.type == PackageOverlay.Type.ADDITIONAL
        }

    def _lock(self) -> None:
        """
        Wait for concurrent changes to this suggestion's links, such as a refresh, and read their outcome.
        """
        CVEDerivationClusterProposal.objects.select_for_update().get(pk=self.pk)
        self.cached.refresh_from_db()

    def link_added_packages(self, package_attributes: set[str]) -> set[str]:
        """
        Link the derivations of manually added packages from the latest evaluations.

        Merges into the matcher's links, so each derivation has at most one link.
        Returns the attributes that got links.
        """
        candidates = NixDerivation.objects.filter(
            attribute__in=package_attributes,
            parent_evaluation__in=NixEvaluation.objects.latest_completed_per_branch(),
            metadata__isnull=False,
        )
        cluster_packages(candidates, update_packages=True, lock_timeout=0)
        # Clustering skips derivations another transaction is clustering at the same time,
        # and skips the whole batch if another transaction holds the clustering lock.
        # Read once, so concurrent clustering can't change the result halfway through.
        derivations = dict(
            candidates.filter(package_link__isnull=False).values_list("pk", "attribute")
        )
        links = {
            link.derivation_id: link
            for link in self.derivationclusterproposallink_set.filter(
                derivation__in=derivations.keys()
            )
        }
        for link in links.values():
            link.provenance_flags |= ProvenanceFlags.MANUAL
        DerivationClusterProposalLink.objects.bulk_update(
            links.values(), ["provenance_flags"]
        )
        DerivationClusterProposalLink.objects.bulk_create(
            DerivationClusterProposalLink(
                proposal=self,
                derivation_id=pk,
                provenance_flags=ProvenanceFlags.MANUAL,
            )
            for pk in derivations
            if pk not in links
        )
        self._sync_added_package_links()
        return set(derivations.values())

    def unlink_added_packages(self, package_attributes: set[str]) -> None:
        """Remove the links of manually added packages, except those the matcher made too."""
        links = self.derivationclusterproposallink_set.filter(
            derivation__attribute__in=package_attributes
        )
        links.filter(provenance_flags=ProvenanceFlags.MANUAL).delete()
        links.manual().update(
            provenance_flags=F("provenance_flags").bitand(
                (~ProvenanceFlags.MANUAL).value
            )
        )
        self._sync_added_package_links()

    def _sync_added_package_links(self) -> None:
        """Mark exactly the packages with manually linked derivations as manually linked."""
        packages = set(
            self.derivationclusterproposallink_set.manual()
            .filter(derivation__package_link__isnull=False)
            .values_list("derivation__package_link__package_id", flat=True)
        )
        links = {link.package_id: link for link in self.package_links.all()}
        for package_id, link in links.items():
            if package_id in packages:
                link.provenance_flags |= ProvenanceFlags.MANUAL
            else:
                link.provenance_flags &= ~ProvenanceFlags.MANUAL
        PackageClusterProposalLink.objects.filter(
            pk__in=[link.pk for link in links.values() if not link.provenance_flags]
        ).delete()
        PackageClusterProposalLink.objects.bulk_update(
            [link for link in links.values() if link.provenance_flags],
            ["provenance_flags"],
        )
        PackageClusterProposalLink.objects.bulk_create(
            PackageClusterProposalLink(
                proposal=self,
                package_id=package_id,
                provenance_flags=ProvenanceFlags.MANUAL,
            )
            for package_id in packages - links.keys()
        )

    def check_ignore_packages(self, package_attributes: list[str]) -> None:
        """
        Raise unless all these packages can be ignored on this suggestion.
        """
        self.check_not_frozen()
        packages = self.cached.payload["packages"]
        overlay_types = dict(
            self.package_overlays.filter(
                package_attribute__in=package_attributes
            ).values_list("package_attribute", "type")
        )
        matched = set(
            self.derivationclusterproposallink_set.matched()
            .filter(derivation__attribute__in=package_attributes)
            .values_list("derivation__attribute", flat=True)
        )
        errors = []
        # Only added, not found by the matcher: there is nothing to ignore.
        added = [
            a
            for a in package_attributes
            if overlay_types.get(a) == PackageOverlay.Type.ADDITIONAL
            and a not in matched
        ]
        if added:
            errors.append(
                f"Packages were added manually, remove them instead: {', '.join(added)}"
            )
        missing = [
            a for a in package_attributes if a not in packages and a not in added
        ]
        if missing:
            errors.append(f"Packages not found in the suggestion: {', '.join(missing)}")
        already_ignored = [
            a
            for a in package_attributes
            if overlay_types.get(a) == PackageOverlay.Type.IGNORED
        ]
        if already_ignored:
            errors.append(f"Packages already ignored: {', '.join(already_ignored)}")
        if errors:
            raise ValidationError({"package_attributes": errors})

    def ignore_packages(self, package_attributes: list[str]) -> None:
        """Ignore packages, updating the overlays and the cache."""
        with transaction.atomic():
            self._lock()
            self.check_ignore_packages(package_attributes)
            # A package that was added manually and then found by the matcher on rematch is both.
            # Ignoring it replaces the addition.
            added = self.package_overlays.filter(
                package_attribute__in=package_attributes,
                type=PackageOverlay.Type.ADDITIONAL,
            )
            replaced = {overlay.package_attribute for overlay in added}
            self.unlink_added_packages(replaced)
            for overlay in added:
                overlay.type = PackageOverlay.Type.IGNORED
                overlay.save(update_fields=["type"])
            for package_attribute in package_attributes:
                self.package_overlays.get_or_create(
                    package_attribute=package_attribute,
                    defaults={"type": PackageOverlay.Type.IGNORED},
                )
            if replaced:
                # Unlinking may have dropped derivations the matcher did not find.
                self._rebuild_package_cache()
            else:
                self._recompute_package_cache()

    def check_restore_packages(self, package_attributes: list[str]) -> None:
        """
        Raise unless all these packages can be restored on this suggestion.
        """
        self.check_not_frozen()
        ignored = set(
            self.package_overlays.filter(
                package_attribute__in=package_attributes,
                type=PackageOverlay.Type.IGNORED,
            ).values_list("package_attribute", flat=True)
        )
        not_ignored = [a for a in package_attributes if a not in ignored]
        if not_ignored:
            raise ValidationError(
                {
                    "package_attributes": "No ignore overlay found for these packages: "
                    + ", ".join(not_ignored)
                }
            )

    def restore_packages(self, package_attributes: list[str]) -> None:
        """Restore previously ignored packages."""
        with transaction.atomic():
            self._lock()
            self.check_restore_packages(package_attributes)
            self.package_overlays.filter(
                package_attribute__in=package_attributes,
                type=PackageOverlay.Type.IGNORED,
            ).delete()
            self._recompute_package_cache()

    def check_add_packages(self, package_attributes: list[str]) -> None:
        """
        Raise unless all these packages can be manually added to this suggestion.
        """
        self.check_not_frozen()
        packages = self.cached.payload["packages"]
        errors = []
        # Like the matcher, which leaves them out.
        tests = [a for a in package_attributes if a.startswith("tests.")]
        if tests:
            errors.append(
                "Test derivations never represent software to be distributed: "
                + ", ".join(tests)
            )
        original = [
            a for a in package_attributes if a in packages and not packages[a]["added"]
        ]
        if original:
            errors.append(
                f"Packages already part of the suggestion: {', '.join(original)}"
            )
        overlay_types = dict(
            self.package_overlays.filter(
                package_attribute__in=package_attributes
            ).values_list("package_attribute", "type")
        )
        already_added = [
            a
            for a in package_attributes
            if overlay_types.get(a) == PackageOverlay.Type.ADDITIONAL
        ]
        shown = [a for a in already_added if a in packages]
        if shown:
            errors.append(f"Packages already added: {', '.join(shown)}")
        hidden = [a for a in already_added if a not in packages]
        if hidden:
            errors.append(
                f"Packages already added, currently not in any tracked channel: {', '.join(hidden)}"
            )
        available = set(
            NixDerivation.objects.filter(
                attribute__in=package_attributes,
                parent_evaluation__in=NixEvaluation.objects.latest_completed_per_branch(),
                metadata__isnull=False,
            ).values_list("attribute", flat=True)
        )
        unavailable = [
            a
            for a in package_attributes
            if a not in available and a not in already_added and a not in tests
        ]
        if unavailable:
            errors.append(f"Not in any tracked channel: {', '.join(unavailable)}")
        if errors:
            raise ValidationError({"package_attributes": errors})

    def add_packages(self, package_attributes: list[str]) -> None:
        """Manually add packages, updating the overlays and the cache."""
        with transaction.atomic():
            self._lock()
            self.check_add_packages(package_attributes)
            linked = self.link_added_packages(set(package_attributes))
            if unlinked := [a for a in package_attributes if a not in linked]:
                raise ValidationError(
                    {
                        "package_attributes": "Packages are being processed, try again later: "
                        + ", ".join(unlinked)
                    }
                )
            # An ignored package the matcher no longer finds can't be restored, only added again.
            ignored = {
                overlay.package_attribute: overlay
                for overlay in self.package_overlays.filter(
                    package_attribute__in=package_attributes,
                    type=PackageOverlay.Type.IGNORED,
                )
            }
            # One by one rather than `bulk_create()`, so the signals record activity log events.
            for package_attribute in dict.fromkeys(package_attributes):
                if overlay := ignored.get(package_attribute):
                    overlay.type = PackageOverlay.Type.ADDITIONAL
                    overlay.save(update_fields=["type"])
                else:
                    self.package_overlays.create(
                        package_attribute=package_attribute,
                        type=PackageOverlay.Type.ADDITIONAL,
                    )
            self._rebuild_package_cache()

    def check_remove_packages(self, package_attributes: list[str]) -> None:
        """
        Raise unless all these packages can be removed from this suggestion.
        """
        self.check_not_frozen()
        added = set(
            self.package_overlays.filter(
                package_attribute__in=package_attributes,
                type=PackageOverlay.Type.ADDITIONAL,
            ).values_list("package_attribute", flat=True)
        )
        not_added = [a for a in package_attributes if a not in added]
        if not_added:
            raise ValidationError(
                {
                    "package_attributes": "Packages were not added manually: "
                    + ", ".join(not_added)
                }
            )

    def remove_packages(self, package_attributes: list[str]) -> None:
        """Remove manually added packages."""
        with transaction.atomic():
            self._lock()
            self.check_remove_packages(package_attributes)
            self.package_overlays.filter(
                package_attribute__in=package_attributes,
                type=PackageOverlay.Type.ADDITIONAL,
            ).delete()
            self.unlink_added_packages(set(package_attributes))
            self._rebuild_package_cache()

    def _recompute_package_cache(self) -> None:
        """
        Recompute the status of cached packages and maintainers from the current overlays.
        """
        from shared.cache_suggestions import (
            CachedSuggestion,
            categorize_maintainers,
            categorize_packages,
        )

        packages = categorize_packages(
            {
                attribute: CachedSuggestion.Package.model_validate(entry["package"])
                for attribute, entry in self.cached.payload["packages"].items()
            },
            # Not `self.package_overlays.all()`, which could return stale prefetched overlays.
            PackageOverlay.objects.filter(suggestion=self),
        )
        maintainer_details = {
            int(github_id): CachedSuggestion.Maintainer.model_validate(
                entry["maintainer"]
            )
            for github_id, entry in self.cached.payload["maintainers"].items()
        }
        maintainers = categorize_maintainers(
            packages,
            self.maintainer_overlays.select_related("maintainer"),
            maintainer_details,
        )
        self.cached.payload["packages"] = {
            attribute: entry.model_dump(mode="json")
            for attribute, entry in packages.items()
        }
        self.cached.payload["maintainers"] = {
            str(github_id): entry.model_dump(mode="json")
            for github_id, entry in maintainers.items()
        }
        self.cached.save()

    def _rebuild_package_cache(self) -> None:
        """
        Rebuild the cached packages, their maintainers and attribute groups from the current links and overlays.
        Unlike `_recompute_package_cache`, this picks up packages whose links changed.
        """
        from shared.cache_suggestions import (
            categorize_maintainers,
            grouped_attributes,
            linked_derivations,
            maintainer_details,
            suggestion_packages,
            unavailable_packages,
        )

        derivations = linked_derivations([self])[self.pk]
        # Not `self.package_overlays.all()`, which could return stale prefetched overlays.
        package_overlays = list(PackageOverlay.objects.filter(suggestion=self))
        packages = suggestion_packages(
            list(self.affected_version_constraints()), derivations, package_overlays
        )
        maintainers = categorize_maintainers(
            packages,
            self.maintainer_overlays.select_related("maintainer"),
            maintainer_details(derivations),
        )
        self.cached.payload["packages"] = {
            attribute: entry.model_dump(mode="json")
            for attribute, entry in packages.items()
        }
        self.cached.payload["unavailable_packages"] = unavailable_packages(
            package_overlays, packages
        )
        self.cached.payload["maintainers"] = {
            str(github_id): entry.model_dump(mode="json")
            for github_id, entry in maintainers.items()
        }
        # Added packages are among the linked derivations.
        self.cached.payload["attribute_package_groups"] = [
            group.model_dump(mode="json") for group in grouped_attributes(derivations)
        ]
        self.cached.save()

    def _cached_entry(
        self, kind: str, key: str | int, status: str, field: str, error: str
    ) -> dict:
        """
        The cached entry of this kind (`maintainers`, `url_references`) under `key`, which must have `status`.
        Otherwise raise `error` for the request `field`.
        """
        entry = self.cached.payload[kind].get(str(key))
        if entry is None or entry["status"] != status:
            raise ValidationError({field: error})
        return entry

    def check_ignore_reference(self, reference_url: str) -> None:
        """
        Raise unless this URL reference can be ignored on this suggestion.
        """
        self.check_not_frozen()
        if reference_url not in self.cached.payload["url_references"]:
            raise ValidationError(
                {"reference_url": "Reference not found in the suggestion"}
            )
        if self.reference_url_overlays.filter(
            reference_url=reference_url, type=ReferenceUrlOverlay.Type.IGNORED
        ).exists():
            raise ValidationError({"reference_url": "Reference is already ignored"})
        self._cached_entry(
            "url_references",
            reference_url,
            "active",
            "reference_url",
            "Reference is already ignored",
        )

    def ignore_reference(self, reference_url: str) -> None:
        """Ignore a URL reference, updating the overlay and the cache."""
        with transaction.atomic():
            self.check_ignore_reference(reference_url)
            entry = self.cached.payload["url_references"][reference_url]
            self.reference_url_overlays.get_or_create(
                reference_url=reference_url,
                defaults={
                    "deduplicated_name": entry["reference"]["name"],
                    "type": ReferenceUrlOverlay.Type.IGNORED,
                },
            )
            entry["status"] = "ignored"
            self.cached.save()

    def check_restore_reference(self, reference_url: str) -> None:
        """
        Raise unless this URL reference can be restored on this suggestion.
        """
        self.check_not_frozen()
        self._cached_entry(
            "url_references",
            reference_url,
            "ignored",
            "reference_url",
            "Reference not found in ignored references",
        )
        if not self.reference_url_overlays.filter(
            reference_url=reference_url, type=ReferenceUrlOverlay.Type.IGNORED
        ).exists():
            raise ValidationError(
                {"reference_url": "No ignore overlay found for this reference"}
            )

    def restore_reference(self, reference_url: str) -> None:
        """Restore a previously ignored URL reference."""
        with transaction.atomic():
            self.check_restore_reference(reference_url)
            self.reference_url_overlays.filter(
                reference_url=reference_url, type=ReferenceUrlOverlay.Type.IGNORED
            ).delete()
            self.cached.payload["url_references"][reference_url]["status"] = "active"
            self.cached.save()

    def _original_maintainer(self, github_id: int) -> dict | None:
        """
        The cached entry of this maintainer, unless absent or added by hand.
        """
        entry = self.cached.payload["maintainers"].get(str(github_id))
        if entry is None or entry["status"] == "added":
            return None
        return entry

    def check_ignore_maintainer(self, github_id: int) -> None:
        """
        Raise unless this maintainer can be ignored on this suggestion.
        """
        self.check_not_frozen()
        if self._original_maintainer(github_id) is None:
            raise ValidationError(
                {"github_id": "Maintainer not found in original maintainers"}
            )
        if self.maintainer_overlays.filter(
            maintainer__github_id=github_id, type=MaintainerOverlay.Type.IGNORED
        ).exists():
            raise ValidationError({"github_id": "Maintainer is already ignored"})
        self._cached_entry(
            "maintainers",
            github_id,
            "active",
            "github_id",
            "Maintainer is already ignored",
        )

    def ignore_maintainer(self, github_id: int) -> None:
        """Ignore a maintainer, updating the overlay and the cache."""
        with transaction.atomic():
            self.check_ignore_maintainer(github_id)
            maintainer = NixMaintainer.objects.get(github_id=github_id)
            edit, created = self.maintainer_overlays.get_or_create(
                maintainer=maintainer,
                defaults={"type": MaintainerOverlay.Type.IGNORED},
            )
            if not created and edit.type != MaintainerOverlay.Type.IGNORED:
                edit.type = MaintainerOverlay.Type.IGNORED
                edit.save()
            self.cached.payload["maintainers"][str(github_id)]["status"] = "ignored"
            self.cached.save()

    def check_restore_maintainer(self, github_id: int) -> None:
        """
        Raise unless this maintainer can be restored on this suggestion.
        """
        self.check_not_frozen()
        self._cached_entry(
            "maintainers",
            github_id,
            "ignored",
            "github_id",
            "Maintainer not found in ignored maintainers",
        )
        if not self.maintainer_overlays.filter(
            maintainer__github_id=github_id, type=MaintainerOverlay.Type.IGNORED
        ).exists():
            raise ValidationError(
                {"github_id": "No ignore overlay found for this maintainer"}
            )

    def restore_maintainer(self, github_id: int) -> None:
        """Restore a previously ignored maintainer."""
        with transaction.atomic():
            self.check_restore_maintainer(github_id)
            self.maintainer_overlays.filter(
                maintainer__github_id=github_id, type=MaintainerOverlay.Type.IGNORED
            ).delete()
            self.cached.payload["maintainers"][str(github_id)]["status"] = "active"
            self.cached.save()

    def _is_original_maintainer(self, github_handle: str) -> bool:
        return any(
            entry["status"] != "added"
            and entry["maintainer"]["github"] == github_handle
            for entry in self.cached.payload["maintainers"].values()
        )

    def add_maintainer(self, github_handle: str) -> NixMaintainer:
        """Manually add a maintainer that is not part of the original maintainers."""
        # FIXME(@fricklerhandwerk): Extract helper into utilities collection.
        from shared.cache_suggestions import to_dict

        # FIXME(@fricklerhandwerk): Extract applicaton-specific GitHub-related logic into separate module.
        from shared.github import fetch_user_info

        # NOTE(@florentc): Spares a GitHub request for a suggestion already known to be frozen.
        # The check that counts runs under the lock below.
        self._raise_if_frozen()
        if self._is_original_maintainer(github_handle):
            raise ValidationError({"github_handle": "Already a maintainer"})

        maintainer = NixMaintainer.objects.filter(github=github_handle).first()
        if maintainer is None:
            gh_user = fetch_user_info(github_handle)
            if gh_user is None:
                raise ValidationError(
                    {"github_handle": "Could not fetch maintainer from GitHub"}
                )
            maintainer, _ = NixMaintainer.objects.update_or_create(
                github_id=gh_user["id"],
                defaults={
                    "github": gh_user["login"],
                    "name": gh_user.get("name"),
                    "email": gh_user.get("email"),
                },
            )

        with transaction.atomic():
            self.check_not_frozen()
            # The handle may have resolved to an original maintainer known under another handle.
            if self._original_maintainer(maintainer.github_id) is not None:
                raise ValidationError({"github_handle": "Already a maintainer"})

            edit, created = self.maintainer_overlays.get_or_create(
                maintainer=maintainer,
                defaults={"type": MaintainerOverlay.Type.ADDITIONAL},
            )
            if not created and edit.type != MaintainerOverlay.Type.ADDITIONAL:
                edit.type = MaintainerOverlay.Type.ADDITIONAL
                edit.save()

            self.cached.payload["maintainers"][str(maintainer.github_id)] = {
                "maintainer": to_dict(maintainer),
                "status": "added",
                "orphan": False,
            }
            self.cached.save()

        return maintainer

    def delete_maintainer(self, github_id: int) -> None:
        """Delete a maintainer that was manually added."""
        with transaction.atomic():
            self.check_not_frozen()
            self._cached_entry(
                "maintainers",
                github_id,
                "added",
                "github_id",
                "Only manually added maintainers can be deleted",
            )
            overlay = self.maintainer_overlays.filter(
                maintainer__github_id=github_id, type=MaintainerOverlay.Type.ADDITIONAL
            ).first()
            if not overlay:
                raise ValidationError(
                    {"github_id": "No add overlay found for this maintainer"}
                )

            overlay.delete()
            del self.cached.payload["maintainers"][str(github_id)]
            self.cached.save()

    def set_comment(self, comment: str | None) -> None:
        """Update the free-text comment independently of status changes."""
        self.comment = comment or None
        self.save(update_fields=["comment"])

    def check_set_in_issue_draft(self, in_issue_draft: bool) -> None:
        """
        Raise unless this suggestion can be put in or taken out of the issue draft.
        """
        candidate = copy(self)
        candidate.in_issue_draft = in_issue_draft
        candidate.full_clean()

    def set_in_issue_draft(self, in_issue_draft: bool) -> None:
        """Add or remove this suggestion from the issue draft bundle."""
        self.in_issue_draft = in_issue_draft
        self.full_clean()
        self.save(update_fields=["in_issue_draft"])

    def check_change_status(
        self,
        status: SuggestionStatus,
        rejection_reason: RejectionReason | None = None,
        comment: str | None = None,
    ) -> None:
        """
        Raise unless this suggestion can move to the given status.

        Mirrors what the database would reject anyway, so that a caller acting on
        several suggestions at once can tell beforehand which ones it cannot handle.
        """
        if status == self.status:
            raise ValidationError({"status": f"Already in status '{self.status}'"})
        if (self.status, status) not in STATUS_TRANSITIONS:
            raise ValidationError(
                {
                    "status": f"Invalid status transition from '{self.status}' to '{status}'"
                }
            )
        candidate = copy(self)
        candidate.status = status
        candidate.rejection_reason = rejection_reason
        if comment:
            candidate.comment = comment
        if status != SuggestionStatus.ACCEPTED:
            candidate.in_issue_draft = False
        candidate.full_clean()

    def change_status(
        self,
        status: SuggestionStatus,
        rejection_reason: RejectionReason | None = None,
        comment: str | None = None,
    ) -> None:
        if status == self.status:
            raise ValidationError({"status": f"Already in status '{self.status}'"})

        # Automatically remove from issue draft when changing status away from accepted
        if status != SuggestionStatus.ACCEPTED:
            self.in_issue_draft = False

        self.status = status
        self.rejection_reason = rejection_reason
        if comment:
            self.comment = comment
        self.full_clean()
        try:
            self.save()
        except InternalError:
            raise ValidationError(
                {
                    "status": f"Invalid status transition from '{self.status}' to '{status}'"
                }
            )

    def clean(self) -> None:
        if self.status == SuggestionStatus.REJECTED:
            if self.rejection_reason is None and not self.comment:
                raise ValidationError(
                    {
                        "rejection_reason": "Rejecting a suggestion requires a reason or a comment"
                    }
                )
            elif self.rejection_reason in (
                None,  # when comment is set
                self.RejectionReason.EXCLUSIVELY_HOSTED_SERVICE,
                self.RejectionReason.MAX_MATCHES_EXCEEDED,
                self.RejectionReason.NOT_IN_NIXPKGS,
                self.RejectionReason.HARDWARE_ONLY_CPE,
                self.RejectionReason.KNOWN_VULNERABILITY,
                self.RejectionReason.FIXED_IN_NIXPKGS,
            ):
                pass
            else:
                raise ValidationError(
                    {"rejection_reason": "Unhandled rejection reason"}
                )
        else:
            if self.rejection_reason is not None:
                raise ValidationError(
                    {
                        "rejection_reason": "Cannot set rejection reason on suggeston that is not rejected"
                    }
                )
        if (self.too_many_matches_count is None) != (
            self.too_many_matches_limit is None
        ):
            raise ValidationError(
                {
                    "too_many_matches_count": "Too many matches requires both the match count and the limit"
                }
            )
        if self.in_issue_draft and self.status != SuggestionStatus.ACCEPTED:
            raise ValidationError(
                {
                    "in_issue_draft": "A suggestion can only be in an issue draft when it is accepted"
                }
            )

    def save(self, *args: Any, **kwargs: Any) -> None:
        # Automatically remove from issue draft when changing status away from accepted
        if self.status != SuggestionStatus.ACCEPTED:
            self.in_issue_draft = False
        super().save(*args, **kwargs)

    class Meta:  # type: ignore[override]
        triggers = [
            pgtrigger.FSM(
                name="status_fsm",
                field="status",
                transitions=STATUS_TRANSITIONS,
            ),
        ]

    @property
    def is_active_algorithm_match(self) -> bool:
        return self.algorithm_version == self.CURRENT_ALGORITHM_VERSION


@pghistory.track(
    pghistory.ManualEvent("maintainer.add"),
    pghistory.ManualEvent("maintainer.delete"),
    pghistory.ManualEvent("maintainer.restore"),
    pghistory.ManualEvent("maintainer.ignore"),
)
class MaintainerOverlay(Overlay):
    """
    An element in the overlay set of maintainers of a suggestion.
    """

    maintainer = models.ForeignKey(NixMaintainer, on_delete=models.PROTECT)
    suggestion = models.ForeignKey(
        CVEDerivationClusterProposal,
        related_name="maintainer_overlays",
        on_delete=models.CASCADE,
    )

    class Meta(Overlay.Meta):
        constraints = [
            # Ensures that a maintainer can only be added or removed once per
            # suggestion.
            models.UniqueConstraint(
                fields=["suggestion", "maintainer"],
                name="unique_maintainer_overlay_per_suggestion",
            )
        ]


@pghistory.track(
    pghistory.ManualEvent("package.restore"),
    pghistory.ManualEvent("package.ignore"),
    pghistory.ManualEvent("package.add"),
    pghistory.ManualEvent("package.delete"),
)
class PackageOverlay(Overlay):
    """
    An element in the overlay set of packages of a suggestion.
    """

    package_attribute = models.CharField(max_length=255)

    suggestion = models.ForeignKey(
        CVEDerivationClusterProposal,
        related_name="package_overlays",
        on_delete=models.CASCADE,
    )

    class Meta(Overlay.Meta):
        constraints = [
            models.UniqueConstraint(
                fields=["suggestion", "package_attribute"],
                name="unique_package_overlay_per_suggestion",
            )
        ]


@pghistory.track(
    pghistory.ManualEvent("reference.restore"),
    pghistory.ManualEvent("reference.ignore"),
)
class ReferenceUrlOverlay(Overlay):
    """
    A single manual overlay of the list of references of a suggestion.
    These overlays are per url, so one overlay may apply to several references which share the same URL.
    """

    reference_url = models.URLField(max_length=2048, blank=True)
    deduplicated_name = models.CharField(
        max_length=512, blank=True
    )  # Used as a base for the activity log events
    suggestion = models.ForeignKey(
        CVEDerivationClusterProposal,
        related_name="reference_url_overlays",
        on_delete=models.CASCADE,
    )

    class Meta(Overlay.Meta):
        constraints = [
            # Ensures that a reference can only be added or removed once per
            # suggestion.
            models.UniqueConstraint(
                fields=["suggestion", "reference_url"],
                name="unique_reference_url_overlay_per_suggestion",
            )
        ]


@receiver(post_save, sender=PackageOverlay)
def track_package_overlay_save(
    sender: type[PackageOverlay],
    instance: PackageOverlay,
    created: bool,
    update_fields: frozenset[str] | None = None,
    **kwargs: Any,
) -> None:
    # An addition turns into an ignore when the matcher finds the package too, see `ignore_packages()`.
    if created or (update_fields and "type" in update_fields):
        label = (
            "package.add"
            if instance.type == PackageOverlay.Type.ADDITIONAL
            else "package.ignore"
        )
        pghistory.create_event(
            obj=instance,
            label=label,
        )


@receiver(post_delete, sender=PackageOverlay)
def track_package_overlay_delete(
    sender: type[PackageOverlay], instance: PackageOverlay, **kwargs: Any
) -> None:
    label = (
        "package.delete"
        if instance.type == PackageOverlay.Type.ADDITIONAL
        else "package.restore"
    )
    pghistory.create_event(
        obj=instance,
        label=label,
    )


@receiver(post_save, sender=MaintainerOverlay)
def track_maintainer_overlay_save(
    sender: type[MaintainerOverlay],
    instance: MaintainerOverlay,
    created: bool,
    **kwargs: Any,
) -> None:
    if created:
        label = (
            "maintainer.add"
            if instance.type == MaintainerOverlay.Type.ADDITIONAL
            else "maintainer.ignore"
        )
        pghistory.create_event(
            obj=instance,
            label=label,
        )


@receiver(post_delete, sender=MaintainerOverlay)
def track_maintainer_overlay_delete(
    sender: type[MaintainerOverlay], instance: MaintainerOverlay, **kwargs: Any
) -> None:
    label = (
        "maintainer.delete"
        if instance.type == MaintainerOverlay.Type.ADDITIONAL
        else "maintainer.restore"
    )
    pghistory.create_event(
        obj=instance,
        label=label,
    )


@receiver(post_save, sender=ReferenceUrlOverlay)
def track_reference_overlay_save(
    sender: type[ReferenceUrlOverlay],
    instance: ReferenceUrlOverlay,
    created: bool,
    **kwargs: Any,
) -> None:
    if created:
        if instance.type == ReferenceUrlOverlay.Type.IGNORED:
            pghistory.create_event(
                obj=instance,
                label="reference.ignore",
            )


@receiver(post_delete, sender=ReferenceUrlOverlay)
def track_reference_overlay_delete(
    sender: type[ReferenceUrlOverlay], instance: ReferenceUrlOverlay, **kwargs: Any
) -> None:
    if instance.type == ReferenceUrlOverlay.Type.IGNORED:
        pghistory.create_event(
            obj=instance,
            label="reference.restore",
        )


class ProvenanceFlags(IntFlag, boundary=STRICT):
    CPE_MATCH = 1 << 7
    PACKAGE_NAME_MATCH = 1 << 0
    PRODUCT_MATCH = 1 << 6
    VERSION_CONSTRAINT_INRANGE = 1 << 1
    VERSION_CONSTRAINT_OUTOFRANGE = 1 << 2
    NO_SOURCE_VERSION_CONSTRAINT = 1 << 3
    # Whether the hardware constraint is matched for this derivation.
    HARDWARE_CONSTRAINT_INRANGE = 1 << 4
    KERNEL_CONSTRAINT_INRANGE = 1 << 5
    # Linked because a user added the package, not by the matcher.
    MANUAL = 1 << 8


class ProvenanceQuerySet(models.QuerySet):
    def manual(self) -> "ProvenanceQuerySet":
        """Links to packages added by a user."""
        return self.annotate(
            manual_flag=F("provenance_flags").bitand(ProvenanceFlags.MANUAL.value)
        ).exclude(manual_flag=0)

    def matched(self) -> "ProvenanceQuerySet":
        """Links the matcher made, possibly to packages also added by a user."""
        return self.exclude(provenance_flags=ProvenanceFlags.MANUAL)


class DerivationClusterProposalLink(models.Model):
    """
    A link between a NixDerivation and a CVEDerivationClusterProposal.
    """

    proposal = models.ForeignKey(CVEDerivationClusterProposal, on_delete=models.CASCADE)

    derivation = models.ForeignKey(NixDerivation, on_delete=models.PROTECT)

    # TODO: how to design the integrity here?
    # we probably want to add a fancy check here.
    provenance_flags = models.IntegerField()

    objects = ProvenanceQuerySet.as_manager()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["proposal", "derivation"],
                name="unique_derivation_per_proposal",
            )
        ]


class PackageClusterProposalLink(models.Model):
    proposal = models.ForeignKey(
        CVEDerivationClusterProposal,
        on_delete=models.CASCADE,
        related_name="package_links",
    )
    package = models.ForeignKey(
        Package,
        # Merging packages deletes the source package; refreshing the suggestion rebuilds its links.
        on_delete=models.CASCADE,
        related_name="cve_links",
    )
    provenance_flags = models.IntegerField()

    objects = ProvenanceQuerySet.as_manager()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["proposal", "package"],
                name="unique_package_per_proposal",
            )
        ]
