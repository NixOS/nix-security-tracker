from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers as drf

from shared.cache_suggestions import CachedSuggestion
from shared.cvss import compute_cvss_fields
from shared.logs.batches import (
    FoldedCreationEvent,
    FoldedEventType,
    FoldedMaintainerEvent,
    FoldedPackageEvent,
    FoldedReferenceEvent,
    FoldedStatusEvent,
    batch_events,
)
from shared.logs.events import remove_canceling_events
from shared.logs.fetchers import fetch_suggestion_events
from shared.models.linkage import CVEDerivationClusterProposal


class SuggestionStatus(drf.ModelSerializer):
    """Serializer for suggestion status changes (accept/reject/reset)."""

    rejection_reason = drf.ChoiceField(
        choices=CVEDerivationClusterProposal.RejectionReason.choices,
        required=False,
        allow_null=True,
        allow_blank=False,
        help_text="Reason for rejection. Required when status is 'rejected' (unless comment is provided).",
    )

    class Meta:
        model = CVEDerivationClusterProposal
        extra_kwargs = {"status": {"required": True}}
        fields = ["status", "rejection_reason", "comment"]

    def to_representation(self, instance: CVEDerivationClusterProposal) -> dict:
        result = super().to_representation(instance)
        if instance.status != CVEDerivationClusterProposal.Status.REJECTED:
            result.pop("rejection_reason", None)
        if not instance.comment:
            result.pop("comment", None)
        return result


class SuggestionReferenceUpdate(drf.Serializer):
    """Request body for ignore/restore reference PATCH operations."""

    reference_url = drf.URLField(
        max_length=2048,
        help_text="URL of the reference to ignore or restore.",
    )
    ignored = drf.BooleanField(
        help_text="Set to true to ignore the reference, false to restore it.",
    )


class SuggestionMaintainerUpdate(drf.Serializer):
    """Request body for ignore/restore maintainer PATCH operations."""

    github_id = drf.IntegerField(
        help_text="GitHub ID of the maintainer to ignore or restore.",
    )
    ignored = drf.BooleanField(
        help_text="Set to true to ignore the maintainer, false to restore it.",
    )


class SuggestionMaintainerAdd(drf.Serializer):
    """Request body for adding a maintainer that is not part of the original maintainers."""

    github_handle = drf.CharField(
        max_length=200,
        help_text="GitHub handle of the maintainer to add.",
    )


class SuggestionMaintainerDelete(drf.Serializer):
    """Request body for deleting a manually added maintainer."""

    github_id = drf.IntegerField(
        help_text="GitHub ID of the manually added maintainer to delete.",
    )


class SuggestionPackageUpdate(drf.Serializer):
    """Request body for ignore/restore package PATCH operations."""

    package_attributes = drf.ListField(
        child=drf.CharField(max_length=255),
        allow_empty=False,
        help_text="Attribute names to ignore or restore in one go.",
    )
    ignored = drf.BooleanField(
        help_text="True to ignore, false to restore.",
    )


class SuggestionPackageAdd(drf.Serializer):
    """Request body for manually adding packages that the matcher did not find."""

    package_attributes = drf.ListField(
        child=drf.CharField(max_length=255),
        allow_empty=False,
        help_text="Attribute names to add in one go.",
    )


class SuggestionPackageDelete(drf.Serializer):
    """Query parameters for deleting manually added packages."""

    package_attributes = drf.ListField(
        child=drf.CharField(max_length=255),
        allow_empty=False,
        help_text="Attribute names of the manually added packages to delete.",
    )


class SuggestionComment(drf.Serializer):
    """Serializer for reading or updating a suggestion comment."""

    comment = drf.CharField(
        allow_null=True,
        allow_blank=True,
        required=True,
        max_length=1000,
        help_text="Free-text comment. Set to empty string to clear.",
    )


class SuggestionBundle(drf.Serializer):
    """Request/response body for adding or removing a suggestion from the issue draft."""

    in_issue_draft = drf.BooleanField(
        help_text="Set to true to add the suggestion to the issue draft, false to remove it.",
    )


class BulkResult(drf.Serializer):
    """Response body for a successful bulk operation."""

    affected = drf.IntegerField(
        help_text="Number of suggestions the operation was applied to.",
    )


