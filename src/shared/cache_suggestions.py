import logging
import re
import urllib.parse
from collections import defaultdict
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from itertools import chain
from typing import Any, overload

from django.db import transaction
from django.db.models import Prefetch
from pydantic import BaseModel, field_serializer

from shared.models import NixDerivation, NixMaintainer
from shared.models.cached import CachedSuggestions
from shared.models.cve import (
    AffectedProduct,
    Container,
    Cpe,
    CveRecord,
    Description,
    Reference,
    Tag,
    Version,
)
from shared.models.linkage import (
    CVEDerivationClusterProposal,
    DerivationClusterProposalLink,
    MaintainerOverlay,
    PackageOverlay,
    ReferenceUrlOverlay,
)
from shared.models.nix_evaluation import NixpkgsBranch
from shared.models.package import Package as PackageModel

logger = logging.getLogger(__name__)


# ============================================================================
# ⚠️ IMPORTANT: CACHE SCHEMA VERSIONING
#
# When modifying this schema, you MUST bump
# CachedSuggestions.CURRENT_SCHEMA_VERSION.
#
# Otherwise cached data may become inconsistent.
# ============================================================================
class CachedSuggestion(BaseModel):
    class AffectedProduct(BaseModel):
        version_constraints: set[tuple[str, str]] = set()
        cpes: set[str] = set()

        @overload
        def from_set(self, value: set[str]) -> list[str]: ...

        @overload
        def from_set(self, value: set[tuple[str, str]]) -> list[tuple[str, str]]: ...

        @field_serializer("version_constraints", "cpes", when_used="json")
        def from_set(self, value):
            return list(value)

    class PackageOnBranch(BaseModel):
        version: str | None
        status: Version.Status | None
        updated: datetime | None
        src_position: str | None

    class Maintainer(BaseModel):
        name: str | None = None
        email: str | None = None
        github: str
        matrix: str | None = None
        github_id: int

    class Package(BaseModel):
        branches: dict[str, "CachedSuggestion.PackageOnBranch"] = {}
        derivation_ids: list[int] = []
        maintainer_ids: list[int] = []
        description: str | None = None

    class AttributePackageGroup(BaseModel):
        """
        Attributes that belong to the same package.
        """

        package_id: int
        name: str
        homepage: str | None
        description: str | None
        attributes: list[str]

    class MaintainerStatus(StrEnum):
        ACTIVE = "active"
        IGNORED = "ignored"
        ADDED = "added"

    class PackageStatus(StrEnum):
        ACTIVE = "active"
        IGNORED = "ignored"

    class UrlReferenceStatus(StrEnum):
        ACTIVE = "active"
        IGNORED = "ignored"

    class StatusPackage(BaseModel):
        package: "CachedSuggestion.Package"
        status: "CachedSuggestion.PackageStatus"
        # Added by hand, possibly also found by the matcher: the addition can be deleted.
        added: bool = False

    class StatusMaintainer(BaseModel):
        maintainer: "CachedSuggestion.Maintainer"
        status: "CachedSuggestion.MaintainerStatus"
        # Original maintainers who no longer have any active package.
        # Always false for added maintainers.
        orphan: bool = False

    class UrlReference(BaseModel):
        """
        These references are in practice the equivalence classes for references wich share the same URL.
        One object of this model may represent several references which share one URL, and whose tags are combined.
        """

        url: str
        name: str
        tags: set[str]

    class StatusUrlReference(BaseModel):
        reference: "CachedSuggestion.UrlReference"
        status: "CachedSuggestion.UrlReferenceStatus"

    pk: int
    cve_id: str
    title: str | None
    description: str | None
    affected_products: dict[str, "CachedSuggestion.AffectedProduct"]
    # Keyed by attribute.
    packages: dict[str, StatusPackage]
    # Attributes of the packages added by hand that are currently in no tracked channel, which have no package data.
    unavailable_packages: list[str] = []
    attribute_package_groups: list[AttributePackageGroup]
    # NOTE(@fricklerhandwerk): These are converted with `to_dict()` naively, we're not doing anything interesting to them here.
    metrics: list[dict]
    # Keyed by GitHub ID.
    # FIXME(@florentc): in status, active/ignored/added are mutually exclusive.
    # Active/ignored takes precedence if a rematch links that maintainer to a package.
    # The add overlay then becomes impossible to clean from the API and UI.
    # In the future we should model in both packages and maintainers the provenance of a match (heuristic, human, etc).
    maintainers: dict[int, StatusMaintainer]
    # Keyed by URL.
    url_references: dict[str, StatusUrlReference]


