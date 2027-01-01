from drf_spectacular.utils import extend_schema_field, extend_schema_serializer
from rest_framework import serializers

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


class SuggestionReferenceUpdateSerializer(serializers.Serializer):
    """Request body for ignore/restore reference PATCH operations."""

    reference_url = serializers.URLField(
        max_length=2048,
        help_text="URL of the reference to ignore or restore.",
    )
    ignored = serializers.BooleanField(
        help_text="Set to true to ignore the reference, false to restore it.",
    )


class SuggestionMaintainerUpdateSerializer(serializers.Serializer):
    """Request body for ignore/restore maintainer PATCH operations."""

    github_id = serializers.IntegerField(
        help_text="GitHub ID of the maintainer to ignore or restore.",
    )
    ignored = serializers.BooleanField(
        help_text="Set to true to ignore the maintainer, false to restore it.",
    )


class SuggestionMaintainerAddSerializer(serializers.Serializer):
    """Request body for adding a maintainer that is not part of the original maintainers."""

    github_handle = serializers.CharField(
        max_length=200,
        help_text="GitHub handle of the maintainer to add.",
    )


class SuggestionMaintainerDeleteSerializer(serializers.Serializer):
    """Request body for deleting a manually added maintainer."""

    github_id = serializers.IntegerField(
        help_text="GitHub ID of the manually added maintainer to delete.",
    )


class SuggestionPackageUpdateSerializer(serializers.Serializer):
    """Request body for ignore/restore package PATCH operations."""

    package_attributes = serializers.ListField(
        child=serializers.CharField(max_length=255),
        allow_empty=False,
        help_text="Attribute names to ignore or restore in one go.",
    )
    ignored = serializers.BooleanField(
        help_text="True to ignore, false to restore.",
    )


class SuggestionPackageAddSerializer(serializers.Serializer):
    """Request body for manually adding packages that the matcher did not find."""

    package_attributes = serializers.ListField(
        child=serializers.CharField(max_length=255),
        allow_empty=False,
        help_text="Attribute names to add in one go.",
    )


class SuggestionPackageDeleteSerializer(serializers.Serializer):
    """Query parameters for deleting manually added packages."""

    package_attributes = serializers.ListField(
        child=serializers.CharField(max_length=255),
        allow_empty=False,
        help_text="Attribute names of the manually added packages to delete.",
    )


class SuggestionCommentSerializer(serializers.Serializer):
    """Serializer for reading or updating a suggestion comment."""

    comment = serializers.CharField(
        allow_null=True,
        allow_blank=True,
        required=True,
        max_length=1000,
        help_text="Free-text comment. Set to empty string to clear.",
    )


class SuggestionBundleSerializer(serializers.Serializer):
    """Request/response body for adding or removing a suggestion from the issue draft."""

    in_issue_draft = serializers.BooleanField(
        help_text="Set to true to add the suggestion to the issue draft, false to remove it.",
    )


class BulkResultSerializer(serializers.Serializer):
    """Response body for a successful bulk operation."""

    affected = serializers.IntegerField(
        help_text="Number of suggestions the operation was applied to.",
    )


class BulkErrorSerializer(serializers.Serializer):
    """
    Response body for a bulk operation rejected by at least one selected suggestion.

    Bulk operations are all-or-nothing: when this is returned, nothing was modified.
    """

    detail = serializers.CharField(
        help_text="Human readable summary of the failure.",
    )
    reasons = serializers.DictField(
        child=serializers.DictField(
            child=serializers.ListField(child=serializers.CharField())
        ),
        help_text=(
            "Reasons why the operation was refused, keyed by suggestion id, then by field name."
        ),
    )


class IssueDraftPublishSerializer(serializers.Serializer):
    """Request body for publishing the issue draft (all bundled suggestions) as one issue."""

    title = serializers.CharField(
        max_length=500,
        help_text="Title of the GitHub issue to create from the bundled suggestions.",
    )


class MetricHumanReadableItemSerializer(serializers.Serializer):
    label = serializers.CharField()
    value = serializers.CharField()