class BulkError(drf.Serializer):
    """
    Response body for a bulk operation rejected by at least one selected suggestion.

    Bulk operations are all-or-nothing: when this is returned, nothing was modified.
    """

    detail = drf.CharField(
        help_text="Human readable summary of the failure.",
    )
    reasons = drf.DictField(
        child=drf.DictField(child=drf.ListField(child=drf.CharField())),
        help_text=(
            "Reasons why the operation was refused, keyed by suggestion id, then by field name."
        ),
    )


class IssueDraftPublish(drf.Serializer):
    """Request body for publishing the issue draft (all bundled suggestions) as one issue."""

    title = drf.CharField(
        max_length=500,
        help_text="Title of the GitHub issue to create from the bundled suggestions.",
    )


class MetricHumanReadableItem(drf.Serializer):
    label = drf.CharField()
    value = drf.CharField()


class Metric(drf.Serializer):
    format = drf.CharField()
    vector_string = drf.CharField()
    base_score = drf.FloatField(allow_null=True)
    base_severity = drf.CharField(allow_null=True)
    human_readable = MetricHumanReadableItem(many=True, allow_null=True)


class Maintainer(drf.Serializer):
    name = drf.CharField(allow_null=True)
    email = drf.CharField(allow_null=True)
    github = drf.CharField()
    matrix = drf.CharField(allow_null=True)
    github_id = drf.IntegerField()


class SuggestionPackageOnBranch(drf.Serializer):
    version = drf.CharField(allow_null=True)
    status = drf.CharField(allow_null=True)
    updated = drf.DateTimeField(allow_null=True)
    src_position = drf.CharField(allow_null=True)


class SuggestionPackage(drf.Serializer):
    branches = drf.DictField(child=SuggestionPackageOnBranch())
    derivation_ids = drf.ListField(child=drf.IntegerField())
    maintainer_ids = drf.ListField(
        child=drf.IntegerField(),
        help_text="GitHub IDs of the package maintainers, with details at the suggestion top level.",
    )
    description = drf.CharField(allow_null=True)


class SuggestionStatusPackage(drf.Serializer):
    """A package of a suggestion, along with whether it is ignored."""

    package = SuggestionPackage()
    status = drf.ChoiceField(
        choices=[status.value for status in CachedSuggestion.PackageStatus]
    )
    added = drf.BooleanField(
        help_text="Added by hand rather than found by the matcher. Such packages can be deleted, but not ignored."
    )


class SuggestionStatusPackages(drf.DictField):
    """Packages of a suggestion, keyed by attribute."""

    child = SuggestionStatusPackage()


class PackageGroup(drf.Serializer):
    """Attributes that belong to the same package."""

    package_id = drf.IntegerField()
    name = drf.CharField()
    homepage = drf.CharField(allow_null=True)
    description = drf.CharField(allow_null=True)
    attributes = drf.ListField(child=drf.CharField())


class SuggestionAffectedProduct(drf.Serializer):
    name = drf.CharField()
    version_constraints = drf.ListField(child=drf.ListField(child=drf.CharField()))
    cpes = drf.ListField(child=drf.CharField())


class SuggestionUrlReference(drf.Serializer):
    url = drf.CharField()
    name = drf.CharField()
    tags = drf.ListField(child=drf.CharField())


class SuggestionStatusUrlReference(drf.Serializer):
    """A URL reference of a suggestion, along with whether it is ignored."""

    reference = SuggestionUrlReference()
    status = drf.ChoiceField(
        choices=[status.value for status in CachedSuggestion.UrlReferenceStatus]
    )


class SuggestionStatusUrlReferences(drf.DictField):
    """URL references of a suggestion, keyed by URL."""

    child = SuggestionStatusUrlReference()


class SuggestionStatusMaintainer(drf.Serializer):
    """A maintainer of a suggestion, along with whether it is ignored or added by hand."""

    maintainer = Maintainer()
    status = drf.ChoiceField(
        choices=[status.value for status in CachedSuggestion.MaintainerStatus]
    )
    orphan = drf.BooleanField(
        help_text="Whether this original maintainer no longer has any active package. Always false for maintainers added by hand.",
    )


class SuggestionStatusMaintainers(drf.DictField):
    """Maintainers of a suggestion, keyed by GitHub ID."""

    child = SuggestionStatusMaintainer()


class ActivityLogReference(drf.Serializer):
    url = drf.CharField()
    name = drf.CharField(allow_null=True)


class ActivityLogEntry(drf.Serializer):
    action = drf.CharField()
    timestamp = drf.DateTimeField()
    username = drf.CharField(allow_null=True)
    status_value = drf.CharField(allow_null=True, default=None)
    rejection_reason = drf.CharField(allow_null=True, default=None)
    package_names = drf.ListField(child=drf.CharField(), default=list)
    maintainers = Maintainer(many=True, default=list)
    references = ActivityLogReference(many=True, default=list)