def categorize_packages(
    packages: dict[str, CachedSuggestion.Package], edits: Iterable[PackageOverlay]
) -> dict[str, CachedSuggestion.StatusPackage]:
    """
    Attach to each package its status according to user-supplied package edits.
    """
    edits = list(edits)
    ignored = {
        edit.package_attribute
        for edit in edits
        if edit.type == PackageOverlay.Type.IGNORED
    }
    added = {
        edit.package_attribute
        for edit in edits
        if edit.type == PackageOverlay.Type.ADDITIONAL
    }
    return {
        attribute: CachedSuggestion.StatusPackage(
            package=package,
            status=CachedSuggestion.PackageStatus.IGNORED
            if attribute in ignored
            else CachedSuggestion.PackageStatus.ACTIVE,
            added=attribute in added,
        )
        for attribute, package in packages.items()
    }


def linked_derivations(
    suggestions: Iterable[CVEDerivationClusterProposal],
) -> dict[int, list[NixDerivation]]:
    """
    The derivations linked to each suggestion, those the matcher found and those users added, ready for caching.
    """
    derivations: dict[int, list[NixDerivation]] = defaultdict(list)
    for link in (
        DerivationClusterProposalLink.objects.filter(
            proposal__in=[s.pk for s in suggestions]
        )
        .select_related(
            "derivation__metadata",
            "derivation__package_link__package",
            "derivation__parent_evaluation",
        )
        .only(
            "proposal",
            "derivation__attribute",
            "derivation__name",
            "derivation__metadata__description",
            "derivation__metadata__position",
            "derivation__package_link__package__name",
            "derivation__package_link__package__homepage",
            "derivation__package_link__package__description",
            "derivation__parent_evaluation__commit_sha1",
            "derivation__parent_evaluation__updated_at",
        )
        .prefetch_related(
            Prefetch(
                "derivation__parent_evaluation__on_branches",
                queryset=NixpkgsBranch.objects.only("name"),
            ),
            Prefetch(
                "derivation__metadata__maintainers",
                queryset=NixMaintainer.objects.distinct(),
                to_attr="prefetched_maintainers",
            ),
        )
        # Oldest first, primary key is tie breaker.
        # That way the most recent information will end up being displayed.
        # Sorting in the database is surely faster than conditional update in Python, since there's a low limit of `settings.MAX_MATCHES`
        .order_by("derivation__parent_evaluation__updated_at", "derivation__pk")
    ):
        derivations[link.proposal_id].append(link.derivation)
    return derivations


def suggestion_packages(
    version_constraints: list[Version],
    derivations: list[NixDerivation],
    package_overlays: Iterable[PackageOverlay],
) -> dict[str, CachedSuggestion.StatusPackage]:
    """
    The suggestion's packages from its linked `derivations`, with their status.

    An added package that is in no tracked channel has no links, and is left out.
    """
    return categorize_packages(
        channel_structure(version_constraints, derivations), package_overlays
    )


def unavailable_packages(
    package_overlays: Iterable[PackageOverlay],
    packages: Mapping[str, CachedSuggestion.StatusPackage],
) -> list[str]:
    """
    The attributes of the suggestion's packages added by hand that are not among its `packages`, since they are in no tracked channel.
    """
    return sorted(
        o.package_attribute
        for o in package_overlays
        if o.type == PackageOverlay.Type.ADDITIONAL
        and o.package_attribute not in packages
    )


def maintainer_details(
    derivations: list[NixDerivation],
) -> dict[int, CachedSuggestion.Maintainer]:
    """
    The details of the maintainers of these derivations, keyed by GitHub ID.
    """
    return {
        m.github_id: CachedSuggestion.Maintainer.model_validate(to_dict(m))
        for derivation in derivations
        if derivation.metadata
        for m in derivation.metadata.prefetched_maintainers
    }


def grouped_attributes(
    derivations: list[NixDerivation],
) -> list[CachedSuggestion.AttributePackageGroup]:
    """
    The attributes of these derivations, grouped by package.
    """
    # Clustering skips derivations another transaction is clustering at the same time.
    return group_attributes_by_package(
        [d for d in derivations if hasattr(d, "package_link")]
    )


