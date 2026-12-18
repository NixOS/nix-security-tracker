"""DRF ModelSerializers for matching training-data roundtrip.

The exported derivation and CVE data is exactly what we assume is required for
matching them reproducibly.
Adapt that appropriately when the matching algorithm changes.

Serializers are named after the models they read/write. Export with
``CVEDerivationClusterProposal(instance).data``; import with
``CVEDerivationClusterProposal(data=...).is_valid(); .save()``.
"""

from __future__ import annotations

import uuid
from typing import Any, cast

from django.db import transaction
from rest_framework import serializers

from shared import models
from shared.evaluation import DerivationKey, derivation_as_key
from shared.snapshot import Outcome, update_branch_snapshot

# 2: Links of manually added packages, with the `MANUAL` provenance flag.
# 3: Match count and limit renamed after too many matches, which no longer reject a proposal.
SCHEMA_VERSION = 3
COMPATIBLE_SCHEMA_VERSIONS = {3}

# Synthetic release branch used when materializing a local benchmark corpus
BENCHMARK_RELEASE_BRANCH = "benchmark-master"

# Fixed dummy git SHA so get_or_create stays obviously idempotent.
_BENCHMARK_DUMMY_SHA1 = "0" * 40

# Stable org for imported training CVEs
TRAINING_ORG_UUID = uuid.UUID("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")


def ensure_benchmark_evaluation() -> models.NixEvaluation:
    """Create or reuse the synthetic benchmark branch + completed evaluation."""
    release_branch, _ = models.NixpkgsBranch.objects.get_or_create(
        name=BENCHMARK_RELEASE_BRANCH,
        defaults={"head_sha1_commit": _BENCHMARK_DUMMY_SHA1},
    )
    models.NixChannel.objects.get_or_create(
        channel_branch=BENCHMARK_RELEASE_BRANCH,
        defaults={
            "release_branch": release_branch,
            "head_sha1_commit": _BENCHMARK_DUMMY_SHA1,
            "state": models.NixChannel.ChannelState.UNSTABLE,
        },
    )
    evaluation = (
        models.NixEvaluation.objects.filter(
            on_branches=release_branch,
            state=models.NixEvaluation.EvaluationState.COMPLETED,
        )
        .order_by("-updated_at")
        .first()
    )
    if evaluation is None:
        evaluation = models.NixEvaluation.objects.create(
            commit_sha1=_BENCHMARK_DUMMY_SHA1,
            state=models.NixEvaluation.EvaluationState.COMPLETED,
        )
        evaluation.on_branches.add(release_branch)
    return evaluation


def snapshot_benchmark_branch() -> None:
    """
    Take the snapshot of the benchmark branch, which matching needs to look at the benchmark evaluation.

    Imports and purges change the benchmark evaluation, while snapshots expect evaluations not to change.
    So the snapshot is taken again from scratch, as for a branch that didn't have one yet.
    """
    branch = models.NixpkgsBranch.objects.filter(name=BENCHMARK_RELEASE_BRANCH).first()
    if branch is None:
        return
    evaluation = ensure_benchmark_evaluation()
    models.NixpkgsBranch.objects.filter(pk=branch.pk).update(current_evaluation=None)
    if update_branch_snapshot(evaluation, branch).outcome != Outcome.INITIALISED:
        raise RuntimeError(f"Failed to take a snapshot of {branch}")


def ensure_training_organization() -> models.Organization:
    organization, _ = models.Organization.objects.get_or_create(
        uuid=TRAINING_ORG_UUID,
        defaults={"short_name": "training-data"},
    )
    return organization


def pick_first_container(
    proposal: models.CVEDerivationClusterProposal,
) -> models.Container | None:
    """Prefer a container with ``package_name`` (needed for matching); else any first container."""
    # filter in Python so we use the prefetched data from MatchingTrainingDataView.get_queryset
    containers = sorted(proposal.cve.container.all(), key=lambda c: c.pk)
    return next(
        (
            container
            for container in containers
            if any(
                product.package_name is not None for product in container.affected.all()
            )
        ),
        next(iter(containers), None),
    )


def _training_drv_path(*, attribute: str, name: str, system: str) -> str:
    """Stable synthetic drv path so :func:`derivation_as_key` stays deterministic."""
    return f"/nix/store/training-{attribute}-{name}-{system}.drv"


