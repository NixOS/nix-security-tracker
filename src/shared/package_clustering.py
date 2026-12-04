import logging
from collections import defaultdict
from dataclasses import dataclass
from itertools import groupby

import pglock
from django.conf import settings
from django.contrib.postgres.search import TrigramWordSimilarity
from django.db import transaction
from django.db.models import (
    Case,
    Exists,
    F,
    OuterRef,
    Prefetch,
    Q,
    QuerySet,
    Subquery,
    Value,
    When,
)
from django.db.models.functions import Greatest, Length

from shared.models.nix_evaluation import (
    NixDerivation,
    NixDerivationMeta,
    parse_drv_name,
)
from shared.models.package import Package, PackageAttrpath, PackageDerivation

logger = logging.getLogger(__name__)


@dataclass
class ClusterResult:
    derivations_processed: int = 0
    packages_updated: int = 0
    packages_created: int = 0
    attrpaths_updated: int = 0
    attrpaths_created: int = 0

    def __iadd__(self, other: "ClusterResult") -> "ClusterResult":
        self.derivations_processed += other.derivations_processed
        self.packages_updated += other.packages_updated
        self.packages_created += other.packages_created
        self.attrpaths_updated += other.attrpaths_updated
        self.attrpaths_created += other.attrpaths_created
        return self


def cluster_packages(
    derivations: QuerySet[NixDerivation],
    update_packages: bool = False,
    batch_size: int = settings.PACKAGE_CLUSTERING_BATCH_SIZE,
) -> ClusterResult:
    """
    Assign derivations to packages, in batches.
    Stops when a batch produces no progress — all remaining rows are either
    already linked or held by a concurrent process.
    """
    result = ClusterResult()
    while True:
        batch = _cluster_batch(
            derivations,
            update_packages=update_packages,
            batch_size=batch_size,
        )
        if not batch.packages_updated and not batch.packages_created:
            break
        logger.debug(
            f"updated {batch.packages_updated}, created {batch.packages_created} packages, "
            f"updated {batch.attrpaths_updated}, created {batch.attrpaths_created} attrpaths "
            f"from {batch.derivations_processed} derivations",
        )
        result += batch

    return result