def to_dict(instance: Any) -> dict[str, Any]:
    opts = instance._meta
    data = {}
    for f in chain(opts.concrete_fields, opts.private_fields):
        if getattr(f, "foreign_related_fields", None) is not None:
            raw_value = getattr(instance, f.name)
            if raw_value is not None:
                data[f.name] = to_dict(raw_value)
            else:
                data[f.name] = None
        else:
            data[f.name] = f.value_from_object(instance)
    for f in opts.many_to_many:
        data[f.name] = [to_dict(i) for i in f.value_from_object(instance)]
    return data


def cache_suggestion(suggestion: CVEDerivationClusterProposal) -> None:
    cache_suggestions([suggestion])


@dataclass(frozen=True)
class SuggestionLock:
    pks: frozenset[int]


@contextmanager
def lock_suggestions(
    suggestions: Sequence[CVEDerivationClusterProposal],
    skip_locked: bool = False,
) -> Iterator[SuggestionLock]:
    """
    Hold the row locks of these suggestions until the end of the transaction.
    Nobody else can write their cache entries meanwhile, not even entries that don't exist yet.

    This waits for suggestions locked elsewhere, unless `skip_locked`: then those are left out of the lock.
    Lock many suggestions at once only with `skip_locked`.
    Other transactions lock suggestions one by one in no particular order, so waiting for them while holding locks can deadlock.
    """
    pks = sorted({s.pk for s in suggestions})
    with transaction.atomic():
        locked = list(
            CVEDerivationClusterProposal.objects.select_for_update(
                skip_locked=skip_locked
            )
            .filter(pk__in=pks)
            .order_by("pk")
            .values_list("pk", flat=True)
        )
        yield SuggestionLock(frozenset(locked))


def cache_suggestions(
    suggestions: Sequence[CVEDerivationClusterProposal],
    skip_locked: bool = False,
) -> list[CVEDerivationClusterProposal]:
    """
    Write the cache entries of these suggestions.
    Returns the suggestions left out because they are locked elsewhere, which only happens with `skip_locked`, or because they are gone.
    """
    from shared.package_clustering import cluster_packages

    # Cluster derivations not yet linked to a package, so their attributes can be grouped by package.
    # Most of the time this is a cheap noop, since clustering happens on evaluation and on linkage.
    # Not under the suggestion locks: clustering takes locks of its own, which it would then keep for as long as the suggestions stay locked.
    cluster_packages(
        NixDerivation.objects.filter(
            cve_links_proposals__in=suggestions,
            package_link__isnull=True,
        ),
        lock_timeout=0,
    )

    with lock_suggestions(suggestions, skip_locked=skip_locked) as lock:
        left_out = [s for s in suggestions if s.pk not in lock.pks]
        suggestions = [s for s in suggestions if s.pk in lock.pks]
        cve_pks = {s.cve_id for s in suggestions}
        cve_ids = dict(
            CveRecord.objects.filter(pk__in=cve_pks).values_list("pk", "cve_id")
        )
        containers: dict[int, list[Container]] = defaultdict(list)
        for container in (
            Container.objects.filter(cve__in=cve_pks)
            .only("cve", "title")
            .prefetch_related(
                Prefetch("descriptions", queryset=Description.objects.only("value")),
                Prefetch(
                    "affected",
                    queryset=AffectedProduct.objects.only("package_name", "product"),
                ),
                Prefetch(
                    "affected__versions",
                    queryset=Version.objects.only(
                        "status", "version", "less_than", "less_equal"
                    ),
                ),
                Prefetch("affected__cpes", queryset=Cpe.objects.only("name")),
                "metrics",
                Prefetch("references", queryset=Reference.objects.only("url", "name")),
                Prefetch("references__tags", queryset=Tag.objects.only("value")),
            )
        ):
            containers[container.cve_id].append(container)

        derivations = linked_derivations(suggestions)

        package_overlays: dict[int, list[PackageOverlay]] = defaultdict(list)
        for overlay in PackageOverlay.objects.filter(suggestion__in=suggestions):
            package_overlays[overlay.suggestion_id].append(overlay)
        maintainer_overlays: dict[int, list[MaintainerOverlay]] = defaultdict(list)
        for overlay in MaintainerOverlay.objects.filter(
            suggestion__in=suggestions
        ).select_related("maintainer"):
            maintainer_overlays[overlay.suggestion_id].append(overlay)
        reference_url_overlays: dict[int, list[ReferenceUrlOverlay]] = defaultdict(list)
        for overlay in ReferenceUrlOverlay.objects.filter(suggestion__in=suggestions):
            reference_url_overlays[overlay.suggestion_id].append(overlay)

        cached = []
        for suggestion in suggestions:
            payload = build_cached_suggestion(
                suggestion,
                cve_ids[suggestion.cve_id],
                containers[suggestion.cve_id],
                derivations[suggestion.pk],
                package_overlays[suggestion.pk],
                maintainer_overlays[suggestion.pk],
                reference_url_overlays[suggestion.pk],
                lock,
            )
            if payload is not None:
                cached.append(
                    CachedSuggestions(
                        proposal_id=suggestion.pk,
                        payload=payload.model_dump(mode="json"),
                        schema_version=CachedSuggestions.CURRENT_SCHEMA_VERSION,
                    )
                )

        existing = set(
            CachedSuggestions.objects.filter(
                proposal_id__in=[c.proposal_id for c in cached]
            ).values_list("proposal_id", flat=True)
        )
        CachedSuggestions.objects.bulk_create(
            cached,
            update_conflicts=True,
            unique_fields=["proposal"],
            update_fields=["payload", "schema_version", "updated_at"],
        )

    for c in cached:
        if c.proposal_id in existing:
            logger.info("CVE '%s' suggestion cache updated", c.payload["cve_id"])
        else:
            logger.info(
                "CVE '%s' suggestion cached for the first time", c.payload["cve_id"]
            )

    return left_out


