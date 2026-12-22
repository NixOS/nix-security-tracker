import logging
from collections import defaultdict
from dataclasses import dataclass
from itertools import groupby

import pglock
import pgpubsub
from django.conf import settings
from django.contrib.postgres.search import TrigramWordSimilarity
from django.db import DatabaseError, transaction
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
from rest_framework.exceptions import ValidationError

from shared.models.nix_evaluation import (
    NixDerivation,
    NixDerivationMeta,
    parse_drv_name,
)
from shared.models.package import (
    Package,
    PackageAttrpath,
    PackageAttrpathQuerySet,
    PackageDerivation,
)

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
    lock_timeout: float | None = None,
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
            lock_timeout=lock_timeout,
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
    lock_timeout: float | None = None,
) -> ClusterResult:
    """
    For each derivation-path group:
    1. If any attrpath in the group is already registered, use the associated package, whatever its pname or homepage.
    2. Otherwise use the oldest package with the same `(pname, homepage)`, or create one.
       `(pname, homepage)` is a clustering heuristic, not an identity: packages are equivalence classes
       over attrpaths curated by users, so several packages may share it.
       Groups in the same batch with the same key share one package.
       E.g. given package `foo` (attrpath `foo`, homepage `foo.com`):
       - attrpath `python3.foo`, pname `python-foo`, homepage `foo.com` -> new package `python-foo`
       - attrpath `foo`, pname `python-foo` -> package `foo`
       - attrpath `python3.foo`, pname `foo`, homepage `foo.com` -> package `foo`, which gains attrpath `python3.foo`
    3. Register any new attrpaths for the resolved package.

    Newly created packages inherit `homepage` and `description` from the derivation that brought them in.
    For existing packages, `name`, `homepage` and `description` are overwritten only when `update_packages`.
    `name` is then only replaced by a shorter pname, so a package keeps the shortest name of its derivations.
    Maintainers are replaced by those of the package's derivations on the tracking branch, if the batch has any, since that's the source of truth for maintainers.
    After assignment, `homepage` and `description` are nulled on the clustered derivations since the deduplicated values now live on the package.
    """
    with transaction.atomic():
        unclustered = derivations.filter(
            package_link__isnull=True,
            metadata__isnull=False,
        )
        if not unclustered.exists():
            return ClusterResult()

        # Serialize clustering globally: row locks only protect the selected derivations,
        # `xact=True` releases the lock when the transaction ends.
        # With `lock_timeout`, give up without clustering if the lock isn't acquired in time.
        # Without it, leave the timeout unset so the connection's `lock_timeout` applies.
        if lock_timeout is None:
            pglock.advisory(
                "package-clustering", xact=True, side_effect=pglock.Raise
            ).acquire()
        elif not pglock.advisory(
            "package-clustering",
            xact=True,
            timeout=lock_timeout,
            side_effect=pglock.Return,
        ).acquire():
            return ClusterResult()

        # Select the batch only under the lock, so it doesn't include derivations
        # that a concurrent run clustered while this one was waiting.
        batch_pks = list(unclustered.values_list("pk", flat=True)[:batch_size])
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

        attrpath_to_pkg = {
            pa.attrpath: pa.package
            for pa in PackageAttrpath.objects.filter(
                attrpath__in=[drv.attribute for drv in drvs]
            ).select_related("package")
        }

        # Metadata of the derivations on the tracking branch, per package, to take maintainers from.
        maintainer_sources: dict[int, set[int]] = defaultdict(set)

        new_links: list[PackageDerivation] = []
        new_attrpaths: list[PackageAttrpath] = []
        seen: dict[tuple[str, str | None], Package] = {}
        updated: set[int] = set()
        created: set[int] = set()
        to_update: defaultdict[int, list[Package]] = defaultdict(list)
        done: list[int] = []

        # Resolve groups with a registered attrpath first, so groups without one can join
        # those packages regardless of where they sort: derivation paths start with a hash,
        # so the order of groups is effectively random.
        groups: list[tuple[list, tuple[str, str | None], Package | None]] = []
        # Packages from this batch that derivations with each key were assigned to by attrpath.
        # The database doesn't have their pending updates yet, so it can't find them by key.
        by_attrpath: defaultdict[tuple[str, str | None], list[Package]] = defaultdict(
            list
        )
        for _, group_iter in groupby(drvs, key=lambda drv: drv.derivation_path):
            group = list(group_iter)
            # Any drv in the group is representative for name/homepage/description
            # since all drvs in a group share the same derivation_path.
            first = group[0]
            pname, _ = parse_drv_name(first.name)
            key = (pname, first.metadata__homepage)
            pkg = min(
                (
                    attrpath_to_pkg[drv.attribute]
                    for drv in group
                    if drv.attribute in attrpath_to_pkg
                ),
                key=lambda p: p.pk,
                default=None,
            )
            if pkg is not None and update_packages:
                to_update[pkg.pk].append(
                    Package(
                        name=pname,
                        homepage=first.metadata__homepage,
                        description=first.metadata__description,
                    )
                )
                by_attrpath[key].append(pkg)
            groups.append((group, key, pkg))

        for group, key, pkg in groups:
            if pkg is None:
                # FIXME(@fricklerhandwerk): Figure out a way to express the `<package>_<version>` pattern.
                # Right now we'd cluster `nodejs`, `nodejs_22`, `nodejs_24` into one package although they point to different NodeJS releases.
                # We keep it that way for now, because triagers can merge and split packages dynamically and ignoring will be per attribute.
                # But eventually this should get fixed, because otherwise it will create churn for users.
                if key not in seen:
                    pname, homepage = key
                    description = group[0].metadata__description
                    # Several packages may share the key; prefer the oldest, most likely curated one.
                    # `homepage=None` filters with `IS NULL`, so missing homepages match each other.
                    pkg = (
                        Package.objects.filter(name=pname, homepage=homepage)
                        .order_by("pk")
                        .first()
                    )
                    candidates = by_attrpath[key] + ([pkg] if pkg else [])
                    if not candidates:
                        seen[key] = Package.objects.create(
                            name=pname, homepage=homepage, description=description
                        )
                        created.add(seen[key].pk)
                    else:
                        seen[key] = min(candidates, key=lambda p: p.pk)
                        if pkg is not None and update_packages and seen[key] is pkg:
                            to_update[pkg.pk].append(
                                Package(
                                    name=pname,
                                    homepage=homepage,
                                    description=description,
                                )
                            )
                pkg = seen[key]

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

        # Applied before the transaction commits, so the next batch matches on the updated values.
        if to_update:
            # Packages corrected by users keep their name, homepage and description.
            packages = list(
                Package.objects.filter(pk__in=to_update, user_edited=False).only(
                    "pk", "name"
                )
            )
            for pkg in packages:
                # Take shortest name, break ties lexicographically
                first = min(to_update[pkg.pk], key=lambda p: (len(p.name), p.name))
                pkg.homepage, pkg.description = first.homepage, first.description
                # Only rename to a shorter pname, so the package keeps the shortest name seen across batches.
                pkg.name = min(pkg.name, first.name, key=len)
            Package.objects.bulk_update(packages, ["name", "homepage", "description"])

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