class Suggestion(drf.Serializer):
    """Suggestion (proposal linking a CVE to derivations)."""

    id = drf.IntegerField(source="pk")
    status = drf.ChoiceField(choices=CVEDerivationClusterProposal.Status.choices)
    rejection_reason = drf.ChoiceField(
        choices=CVEDerivationClusterProposal.RejectionReason.choices,
        allow_null=True,
        required=False,
    )
    comment = drf.CharField(allow_null=True, required=False)
    in_issue_draft = drf.BooleanField()
    issue_code = drf.CharField(
        source="nixpkgs_issue.code", allow_null=True, required=False
    )

    # Fields from the cached payload
    cve_id = drf.SerializerMethodField()
    title = drf.SerializerMethodField()
    description = drf.SerializerMethodField()
    affected_products = drf.SerializerMethodField()
    packages = drf.SerializerMethodField()
    unavailable_packages = drf.SerializerMethodField()
    # for UI grouping.
    attribute_package_groups = drf.SerializerMethodField()
    metrics = drf.SerializerMethodField()
    maintainers = drf.SerializerMethodField()
    url_references = drf.SerializerMethodField()

    # Optional inlined activity log.
    # Null unless requested via the `activity_log` query param.
    # Lets the frontend seed the activity-log query as initial data and avoid a separate request per suggestion.
    activity_log = drf.SerializerMethodField(allow_null=True)

    def _payload(self, obj: CVEDerivationClusterProposal) -> dict:
        return obj.cached.payload

    @extend_schema_field(drf.CharField())
    def get_cve_id(self, obj: CVEDerivationClusterProposal) -> str:
        return self._payload(obj)["cve_id"]

    @extend_schema_field(drf.CharField())
    def get_title(self, obj: CVEDerivationClusterProposal) -> str:
        return self._payload(obj)["title"]

    @extend_schema_field(drf.CharField(allow_null=True))
    def get_description(self, obj: CVEDerivationClusterProposal) -> str | None:
        return self._payload(obj)["description"]

    @extend_schema_field(SuggestionAffectedProduct(many=True))
    def get_affected_products(self, obj: CVEDerivationClusterProposal) -> list:
        data = self._payload(obj)["affected_products"]
        return [
            SuggestionAffectedProduct(v | {"name": k}).data for k, v in data.items()
        ]

    @extend_schema_field(SuggestionStatusPackages())
    def get_packages(self, obj: CVEDerivationClusterProposal) -> dict:
        return SuggestionStatusPackages().to_representation(
            self._payload(obj)["packages"]
        )

    @extend_schema_field(
        drf.ListField(
            child=drf.CharField(),
            help_text="Packages added by hand that are currently not in any tracked channel.",
        )
    )
    def get_unavailable_packages(self, obj: CVEDerivationClusterProposal) -> list[str]:
        return self._payload(obj)["unavailable_packages"]

    @extend_schema_field(PackageGroup(many=True))
    def get_attribute_package_groups(self, obj: CVEDerivationClusterProposal) -> list:
        data = self._payload(obj)["attribute_package_groups"]
        return list(PackageGroup(data, many=True).data)

    @extend_schema_field(Metric(many=True))
    def get_metrics(self, obj: CVEDerivationClusterProposal) -> list:
        metrics = self._payload(obj)["metrics"]
        result = []
        for m in metrics:
            fields = compute_cvss_fields(m)
            result.append(
                Metric(
                    {
                        "format": m.get("format"),
                        "vector_string": m.get("vector_string"),
                        "base_score": fields.base_score,
                        "base_severity": fields.base_severity,
                        "human_readable": fields.human_readable,
                    }
                ).data
            )
        return result

    @extend_schema_field(SuggestionStatusMaintainers())
    def get_maintainers(self, obj: CVEDerivationClusterProposal) -> dict:
        return SuggestionStatusMaintainers().to_representation(
            self._payload(obj)["maintainers"]
        )

    @extend_schema_field(SuggestionStatusUrlReferences())
    def get_url_references(self, obj: CVEDerivationClusterProposal) -> dict:
        return SuggestionStatusUrlReferences().to_representation(
            self._payload(obj)["url_references"]
        )

    @extend_schema_field(ActivityLogEntry(many=True))
    def get_activity_log(self, obj: CVEDerivationClusterProposal) -> list | None:
        if not self.context.get("include_activity_log"):
            return None
        activity_logs = self.context.get("activity_logs")
        if activity_logs is not None and obj.pk in activity_logs:
            data = activity_logs[obj.pk]
        else:
            # Single-object fallback (e.g. retrieve) when no batched map is provided.
            data = build_activity_log_map([obj.pk]).get(obj.pk, [])
        return list(ActivityLogEntry(data, many=True).data)

    def to_representation(self, instance: CVEDerivationClusterProposal) -> dict:
        result = super().to_representation(instance)
        if instance.status != CVEDerivationClusterProposal.Status.REJECTED:
            result.pop("rejection_reason", None)
        if instance.status != CVEDerivationClusterProposal.Status.PUBLISHED:
            result.pop("issue_code", None)
        if not instance.comment:
            result.pop("comment", None)
        return result