def build_cached_suggestion(
    suggestion: CVEDerivationClusterProposal,
    cve_id: str,
    containers: list[Container],
    derivations: list[NixDerivation],
    package_overlays: list[PackageOverlay],
    maintainer_overlays: list[MaintainerOverlay],
    reference_url_overlays: list[ReferenceUrlOverlay],
    lock: SuggestionLock,
) -> CachedSuggestion | None:
    assert suggestion.pk in lock.pks

    # FIXME(@fricklerhandwerk): Here we're blindly picking a title and description, which can be arbitrarily bad.
    # For instance, at the time of writing, most titles in containers are one of
    # - "CVE Program Container" (>600k)
    # - "CISA ADP Vulnrichment" (>270k)
    # Typically, the CNA container has the interesting data; give it even higher priority.
    def has_package_data(container: Container) -> bool:
        return any(a.package_name or a.product for a in container.affected.all())

    def nonempty(values: Iterable[str | None]) -> str | None:
        return next((value for value in values if value), None)

    package_data_first = sorted(containers, key=has_package_data, reverse=True)
    title = nonempty(c.title for c in package_data_first)
    description = nonempty(
        d.value for c in package_data_first for d in c.descriptions.all()
    )

    if title is None and description is None:
        # FIXME(@fricklerhandwerk): Currently there are some entries that hit this case, despite them violating the spec. [tag:invalid-cves]
        # Example:
        # - https://nvd.nist.gov/vuln/detail/CVE-2026-11950
        # - https://nvd.nist.gov/vuln/detail/CVE-2026-47105
        # Make that impossible:
        # - Filter them out at ingestion
        # - Clean up the database in a migration
        # - Narrow down all types in the pipeline
        return None

    affected_products: dict[str, CachedSuggestion.AffectedProduct] = {}
    all_versions = list()

    for affected_product in (a for c in containers for a in c.affected.all()):
        # FIXME(@fricklerhandwerk): We should have a more sophisticated data structure that allows displaying what exactly we're matching.
        package_name = affected_product.package_name or affected_product.product
        if not package_name:
            continue
        versions = list(affected_product.versions.all())
        all_versions.extend(versions)

        if package_name not in affected_products:
            affected_products[package_name] = CachedSuggestion.AffectedProduct()

        affected_products[package_name].version_constraints.update(
            (vc.status, vc.version_constraint_str()) for vc in versions
        )
        affected_products[package_name].cpes.update(
            cpe.name for cpe in affected_product.cpes.all()
        )

    packages = suggestion_packages(all_versions, derivations, package_overlays)

    return CachedSuggestion(
        pk=suggestion.pk,
        cve_id=cve_id,
        title=title,
        description=description,
        affected_products=affected_products,
        packages=packages,
        unavailable_packages=unavailable_packages(package_overlays, packages),
        attribute_package_groups=grouped_attributes(derivations),
        metrics=[
            to_dict(m)
            for m in sorted(
                (m for c in containers for m in c.metrics.all()),
                key=lambda m: m.format,
                reverse=True,
            )
        ],
        maintainers=categorize_maintainers(
            packages, maintainer_overlays, maintainer_details(derivations)
        ),
        url_references=categorize_url_references(
            {r.pk: r for c in containers for r in c.references.all()}.values(),
            reference_url_overlays,
        ),
    )