def _cluster_batch(
    derivations: QuerySet[NixDerivation],
    batch_size: int,
    update_packages: bool,
) -> ClusterResult:
    """
    For each derivation-path group:
    1. If any attrpath in the group is already registered, use the associated package.
    2. Otherwise find or create a package by `(pname, homepage)`, with intra-batch deduplication so two derivations with the same key share one package.
    3. Register any new attrpaths for the resolved package.

    Newly created packages inherit `homepage` and `description` from the derivation that brought them in.
    For existing packages, `homepage` and `description` are overwritten only when `update_packages`.
    Maintainers are replaced by those of the package's derivations on the tracking branch, if the batch has any, since that's the source of truth for maintainers.
    After assignment, `homepage` and `description` are nulled on the clustered derivations since the deduplicated values now live on the package.
    """
    with transaction.atomic():
        batch_pks = list(
            derivations.filter(
                package_link__isnull=True,
                # Filtered here, not after the slice, so a leading run of ineligible rows cannot stall the outer loop.
                metadata__isnull=False,
            ).values_list("pk", flat=True)[:batch_size]
        )
        if not batch_pks:
            return ClusterResult()

        # Fetch only the columns we actually need; avoids hydrating full ORM objects
        # for every NixDerivation and NixDerivationMeta row in the batch.
        # `of=("self",)` restricts the FOR UPDATE lock to the NixDerivation table only.
        # Without it, the LEFT OUTER JOIN onto NixDerivationMeta (from the .values() span)
        # would trigger "FOR UPDATE cannot be applied to the nullable side of an outer join".
        drvs: list[dict] = list(
            NixDerivation.objects.filter(pk__in=batch_pks, package_link__isnull=True)
            .select_for_update(skip_locked=True, of=("self",))
            .annotate(
                on_tracking_branch=Exists(
                    NixDerivation.objects.filter(
                        pk=OuterRef("pk"),
                        parent_evaluation__on_branches__name=settings.TRACKING_BRANCH,
                    )
                )
            )
            .values_list(
                "pk",
                "attribute",
                "derivation_path",
                "name",
                "metadata_id",
                "metadata__homepage",
                "metadata__description",
                "on_tracking_branch",
                named=True,
            )
            .order_by("derivation_path")
        )

        # Serialize clustering on attrpath.
        # Row locking only protects the selected derivations, not the links to new attrpaths.
        # Without this advisory lock, concurrent workers can race on the same attrpath and assign derivations to inconsistent packages.
        # Sorted so overlapping lock sequences cannot run in opposite orders and deadlock.
        for attribute in sorted({drv.attribute for drv in drvs}):
            # `xact=True` releases the lock when the surrounding transaction ends.
            pglock.advisory(attribute, xact=True).acquire()

        # NOTE(@fricklerhandwerk): Extracted query into procedure to instrument testing against race conditions.
        attrpath_to_pkg = package_from_attrs(drvs)

        # Metadata of the derivations on the tracking branch, per package, to take maintainers from.
        maintainer_sources: dict[int, set[int]] = defaultdict(set)

        new_links: list[PackageDerivation] = []
        new_attrpaths: list[PackageAttrpath] = []
        # Deduplicates across groups that share the same `(pname, homepage)` but have different derivation paths.
        seen: dict[tuple[str, str | None], Package] = {}
        updated: set[int] = set()
        created: set[int] = set()
        # Packages whose `homepage`/`description` should be updated; stores the values directly
        # rather than holding a reference to the full derivation row.
        to_update: dict[int, tuple[str | None, str | None]] = {}
        done: list[int] = []

        for _, group_iter in groupby(drvs, key=lambda drv: drv.derivation_path):
            group = list(group_iter)
            # Any drv in the group is representative for name/homepage/description
            # since all drvs in a group share the same derivation_path.
            first = group[0]

            pkg = next(
                (
                    attrpath_to_pkg[drv.attribute]
                    for drv in group
                    if drv.attribute in attrpath_to_pkg
                ),
                None,
            )

            if pkg is None:
                pname, _ = parse_drv_name(first.name)
                homepage: str | None = first.metadata__homepage
                description: str | None = first.metadata__description
                key = (pname, homepage)
                if key not in seen:
                    pkg, was_created = Package.objects.get_or_create(
                        name=pname,
                        homepage=homepage,
                        defaults={"description": description},
                    )
                    seen[key] = pkg
                    if was_created:
                        created.add(pkg.pk)
                    elif update_packages:
                        to_update[pkg.pk] = (homepage, description)
                pkg = seen[key]
            elif update_packages:
                to_update[pkg.pk] = (
                    first.metadata__homepage,
                    first.metadata__description,
                )

            updated.add(pkg.pk)
            for drv in group:
                if drv.attribute not in attrpath_to_pkg:
                    new_attrpaths.append(
                        PackageAttrpath(attrpath=drv.attribute, package=pkg)
                    )
                new_links.append(PackageDerivation(derivation_id=drv.pk, package=pkg))
                done.append(drv.metadata_id)
                if drv.on_tracking_branch:
                    maintainer_sources[pkg.pk].add(drv.metadata_id)

        PackageAttrpath.objects.bulk_create(new_attrpaths, ignore_conflicts=True)
        PackageDerivation.objects.bulk_create(new_links, ignore_conflicts=True)
        set_package_maintainers(maintainer_sources)

        if to_update:
            # Keep the current homepage where updating it would collapse two distinct packages sharing a name.
            # This would happen if one of them gets the homepage of the other one, including an empty homepage.
            # FIXME(@fricklerhandwerk): Converging homepages mean the packages are the same, so they should be merged instead.
            current: dict[int, tuple[str, str | None]] = {}
            taken: dict[tuple[str, str | None], int] = {}
            for pk, name, homepage in Package.objects.filter(
                name__in=Package.objects.filter(pk__in=to_update).values("name")
            ).values_list("pk", "name", "homepage"):
                taken[(name, homepage)] = pk
                if pk in to_update:
                    current[pk] = (name, homepage)
            for pk, (homepage, description) in to_update.items():
                name, current_homepage = current[pk]
                # Claiming the new identity prevents two packages within the batch from colliding with each other.
                if taken.setdefault((name, homepage), pk) != pk:
                    to_update[pk] = (current_homepage, description)

            packages = list(Package.objects.filter(pk__in=to_update).only("pk"))
            for pkg in packages:
                homepage, description = to_update[pkg.pk]
                pkg.homepage = homepage
                pkg.description = description
            Package.objects.bulk_update(packages, ["homepage", "description"])

        # The values now live on the package; clear the per-derivation copies to reclaim space.
        NixDerivationMeta.objects.filter(pk__in=done).update(
            homepage=None, description=None
        )

    return ClusterResult(
        derivations_processed=len(drvs),
        packages_updated=len(updated - created),
        packages_created=len(created),
        attrpaths_updated=len(attrpath_to_pkg),
        attrpaths_created=len(new_attrpaths),
    )