class AffectedProduct(serializers.ModelSerializer):
    cpes = serializers.ListField(child=serializers.CharField(), required=False)

    class Meta:
        model = models.AffectedProduct
        fields = (
            "vendor",
            "product",
            "package_name",
            "cpes",
        )

    def to_representation(self, instance: models.AffectedProduct) -> dict[str, Any]:
        return {
            "vendor": instance.vendor,
            "product": instance.product,
            "package_name": instance.package_name,
            "cpes": sorted(cpe.name for cpe in instance.cpes.all()),
        }


class Container(serializers.Serializer):
    """
    Subset of Container fields relevant for training data
    """

    tags = serializers.ListField(child=serializers.CharField(), required=False)
    affected = AffectedProduct(many=True, required=False)

    def to_representation(self, instance: models.Container) -> dict[str, Any]:
        affected = [
            AffectedProduct().to_representation(product)
            for product in instance.affected.all()
        ]
        return {
            "tags": sorted(tag.value for tag in instance.tags.all()),
            "affected": sorted(
                affected,
                key=lambda a: (
                    a.get("package_name") or "",
                    a.get("product") or "",
                    a.get("vendor") or "",
                    tuple(a.get("cpes") or []),
                ),
            ),
        }


class NixDerivation(serializers.ModelSerializer):
    known_vulnerabilities = serializers.ListField(
        child=serializers.CharField(),
        required=False,
    )

    class Meta:
        model = models.NixDerivation
        fields = ("attribute", "name", "system", "known_vulnerabilities")

    def to_representation(self, instance: models.NixDerivation) -> dict[str, Any]:
        known: list[str] = []
        if instance.metadata_id is not None and instance.metadata is not None:
            known = list(instance.metadata.known_vulnerabilities or [])
        return {
            "attribute": instance.attribute,
            "name": instance.name,
            "system": instance.system,
            "known_vulnerabilities": known,
        }


class DerivationClusterProposalLink(serializers.ModelSerializer):
    derivation = NixDerivation()

    class Meta:
        model = models.DerivationClusterProposalLink
        fields = ("derivation", "provenance_flags")

    def to_representation(
        self, instance: models.DerivationClusterProposalLink
    ) -> dict[str, Any]:
        return cast(dict[str, Any], super().to_representation(instance))


class PackageOverlay(serializers.ModelSerializer):
    type = serializers.ChoiceField(choices=models.PackageOverlay.Type.choices)

    class Meta:
        model = models.PackageOverlay
        fields = ("package_attribute", "type")

    def to_representation(self, instance: models.PackageOverlay) -> dict[str, Any]:
        return cast(dict[str, Any], super().to_representation(instance))