class MetricSerializer(serializers.Serializer):
    format = serializers.CharField()
    vector_string = serializers.CharField()
    base_score = serializers.FloatField(allow_null=True)
    base_severity = serializers.CharField(allow_null=True)
    human_readable = MetricHumanReadableItemSerializer(many=True, allow_null=True)


class MaintainerSerializer(serializers.Serializer):
    name = serializers.CharField(allow_null=True)
    email = serializers.CharField(allow_null=True)
    github = serializers.CharField()
    matrix = serializers.CharField(allow_null=True)
    github_id = serializers.IntegerField()


class SuggestionPackageOnBranchSerializer(serializers.Serializer):
    version = serializers.CharField(allow_null=True)
    status = serializers.CharField(allow_null=True)
    updated = serializers.DateTimeField(allow_null=True)
    src_position = serializers.CharField(allow_null=True)


class SuggestionPackageSerializer(serializers.Serializer):
    branches = serializers.DictField(child=SuggestionPackageOnBranchSerializer())
    derivation_ids = serializers.ListField(child=serializers.IntegerField())
    maintainer_ids = serializers.ListField(
        child=serializers.IntegerField(),
        help_text="GitHub IDs of the package maintainers, with details at the suggestion top level.",
    )
    description = serializers.CharField(allow_null=True)


class SuggestionStatusPackageSerializer(serializers.Serializer):
    """A package of a suggestion, along with whether it is ignored."""

    package = SuggestionPackageSerializer()
    status = serializers.ChoiceField(
        choices=[status.value for status in CachedSuggestion.PackageStatus]
    )
    added = serializers.BooleanField(
        help_text="Added by hand rather than found by the matcher. Such packages can be deleted, but not ignored."
    )


class SuggestionStatusPackagesSerializer(serializers.DictField):
    """Packages of a suggestion, keyed by attribute."""

    child = SuggestionStatusPackageSerializer()


class PackageGroupSerializer(serializers.Serializer):
    """Attributes that belong to the same package."""

    package_id = serializers.IntegerField()
    name = serializers.CharField()
    homepage = serializers.CharField(allow_null=True)
    description = serializers.CharField(allow_null=True)
    attributes = serializers.ListField(child=serializers.CharField())


class SuggestionAffectedProductSerializer(serializers.Serializer):
    name = serializers.CharField()
    version_constraints = serializers.ListField(
        child=serializers.ListField(child=serializers.CharField())
    )
    cpes = serializers.ListField(child=serializers.CharField())


class SuggestionUrlReferenceSerializer(serializers.Serializer):
    url = serializers.CharField()
    name = serializers.CharField()
    tags = serializers.ListField(child=serializers.CharField())


class SuggestionStatusUrlReferenceSerializer(serializers.Serializer):
    """A URL reference of a suggestion, along with whether it is ignored."""

    reference = SuggestionUrlReferenceSerializer()
    status = serializers.ChoiceField(
        choices=[status.value for status in CachedSuggestion.UrlReferenceStatus]
    )


class SuggestionStatusUrlReferencesSerializer(serializers.DictField):
    """URL references of a suggestion, keyed by URL."""

    child = SuggestionStatusUrlReferenceSerializer()


class SuggestionStatusMaintainerSerializer(serializers.Serializer):
    """A maintainer of a suggestion, along with whether it is ignored or added by hand."""

    maintainer = MaintainerSerializer()
    status = serializers.ChoiceField(
        choices=[status.value for status in CachedSuggestion.MaintainerStatus]
    )
    orphan = serializers.BooleanField(
        help_text="Whether this original maintainer no longer has any active package. Always false for maintainers added by hand.",
    )


class SuggestionStatusMaintainersSerializer(serializers.DictField):
    """Maintainers of a suggestion, keyed by GitHub ID."""

    child = SuggestionStatusMaintainerSerializer()


class ActivityLogReferenceSerializer(serializers.Serializer):
    url = serializers.CharField()
    name = serializers.CharField(allow_null=True)