def is_version_affected(version_statuses: list[str]) -> Version.Status:
    """
    Returns the highest priority status from the list of version constraints.
    Priority: Affected > Unknown > Unaffected.
    """
    return max(
        (Version.Status(status) for status in version_statuses),
        default=Version.Status.UNKNOWN,
        # `max()` compares with `>`, which `Version.Status` inherits from `str`, so rank explicitly.
        key=lambda status: status._rank,
    )


def get_src_position(derivation: NixDerivation) -> str | None:
    """
    Get the GitHub URL pointing to the exact source file used for the evaluation of this derivation.
    E.g. https://github.com/NixOS/nixpkgs/blob/0e8be3827d0298743ba71b91eea652d43d7dc03d/pkgs/by-name/he/hello/package.nix#L47
    """
    if derivation.metadata:
        return src_position_url(
            derivation.parent_evaluation.commit_sha1, derivation.metadata.position
        )
    return None


def src_position_url(commit_sha1: str, position: str | None) -> str | None:
    """
    Get the GitHub URL pointing to the source file at `position` in the Nixpkgs commit `commit_sha1`.
    """
    if position:
        rev = urllib.parse.quote(commit_sha1)
        # position is something like `/tmp/tmpfh7ff2xs/pkgs/development/python-modules/qemu/default.nix:67`
        position_match = re.match(
            # FIXME the location of the eval store is going to be configurable in the future.
            # https://github.com/Nix-Security-WG/nix-security-tracker/pull/451
            # Ideally the position field is already relative to the location.
            r"/tmp/[^/]+/(.+):(\d+)",
            position,
        )
        if position_match:
            path = urllib.parse.quote(position_match.group(1))
            linenumber = urllib.parse.quote(position_match.group(2))
            return f"https://github.com/NixOS/nixpkgs/blob/{rev}/{path}#L{linenumber}"
    return None


def channel_structure(
    version_constraints: list[Version], derivations: list[NixDerivation]
) -> dict[str, CachedSuggestion.Package]:
    """
    For a list of derivations and a list of version constraints that all belong to the same package, massage the data so that it can be rendered easily in the suggestions view
    """
    packages = dict()
    for derivation in derivations:
        attribute_path = derivation.attribute
        package_version = derivation.version
        if attribute_path not in packages:
            packages[attribute_path] = CachedSuggestion.Package()
        packages[attribute_path].derivation_ids.append(derivation.pk)
        is_tracking = derivation.parent_evaluation.is_on_tracking_branch
        if derivation.metadata and is_tracking:
            packages[attribute_path].description = derivation.metadata.get_description()
            packages[attribute_path].maintainer_ids = [
                m.github_id for m in derivation.metadata.prefetched_maintainers
            ]
        status = is_version_affected(
            [c.affects(package_version) for c in version_constraints]
        )
        src_position = get_src_position(derivation)
        updated = derivation.parent_evaluation.updated_at
        for branch in derivation.parent_evaluation.on_branches.all():
            packages[attribute_path].branches[branch.name] = (
                CachedSuggestion.PackageOnBranch(
                    version=package_version,
                    status=status,
                    src_position=src_position,
                    updated=updated,
                )
            )
    return packages