class SharedPackage(drf.Serializer):
    """The status every selected suggestion gives a package."""

    status = drf.ChoiceField(
        choices=[status.value for status in CachedSuggestion.PackageStatus]
    )


class SharedMaintainer(drf.Serializer):
    """A maintainer every selected suggestion came with, with the same status."""

    maintainer = Maintainer()
    status = drf.ChoiceField(
        choices=[
            CachedSuggestion.MaintainerStatus.ACTIVE.value,
            CachedSuggestion.MaintainerStatus.IGNORED.value,
        ]
    )


class SuggestionSharedState(drf.Serializer):
    """
    What a whole selection of suggestions has in common, source for allowed bulk operations.
    """

    status = drf.ChoiceField(
        choices=CVEDerivationClusterProposal.Status.choices,
        allow_null=True,
        help_text="The status shared by the whole selection, null when they differ.",
    )
    in_issue_draft = drf.BooleanField(
        allow_null=True,
        help_text="Whether the whole selection is in the issue draft, or out of it, null when it is mixed.",
    )
    comment = drf.CharField(
        allow_null=True,
        allow_blank=True,
        help_text="The comment shared by the whole selection, empty when they all hold none, null when they differ.",
    )
    packages = drf.DictField(
        child=SharedPackage(),
        help_text="Packages every selected suggestion holds with the same status, keyed by attribute.",
    )
    maintainers = drf.DictField(
        child=SharedMaintainer(),
        help_text="Maintainers every selected suggestion came with, with the same status, keyed by GitHub ID. Maintainers added by hand are left out.",
    )
    url_references = drf.DictField(
        child=SuggestionStatusUrlReference(),
        help_text="URL references every selected suggestion holds with the same status, keyed by URL.",
    )


# FIXME(@florentc): Eventually we'll want to:
# - remove cancelling events: at the model level through a proper debouncing implementation
# - batch events: at the frontend level as it's presentation-related
def folded_event_to_dict(event: FoldedEventType) -> dict:
    """Convert a FoldedEventType Pydantic model to a plain dict for serialization."""
    base: dict = {
        "action": event.action,
        "timestamp": event.timestamp,
        "username": event.username,
        "status_value": None,
        "rejection_reason": None,
        "package_names": [],
        "maintainers": [],
        "references": [],
    }
    if isinstance(event, FoldedCreationEvent):
        base["rejection_reason"] = event.rejection_reason
    elif isinstance(event, FoldedStatusEvent):
        base["status_value"] = event.status_value
        base["rejection_reason"] = event.rejection_reason
    elif isinstance(event, FoldedPackageEvent):
        base["package_names"] = event.package_names
    elif isinstance(event, FoldedMaintainerEvent):
        base["maintainers"] = [dict(m) for m in event.maintainers]
    elif isinstance(event, FoldedReferenceEvent):
        base["references"] = [dict(r) for r in event.references]
    return base


def build_activity_log_map(suggestion_ids: list[int]) -> dict[int, list[dict]]:
    """Build the folded, serializable activity log for several suggestions at once."""
    # FIXME(@florentc): Eventually we'll want to:
    # - remove cancelling events: at the model level through a proper debouncing implementation
    # - batch events: at the frontend level as it's presentation-related
    if not suggestion_ids:
        return {}

    raw_events_by_id = fetch_suggestion_events(suggestion_ids)
    result: dict[int, list[dict]] = {}
    for suggestion_id, raw_events in raw_events_by_id.items():
        deduplicated = remove_canceling_events(raw_events, sort=True)
        folded = batch_events(deduplicated)
        result[suggestion_id] = [folded_event_to_dict(e) for e in folded]
    return result