class ActivityLogEntrySerializer(serializers.Serializer):
    action = serializers.CharField()
    timestamp = serializers.DateTimeField()
    username = serializers.CharField(allow_null=True)
    status_value = serializers.CharField(allow_null=True, default=None)
    rejection_reason = serializers.CharField(allow_null=True, default=None)
    package_names = serializers.ListField(child=serializers.CharField(), default=list)
    maintainers = MaintainerSerializer(many=True, default=list)
    references = ActivityLogReferenceSerializer(many=True, default=list)


class SuggestionSerializer(serializers.Serializer):
    """Suggestion (proposal linking a CVE to derivations)."""

    id = serializers.IntegerField(source="pk")
    status = serializers.ChoiceField(
        choices=CVEDerivationClusterProposal.Status.choices
    )
    rejection_reason = serializers.ChoiceField(
        choices=CVEDerivationClusterProposal.RejectionReason.choices,
        allow_null=True,
        required=False,
    )
    comment = serializers.CharField(allow_null=True, required=False)
    in_issue_draft = serializers.BooleanField()
    too_many_matches = serializers.BooleanField(
        read_only=True,
        help_text="The matcher found too many packages to link them, so they have to be added by hand.",
    )
    issue_code = serializers.CharField(
        source="nixpkgs_issue.code", allow_null=True, required=False
    )

    # Fields from the cached payload
    cve_id = serializers.SerializerMethodField()
    title = serializers.SerializerMethodField()
    description = serializers.SerializerMethodField()
    affected_products = serializers.SerializerMethodField()
    packages = serializers.SerializerMethodField()
    unavailable_packages = serializers.SerializerMethodField()
    # for UI grouping.
    attribute_package_groups = serializers.SerializerMethodField()
    metrics = serializers.SerializerMethodField()
    maintainers = serializers.SerializerMethodField()
    url_references = serializers.SerializerMethodField()

    # Optional inlined activity log.
    # Null unless requested via the `activity_log` query param.
    # Lets the frontend seed the activity-log query as initial data and avoid a separate request per suggestion.
    activity_log = serializers.SerializerMethodField(allow_null=True)

    def _payload(self, obj: CVEDerivationClusterProposal) -> dict:
        return obj.cached.payload

    @extend_schema_field(serializers.CharField())
    def get_cve_id(self, obj: CVEDerivationClusterProposal) -> str:
        return self._payload(obj)["cve_id"]

    @extend_schema_field(serializers.CharField())
    def get_title(self, obj: CVEDerivationClusterProposal) -> str:
        return self._payload(obj)["title"]

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_description(self, obj: CVEDerivationClusterProposal) -> str | None:
        return self._payload(obj)["description"]

    @extend_schema_field(SuggestionAffectedProductSerializer(many=True))
    def get_affected_products(self, obj: CVEDerivationClusterProposal) -> list:
        data = self._payload(obj)["affected_products"]
        return [
            SuggestionAffectedProductSerializer(v | {"name": k}).data
            for k, v in data.items()
        ]

    @extend_schema_field(SuggestionStatusPackagesSerializer())
    def get_packages(self, obj: CVEDerivationClusterProposal) -> dict:
        return SuggestionStatusPackagesSerializer().to_representation(
            self._payload(obj)["packages"]
        )

    @extend_schema_field(
        serializers.ListField(
            child=serializers.CharField(),
            help_text="Packages added by hand that are currently not in any tracked channel.",
        )
    )
    def get_unavailable_packages(self, obj: CVEDerivationClusterProposal) -> list[str]:
        return self._payload(obj)["unavailable_packages"]

    @extend_schema_field(PackageGroupSerializer(many=True))
    def get_attribute_package_groups(self, obj: CVEDerivationClusterProposal) -> list:
        data = self._payload(obj)["attribute_package_groups"]
        return list(PackageGroupSerializer(data, many=True).data)

    @extend_schema_field(MetricSerializer(many=True))
    def get_metrics(self, obj: CVEDerivationClusterProposal) -> list:
        metrics = self._payload(obj)["metrics"]
        result = []
        for m in metrics:
            fields = compute_cvss_fields(m)
            result.append(
                MetricSerializer(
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

    @extend_schema_field(SuggestionStatusMaintainersSerializer())
    def get_maintainers(self, obj: CVEDerivationClusterProposal) -> dict:
        return SuggestionStatusMaintainersSerializer().to_representation(
            self._payload(obj)["maintainers"]
        )

    @extend_schema_field(SuggestionStatusUrlReferencesSerializer())
    def get_url_references(self, obj: CVEDerivationClusterProposal) -> dict:
        return SuggestionStatusUrlReferencesSerializer().to_representation(
            self._payload(obj)["url_references"]
        )

    @extend_schema_field(ActivityLogEntrySerializer(many=True))
    def get_activity_log(self, obj: CVEDerivationClusterProposal) -> list | None:
        if not self.context.get("include_activity_log"):
            return None
        activity_logs = self.context.get("activity_logs")
        if activity_logs is not None and obj.pk in activity_logs:
            data = activity_logs[obj.pk]
        else:
            # Single-object fallback (e.g. retrieve) when no batched map is provided.
            data = build_activity_log_map([obj.pk]).get(obj.pk, [])
        return list(ActivityLogEntrySerializer(data, many=True).data)

    def to_representation(self, instance: CVEDerivationClusterProposal) -> dict:
        result = super().to_representation(instance)
        if instance.status != CVEDerivationClusterProposal.Status.REJECTED:
            result.pop("rejection_reason", None)
        if instance.status != CVEDerivationClusterProposal.Status.PUBLISHED:
            result.pop("issue_code", None)
        if not instance.comment:
            result.pop("comment", None)
        return result


class SharedPackageSerializer(serializers.Serializer):
    """The status every selected suggestion gives a package."""

    status = serializers.ChoiceField(
        choices=[status.value for status in CachedSuggestion.PackageStatus]
    )
    description = serializers.CharField(allow_null=True)


class SharedMaintainerSerializer(serializers.Serializer):
    """A maintainer every selected suggestion came with, with the same status."""

    maintainer = MaintainerSerializer()
    status = serializers.ChoiceField(
        choices=[
            CachedSuggestion.MaintainerStatus.ACTIVE.value,
            CachedSuggestion.MaintainerStatus.IGNORED.value,
        ]
    )
    orphan = serializers.BooleanField(
        help_text="Whether this maintainer no longer has any active package in every selected suggestion.",
    )


@extend_schema_serializer(component_name="SuggestionSharedState")
class SuggestionSharedStateSerializer(serializers.Serializer):
    """
    What a whole selection of suggestions has in common, source for allowed bulk operations.
    """

    status = serializers.ChoiceField(
        choices=CVEDerivationClusterProposal.Status.choices,
        allow_null=True,
        help_text="The status shared by the whole selection, null when they differ.",
    )
    editable = serializers.BooleanField(
        help_text="Whether every selected suggestion accepts changes to its references, packages and maintainers, which dismissed and published suggestions do not.",
    )
    in_issue_draft = serializers.BooleanField(
        allow_null=True,
        help_text="Whether the whole selection is in the issue draft, or out of it, null when it is mixed.",
    )
    comment = serializers.CharField(
        allow_null=True,
        allow_blank=True,
        help_text="The comment shared by the whole selection, empty when they all hold none, null when they differ.",
    )
    packages = serializers.DictField(
        child=SharedPackageSerializer(),
        help_text="Packages every selected suggestion holds with the same status, keyed by attribute.",
    )
    package_groups = PackageGroupSerializer(
        many=True,
        help_text="The package groups of the shared packages, listing only shared attributes.",
    )
    maintainers = serializers.DictField(
        child=SharedMaintainerSerializer(),
        help_text="Maintainers every selected suggestion came with, with the same status and orphan status, keyed by GitHub ID. Maintainers added by hand are left out.",
    )
    url_references = serializers.DictField(
        child=SuggestionStatusUrlReferenceSerializer(),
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