def group_attributes_by_package(
    derivations: list[NixDerivation],
) -> list[CachedSuggestion.AttributePackageGroup]:
    """
    Partition the attributes of the given derivations by the package they belong to.
    """
    # Oldest first, so the most recent package of an attribute wins.
    oldest_first = sorted(
        derivations, key=lambda d: (d.parent_evaluation.updated_at, d.pk)
    )
    # Every derivation has a package: matching only picks derivations with metadata, and caching clusters them.
    package_of: dict[str, PackageModel] = {
        derivation.attribute: derivation.package_link.package
        for derivation in oldest_first
    }

    groups: dict[int, CachedSuggestion.AttributePackageGroup] = {}
    for attribute, package in sorted(package_of.items()):
        if package.pk not in groups:
            groups[package.pk] = CachedSuggestion.AttributePackageGroup(
                package_id=package.pk,
                name=package.name,
                homepage=package.homepage,
                description=package.description,
                attributes=[],
            )
        groups[package.pk].attributes.append(attribute)

    return sorted(groups.values(), key=lambda g: (g.name, g.package_id))


def merge_url_references(
    url: str, entries: Iterable[tuple[str, Iterable[str]]]
) -> CachedSuggestion.UrlReference:
    """
    Merge several `(name, tags)` descriptions of one URL into a single reference.

    The name is the one they all share (ignoring empty names), or empty in case of
    mismatch. Tags are merged.
    """
    entries = list(entries)
    names = {name for name, _ in entries if name}
    return CachedSuggestion.UrlReference(
        url=url,
        name=next(iter(names)) if len(names) == 1 else "",
        tags={tag for _, tags in entries for tag in tags},
    )


def categorize_url_references(
    references: Iterable[Reference],
    reference_url_overlays: Iterable[ReferenceUrlOverlay],
) -> dict[str, CachedSuggestion.StatusUrlReference]:
    """
    Categorize references associated to a suggestion, keyed by URL.
    References sharing a URL are merged and their tags combined.
    """
    by_url: dict[str, list[tuple[str, Iterable[str]]]] = defaultdict(list)
    for ref in references:
        by_url[ref.url].append((ref.name, [tag.value for tag in ref.tags.all()]))

    ignored_urls = {
        o.reference_url
        for o in reference_url_overlays
        if o.type == ReferenceUrlOverlay.Type.IGNORED
    }

    return {
        url: CachedSuggestion.StatusUrlReference(
            reference=merge_url_references(url, entries),
            status=CachedSuggestion.UrlReferenceStatus.IGNORED
            if url in ignored_urls
            else CachedSuggestion.UrlReferenceStatus.ACTIVE,
        )
        for url, entries in by_url.items()
    }


def categorize_maintainers(
    packages: dict[str, CachedSuggestion.StatusPackage],
    maintainer_overlays: Collection[MaintainerOverlay],
    maintainer_details: Mapping[int, CachedSuggestion.Maintainer],
) -> dict[int, CachedSuggestion.StatusMaintainer]:
    """
    Categorize maintainers associated to the packages of a suggestion, keyed by GitHub ID.
    Packages only hold GitHub IDs, `maintainer_details` must hold the details for each of them.
    They are orphans if they no longer have any active package (but they keep their active/ignored status in case they cease to be orphans).
    """
    original = {
        github_id: maintainer_details[github_id]
        for entry in packages.values()
        for github_id in entry.package.maintainer_ids
    }
    active_package_maintainer_ids = {
        github_id
        for entry in packages.values()
        if entry.status == CachedSuggestion.PackageStatus.ACTIVE
        for github_id in entry.package.maintainer_ids
    }
    ignored_ids = {
        o.maintainer.github_id
        for o in maintainer_overlays
        if o.type == MaintainerOverlay.Type.IGNORED
    }

    result = {
        github_id: CachedSuggestion.StatusMaintainer(
            maintainer=maintainer,
            status=CachedSuggestion.MaintainerStatus.IGNORED
            if github_id in ignored_ids
            else CachedSuggestion.MaintainerStatus.ACTIVE,
            orphan=github_id not in active_package_maintainer_ids,
        )
        for github_id, maintainer in original.items()
    }
    # NOTE(@florentc): An original maintainer takes precedence over an overlay adding them by hand.
    # That overlay is kept, and can't be deleted while they maintain a package.
    result |= {
        o.maintainer.github_id: CachedSuggestion.StatusMaintainer(
            maintainer=CachedSuggestion.Maintainer.model_validate(
                to_dict(o.maintainer)
            ),
            status=CachedSuggestion.MaintainerStatus.ADDED,
        )
        for o in maintainer_overlays
        if o.type == MaintainerOverlay.Type.ADDITIONAL
        and o.maintainer.github_id not in original
    }
    return result