# Manual corrections of package clustering: splitting attributes off a package, and merging packages.
class PackageCorrectionConflictError(Exception):
    """
    A concurrent job, such as clustering or garbage collection, holds or changed the packages involved.
    """


def split_package(package: Package, attrpaths: list[str]) -> Package:
    """
    Move these attributes of a package, with their derivations, to a new package.
    """
    attrpaths = sorted(set(attrpaths))
    with transaction.atomic():
        _lock_clustering()
        package = _lock_packages([package.pk])[package.pk]
        package_attrpaths_to_split = _lock_attrpaths(package, attrpaths)

        remaining_attrpaths_on_current_package = PackageAttrpath.objects.filter(
            package=package
        ).exclude(attrpath__in=attrpaths)
        if not attrpaths or not remaining_attrpaths_on_current_package.exists():
            raise ValidationError(
                {
                    "attrpaths": "Split off some of the package's attributes, but not all of them."
                }
            )
        if stale := sorted(
            package_attrpaths_to_split.stale().values_list("attrpath", flat=True)
        ):
            # Garbage collection would prune these right away.
            raise ValidationError(
                {
                    "attrpaths": "These attributes have no derivations: "
                    + ", ".join(stale)
                }
            )

        package_drvs_to_move = PackageDerivation.objects.filter(
            package=package, derivation__attribute__in=attrpaths
        )
        # Name the new package after the shortest pname, ties broken lexicographically, as clustering does,
        # and take the homepage and description of the derivation with that pname.
        pname, homepage, description = min(
            (
                (parse_drv_name(name)[0], homepage, description)
                for name, homepage, description in package_drvs_to_move.values_list(
                    "derivation__name",
                    "derivation__metadata__homepage",
                    "derivation__metadata__description",
                )
            ),
            key=lambda drv: (len(drv[0]), drv[0]),
        )
        new = Package.objects.create(
            name=pname,
            homepage=homepage,
            description=description,
            user_edited=True,
        )
        derivation_ids = list(
            package_drvs_to_move.values_list("derivation_id", flat=True)
        )
        # update the PackageAttrpath to the new package
        package_attrpaths_to_split.update(package=new)
        # update the PackageDerivation to the new package
        package_drvs_to_move.update(package=new)
        # then we regenerate the maintainer of the old package and the new package
        # Both packages always get their maintainers replaced: a package left without derivations on the
        # tracking branch gets an empty set, so it doesn't keep maintainers that moved with the split attributes.
        maintainer_sources: dict[int, set[int]] = {package.pk: set(), new.pk: set()}
        for package_id, metadata_id in NixDerivation.objects.filter(
            package_link__package_id__in=[package.pk, new.pk],
            parent_evaluation__on_branches__name=settings.TRACKING_BRANCH,
            metadata__isnull=False,
        ).values_list("package_link__package_id", "metadata_id"):
            maintainer_sources[package_id].add(metadata_id)
        set_package_maintainers(maintainer_sources)

        _refresh_suggestions_on_commit(derivation_ids)
        return new