class CVEDerivationClusterProposal(serializers.ModelSerializer):
    """Versioned matching training-data record (export/import wire format)."""

    # Not model fields, must be declared (wire-only version gate + cve.cve_id).
    schema_version = serializers.IntegerField()
    cve_id = serializers.CharField()
    container = Container()
    derivationclusterproposallink_set = DerivationClusterProposalLink(
        many=True,
        required=False,
    )
    package_overlays = PackageOverlay(many=True, required=False)
    kept_derivations = serializers.SerializerMethodField()
    ignored_packages = serializers.SerializerMethodField()
    comment = serializers.CharField(allow_null=True, allow_blank=True, required=False)
    # CharField (not ChoiceField): a nullable ChoiceField makes spectacular emit
    # oneOf[Enum, NullEnum], and orval names both the enum and the allOf wrapper
    # ``MatchingTrainingRecordRejectionReason``.
    rejection_reason = serializers.CharField(
        allow_null=True, allow_blank=True, required=False
    )

    class Meta:
        model = models.CVEDerivationClusterProposal
        ref_name = "MatchingTrainingRecord"
        fields = (
            "schema_version",
            "cve_id",
            "container",
            "status",
            "rejection_reason",
            "comment",
            "too_many_matches_count",
            "too_many_matches_limit",
            "algorithm_version",
            "derivationclusterproposallink_set",
            "package_overlays",
            "kept_derivations",
            "ignored_packages",
        )
        read_only_fields = ("kept_derivations", "ignored_packages")

    def validate_schema_version(self, value: int) -> int:
        if value not in COMPATIBLE_SCHEMA_VERSIONS:
            raise serializers.ValidationError(
                f"Unsupported matching training-data schema_version={value}; "
                f"expected one of {sorted(COMPATIBLE_SCHEMA_VERSIONS)}"
            )
        return value

    def validate_rejection_reason(self, value: str | None) -> str | None:
        if value in (None, ""):
            return None
        valid = set(models.CVEDerivationClusterProposal.RejectionReason.values)
        if value not in valid:
            raise serializers.ValidationError(
                f"Invalid rejection_reason={value!r}; expected one of {sorted(valid)}"
            )
        return value

    def get_ignored_packages(
        self, obj: models.CVEDerivationClusterProposal
    ) -> list[str]:
        linked = {
            link.derivation.attribute
            for link in obj.derivationclusterproposallink_set.all()
        }
        return sorted(
            overlay.package_attribute
            for overlay in obj.package_overlays.all()
            if overlay.type == models.PackageOverlay.Type.IGNORED
            and overlay.package_attribute in linked
        )

    def get_kept_derivations(
        self, obj: models.CVEDerivationClusterProposal
    ) -> list[dict[str, str]]:
        if obj.status == models.CVEDerivationClusterProposal.Status.REJECTED:
            return []
        ignored = set(self.get_ignored_packages(obj))
        kept = [
            {
                "attribute": link.derivation.attribute,
                "name": link.derivation.name,
                "system": link.derivation.system,
            }
            for link in obj.derivationclusterproposallink_set.all()
            if link.derivation.attribute not in ignored
        ]
        return sorted(kept, key=lambda d: (d["attribute"], d["name"], d["system"]))

    def to_representation(
        self, instance: models.CVEDerivationClusterProposal
    ) -> dict[str, Any]:
        container = pick_first_container(instance)
        if container is None:
            raise ValueError(
                f"Proposal {instance.pk} for {instance.cve.cve_id} has no CVE container"
            )

        link_objs = sorted(
            instance.derivationclusterproposallink_set.all(),
            key=lambda link: (
                link.derivation.attribute,
                link.derivation.name,
                link.derivation.system,
            ),
        )
        links = [
            DerivationClusterProposalLink().to_representation(link)
            for link in link_objs
        ]
        link_attrs = {link.derivation.attribute for link in link_objs}
        overlays = [
            PackageOverlay().to_representation(overlay)
            for overlay in sorted(
                instance.package_overlays.all(),
                key=lambda overlay: (overlay.package_attribute, overlay.type),
            )
            if overlay.package_attribute in link_attrs
        ]

        return {
            "schema_version": SCHEMA_VERSION,
            "cve_id": instance.cve.cve_id,
            "container": Container().to_representation(container),
            "status": instance.status,
            "rejection_reason": instance.rejection_reason,
            "comment": instance.comment,
            "too_many_matches_count": instance.too_many_matches_count,
            "too_many_matches_limit": instance.too_many_matches_limit,
            "algorithm_version": instance.algorithm_version,
            "derivationclusterproposallink_set": links,
            "package_overlays": overlays,
            "kept_derivations": self.get_kept_derivations(instance),
            "ignored_packages": self.get_ignored_packages(instance),
        }

    @transaction.atomic(savepoint=False)
    def create(
        self, validated_data: dict[str, Any]
    ) -> models.CVEDerivationClusterProposal:
        """
        Materialize a training record on the synthetic benchmark branch.

        Idempotent per ``cve_id``: any existing CVE with that id is replaced.
        """
        evaluation = (
            validated_data.pop("evaluation", None) or ensure_benchmark_evaluation()
        )
        validated_data.pop("schema_version")
        cve_id = validated_data.pop("cve_id")
        container_data = validated_data.pop("container")
        links_data = validated_data.pop("derivationclusterproposallink_set", [])
        overlays_data = validated_data.pop("package_overlays", [])

        earlier_copy = models.CveRecord.objects.filter(
            cve_id=cve_id, assigner__uuid=TRAINING_ORG_UUID
        )
        earlier_derivations = list(
            models.NixDerivation.objects.filter(
                derivationclusterproposallink__proposal__cve__in=earlier_copy,
                parent_evaluation__on_branches__name=BENCHMARK_RELEASE_BRANCH,
            ).values_list("pk", flat=True)
        )
        earlier_copy.delete()
        models.NixDerivationMeta.objects.filter(
            derivation__in=earlier_derivations
        ).delete()
        org = validated_data.pop("organization", None) or ensure_training_organization()

        cve = models.CveRecord.objects.create(cve_id=cve_id, assigner=org)
        container = models.Container.objects.create(
            cve=cve,
            provider=org,
            title=f"Training data for {cve_id}",
        )

        tag_values = set(container_data.get("tags") or [])
        tags = models.Tag.objects.filter(value__in=tag_values)
        new_tags = models.Tag.objects.bulk_create(
            models.Tag(value=value)
            for value in tag_values - {tag.value for tag in tags}
        )
        container.tags.add(*tags, *new_tags)

        affected_data = container_data.get("affected") or []
        affected = models.AffectedProduct.objects.bulk_create(
            models.AffectedProduct(
                vendor=data.get("vendor"),
                product=data.get("product"),
                package_name=data.get("package_name"),
            )
            for data in affected_data
        )
        container.affected.add(*affected)

        cpe_names = {name for data in affected_data for name in data.get("cpes") or []}
        cpes = models.Cpe.objects.filter(name__in=cpe_names)
        new_cpes = models.Cpe.objects.bulk_create(
            models.Cpe(name=name) for name in cpe_names - {cpe.name for cpe in cpes}
        )
        cpe_by_name = {cpe.name: cpe for cpe in [*cpes, *new_cpes]}
        models.AffectedProduct.cpes.through.objects.bulk_create(
            models.AffectedProduct.cpes.through(
                affectedproduct=product, cpe=cpe_by_name[name]
            )
            for product, data in zip(affected, affected_data)
            for name in set(data.get("cpes") or [])
        )

        by_fingerprint: dict[DerivationKey, models.NixDerivation] = {}
        metas: list[models.NixDerivationMeta] = []
        for link_data in links_data:
            drv_data = link_data["derivation"]
            attribute = drv_data["attribute"]
            name = drv_data["name"]
            system = drv_data["system"]
            drv_path = _training_drv_path(attribute=attribute, name=name, system=system)
            # Same uniqueness degrees of freedom as evaluation ingestion
            # (shared.evaluation.derivation_as_key). Training JSON has no real
            # drv_path, so we use a deterministic synthetic path that embeds
            # attribute/name/system.
            key = derivation_as_key(
                drv_path=drv_path,
                attr=attribute,
                name=name,
                meta_name=name,
            )
            if key not in by_fingerprint:
                meta = models.NixDerivationMeta(
                    description="Imported training derivation",
                    homepage=None,
                    insecure=False,
                    available=True,
                    broken=False,
                    unfree=False,
                    unsupported=False,
                    known_vulnerabilities=list(
                        drv_data.get("known_vulnerabilities") or []
                    ),
                )
                metas.append(meta)
                by_fingerprint[key] = models.NixDerivation(
                    attribute=attribute,
                    derivation_path=drv_path,
                    name=name,
                    metadata=meta,
                    system=system,
                    parent_evaluation=evaluation,
                )
        models.NixDerivationMeta.objects.bulk_create(metas)
        models.NixDerivation.objects.bulk_create(by_fingerprint.values())

        proposal = models.CVEDerivationClusterProposal.objects.create(
            cve=cve,
            status=validated_data["status"],
            rejection_reason=validated_data.get("rejection_reason"),
            comment=validated_data.get("comment"),
            too_many_matches_count=validated_data.get("too_many_matches_count"),
            too_many_matches_limit=validated_data.get("too_many_matches_limit"),
            algorithm_version=validated_data["algorithm_version"],
        )

        # Links on several branches can map to the same imported derivation, which has one link with all their flags.
        flags_by_derivation: dict[models.NixDerivation, int] = {}
        for link_data in links_data:
            drv_data = link_data["derivation"]
            attribute = drv_data["attribute"]
            name = drv_data["name"]
            system = drv_data["system"]
            key = derivation_as_key(
                drv_path=_training_drv_path(
                    attribute=attribute, name=name, system=system
                ),
                attr=attribute,
                name=name,
                meta_name=name,
            )
            derivation = by_fingerprint[key]
            flags_by_derivation[derivation] = (
                flags_by_derivation.get(derivation, 0) | link_data["provenance_flags"]
            )
        models.DerivationClusterProposalLink.objects.bulk_create(
            models.DerivationClusterProposalLink(
                proposal=proposal, derivation=derivation, provenance_flags=flags
            )
            for derivation, flags in flags_by_derivation.items()
        )

        models.PackageOverlay.objects.bulk_create(
            models.PackageOverlay(
                suggestion=proposal,
                package_attribute=overlay["package_attribute"],
                type=overlay["type"],
            )
            for overlay in overlays_data
        )

        return proposal