def set_package_maintainers(maintainer_sources: dict[int, set[int]]) -> None:
    """
    Replace the maintainers of each package with the maintainers in the given derivation metadata.
    """
    if not maintainer_sources:
        return
    meta_to_pkg = {
        meta_id: pkg_id
        for pkg_id, meta_ids in maintainer_sources.items()
        for meta_id in meta_ids
    }
    maintainers = {
        (meta_to_pkg[meta_id], maintainer_id)
        for meta_id, maintainer_id in NixDerivationMeta.maintainers.through.objects.filter(
            nixderivationmeta_id__in=meta_to_pkg
        ).values_list("nixderivationmeta_id", "nixmaintainer_id")
    }
    package_maintainer = Package.maintainers.through
    package_maintainer.objects.filter(package_id__in=maintainer_sources).delete()
    package_maintainer.objects.bulk_create(
        package_maintainer(package_id=pkg_id, nixmaintainer_id=maintainer_id)
        for pkg_id, maintainer_id in maintainers
    )


def package_from_attrs(drvs: list[dict]) -> dict[str, Package]:
    return {
        pa.attrpath: pa.package
        for pa in PackageAttrpath.objects.filter(
            attrpath__in=[drv.attribute for drv in drvs]
        ).select_related("package")
    }


def prefix_search_packages(query: str, limit: int) -> list[Package]:
    """
    Packages whose name or one of whose attribute paths starts with `query`, case-insensitively.
    """
    name_matches = (
        Package.objects.filter(name__istartswith=query)
        .annotate(match_length=Length("name"), matched=F("name"))
        .order_by("match_length", "matched")
        .values_list("pk", "match_length", "matched")[:limit]
    )

    attrpath_matches = (
        PackageAttrpath.objects.filter(attrpath__istartswith=query)
        .annotate(match_length=Length("attrpath"), matched=F("attrpath"))
        .order_by("match_length", "matched")
        .values_list("package_id", "match_length", "matched")[:limit]
    )
    matches = sorted(
        name_matches.union(attrpath_matches, all=True),
        key=lambda match: (match[1], match[2]),
    )
    package_ids = list(dict.fromkeys(package_id for package_id, _, _ in matches))[
        :limit
    ]

    packages_by_id = Package.objects.prefetch_related(
        Prefetch(
            "attrpaths",
            queryset=PackageAttrpath.objects.annotate(
                is_prefix_match=Case(
                    When(attrpath__istartswith=query, then=Value(True)),
                    default=Value(False),
                ),
                match_length=Length("attrpath"),
            ).order_by("-is_prefix_match", "match_length", "attrpath"),
            to_attr="ranked_attrpaths",
        )
    ).in_bulk(package_ids)
    return [packages_by_id[package_id] for package_id in package_ids]


def fuzzy_search_packages(query: str, limit: int) -> list[Package]:
    """
    Packages whose name or attribute paths are similar to `query` by trigram word similarity, best match first.
    Attribute paths are listed most similar first.
    Matching uses `pg_trgm.word_similarity_threshold`, set database-wide in migration 0118_word_similarity_threshold.
    """
    name_matches = Package.objects.filter(name__trigram_word_similar=query).values("pk")
    attrpath_matches = PackageAttrpath.objects.filter(
        attrpath__trigram_word_similar=query
    ).values("package_id")
    best_attrpath_similarity = (
        PackageAttrpath.objects.filter(package_id=OuterRef("pk"))
        .annotate(similarity=TrigramWordSimilarity(query, "attrpath"))
        .order_by("-similarity")
        .values("similarity")[:1]
    )
    return list(
        Package.objects.filter(Q(pk__in=name_matches) | Q(pk__in=attrpath_matches))
        .annotate(
            rank=Greatest(
                TrigramWordSimilarity(query, "name"),
                Subquery(best_attrpath_similarity),
            )
        )
        .order_by("-rank", "name", "pk")
        .prefetch_related(
            Prefetch(
                "attrpaths",
                queryset=PackageAttrpath.objects.annotate(
                    similarity=TrigramWordSimilarity(query, "attrpath")
                ).order_by("-similarity", "attrpath"),
                to_attr="ranked_attrpaths",
            )
        )[:limit]
    )