def merge_packages(target_package: Package, source_package: Package) -> Package:
    """
    Move all attributes, derivations and maintainers of the source package to the target package, and delete the source.

    The target takes the shorter of the two names, with the homepage and description of the package it came from.
    """
    if target_package.pk == source_package.pk:
        raise ValidationError(
            {"source_package_id": "Can't merge a package into itself."}
        )
    with transaction.atomic():
        _lock_clustering()
        locked = _lock_packages([target_package.pk, source_package.pk])
        target_package, source_package = (
            locked[target_package.pk],
            locked[source_package.pk],
        )
        source_package_attrpaths = PackageAttrpath.objects.filter(
            package=source_package
        )
        _lock_attrpaths(
            source_package,
            list(source_package_attrpaths.values_list("attrpath", flat=True)),
        )

        source_package_derivations = PackageDerivation.objects.filter(
            package=source_package
        )
        # The target's suggestions too: their cache holds the target's name, homepage and description, which may change.
        affected_derivation_ids = list(
            PackageDerivation.objects.filter(
                package__in=[target_package, source_package]
            ).values_list("derivation_id", flat=True)
        )
        source_package_attrpaths.update(package=target_package)
        source_package_derivations.update(package=target_package)
        target_package.maintainers.add(*source_package.maintainers.all())

        named = min(
            target_package,
            source_package,
            key=lambda pkg: (len(pkg.name), pkg.name),
        )
        target_package.name, target_package.homepage, target_package.description = (
            named.name,
            named.homepage,
            named.description,
        )
        target_package.user_edited = True
        target_package.save(
            update_fields=["name", "homepage", "description", "user_edited"]
        )

        source_package.delete()
        _refresh_suggestions_on_commit(affected_derivation_ids)
        return target_package


def _lock_clustering() -> None:
    # Same lock as clustering, without waiting, so a running clustering job surfaces as a conflict.
    if not pglock.advisory(
        "package-clustering", xact=True, timeout=0, side_effect=pglock.Return
    ).acquire():
        raise PackageCorrectionConflictError(
            "Packages are being clustered, try again shortly."
        )


def _lock_packages(pks: list[int]) -> dict[int, Package]:
    try:
        packages = {
            pkg.pk: pkg
            for pkg in Package.objects.filter(pk__in=pks)
            .order_by("pk")
            .select_for_update(nowait=True)
        }
    except DatabaseError as error:
        raise PackageCorrectionConflictError(
            "The packages are being changed, try again shortly."
        ) from error
    if missing := set(pks) - packages.keys():
        raise Package.DoesNotExist(f"No packages with ids {sorted(missing)}")
    return packages


def _lock_attrpaths(package: Package, attrpaths: list[str]) -> PackageAttrpathQuerySet:
    """
    Lock these attributes of the package, failing if another job, such as garbage collection, holds or removed any of them.
    """
    rows: PackageAttrpathQuerySet = PackageAttrpath.objects.filter(  # type: ignore[assignment]
        package=package, attrpath__in=attrpaths
    )
    try:
        found = set(
            rows.select_for_update(nowait=True).values_list("attrpath", flat=True)
        )
    except DatabaseError as error:
        raise PackageCorrectionConflictError(
            "The package's attributes are being changed, try again shortly."
        ) from error
    if missing := sorted(set(attrpaths) - found):
        raise ValidationError(
            {"attrpaths": "Not attributes of this package: " + ", ".join(missing)}
        )
    return rows


def _refresh_suggestions_on_commit(derivation_ids: list[int]) -> None:
    # Imported here: `shared.models.linkage` imports this module.
    from shared.channels import RefreshSuggestion
    from shared.models.linkage import DerivationClusterProposalLink

    suggestion_pks = list(
        DerivationClusterProposalLink.objects.filter(derivation_id__in=derivation_ids)
        .values_list("proposal_id", flat=True)
        .distinct()
    )

    def notify() -> None:
        for pk in suggestion_pks:
            pgpubsub.notify(RefreshSuggestion, pk=pk)

    transaction.on_commit(notify)
