# ============================================================================
# ⚠️ IMPORTANT: MATCHING ALGORITHM VERSIONING
#
# When modifying this module, you MUST bump
# CVEDerivationClusterProposal.CURRENT_ALGORITHM_VERSION.
#
# Otherwise algorithm_version for matched proposal may become inconsistent.
# ============================================================================

import logging
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field

import pghistory
import pgpubsub
from django.conf import settings
from django.contrib.postgres.search import TrigramWordSimilarity
from django.db import transaction
from django.db.models import (
    Case,
    IntegerField,
    Min,
    Q,
    Value,
    When,
    prefetch_related_objects,
)

from shared.channels import NewContainer
from shared.models.cve import AffectedProduct, Container
from shared.models.linkage import (
    CVEDerivationClusterProposal,
    DerivationClusterProposalLink,
    PackageClusterProposalLink,
    ProvenanceFlags,
)
from shared.models.nix_evaluation import NixDerivation, NixEvaluation
from shared.models.package import PackageDerivation
from shared.package_clustering import cluster_packages

logger = logging.getLogger(__name__)


@dataclass
class Rejection:
    reason: CVEDerivationClusterProposal.RejectionReason


@dataclass
class TooManyMatches:
    count: int
    limit: int


@dataclass
class LinkageOutcome:
    """
    Result of evaluating a container's linkage candidates.

    - rejection=None      no rejection; provenance holds links to attach
    - rejection set       container warrants a rejected proposal
    - too_many_matches set  more candidates than the limit; the proposal stays untriaged without links
    - provenance empty      no links should be attached
    - provenance non-empty  links to attach
    """

    rejection: Rejection | None = None
    too_many_matches: TooManyMatches | None = None
    provenance: dict[NixDerivation, ProvenanceFlags] = field(default_factory=dict)


def resolve_linkage_candidates(
    containers: Sequence[Container],
) -> dict[Container, LinkageOutcome]:
    """
    Evaluate containers and return what derivation links each should have.
    Used by both initial link creation and suggestion refresh.
    """
    prefetch_related_objects(containers, "cve", "tags", "affected__cpes")
    outcomes, remaining = prefilter_containers(containers)
    candidates_by_container = {
        container: produce_linkage_candidates(match_keys)
        for container, match_keys in remaining.items()
    }
    derivations = NixDerivation.objects.select_related("metadata").in_bulk(
        {
            pk
            for candidates in candidates_by_container.values()
            for pk in candidates.provenance
        }
    )
    for container, candidates in candidates_by_container.items():
        outcomes[container] = build_suggestion(container, candidates, derivations)
    return outcomes


def prefilter_containers(
    containers: Iterable[Container],
) -> tuple[dict[Container, LinkageOutcome], dict[Container, set[MatchKey]]]:
    rejections: dict[Container, LinkageOutcome] = {}
    remaining: dict[Container, set[MatchKey]] = {}
    for container in containers:
        prefiltered = get_match_keys_or_reject(container)
        if isinstance(prefiltered, LinkageOutcome):
            rejections[container] = prefiltered
        else:
            remaining[container] = prefiltered
    return rejections, remaining


def get_match_keys_or_reject(container: Container) -> LinkageOutcome | set[MatchKey]:
    if any(tag.value == "exclusively-hosted-service" for tag in container.tags.all()):
        logger.info(
            "Container for '%s' is exclusively-hosted-service, rejecting without match.",
            container.cve,
        )
        return LinkageOutcome(
            rejection=Rejection(
                reason=CVEDerivationClusterProposal.RejectionReason.EXCLUSIVELY_HOSTED_SERVICE,
            ),
        )

    affected_products = container.affected.all()
    filtered_affected = [
        affected
        for affected in affected_products
        if not (
            (cpes := affected.cpes.all())
            and all(cpe.parsed.is_hardware() for cpe in cpes)
        )
    ]

    if affected_products and not filtered_affected:
        logger.info(
            "Container for '%s' has only hardware CPEs, rejecting without match.",
            container.cve,
        )
        return LinkageOutcome(
            rejection=Rejection(
                reason=CVEDerivationClusterProposal.RejectionReason.HARDWARE_ONLY_CPE,
            ),
        )

    return collect_match_keys(filtered_affected)


def build_suggestion(
    container: Container,
    candidates: Candidates,
    derivations: dict[int, NixDerivation],
) -> LinkageOutcome:
    if not candidates.count:
        logger.info("No derivations matching '%s'.", container.cve)
        return LinkageOutcome(
            rejection=Rejection(
                reason=CVEDerivationClusterProposal.RejectionReason.NO_MATCHES,
            ),
        )

    if candidates.count > settings.MAX_MATCHES:
        logger.info(
            "Container for '%s' exceeds MAX_MATCHES (%d > %d), keeping without match.",
            container.cve,
            candidates.count,
            settings.MAX_MATCHES,
        )
        return LinkageOutcome(
            too_many_matches=TooManyMatches(
                count=candidates.count,
                limit=settings.MAX_MATCHES,
            ),
        )

    provenance = {derivations[pk]: flags for pk, flags in candidates.provenance.items()}
    with_known_vuln = {}
    for drv, flags in provenance.items():
        assert drv.metadata is not None
        if container.cve.cve_id in drv.metadata.known_vulnerabilities:
            with_known_vuln[drv] = flags

    if with_known_vuln:
        return LinkageOutcome(
            rejection=Rejection(
                reason=CVEDerivationClusterProposal.RejectionReason.KNOWN_VULNERABILITY,
            ),
            provenance=with_known_vuln,
        )

    return LinkageOutcome(provenance=provenance)


def build_derivation_links(
    proposal: CVEDerivationClusterProposal,
    provenance: dict[NixDerivation, ProvenanceFlags],
) -> list[DerivationClusterProposalLink]:
    return [
        DerivationClusterProposalLink(
            proposal=proposal,
            derivation=drv,
            provenance_flags=flags,
        )
        for drv, flags in provenance.items()
    ]


def build_package_links(
    proposal: CVEDerivationClusterProposal,
    provenance: dict[NixDerivation, ProvenanceFlags],
) -> list[PackageClusterProposalLink]:
    package_ids = dict(
        PackageDerivation.objects.filter(derivation__in=provenance).values_list(
            "derivation_id", "package_id"
        )
    )
    package_flags: dict[int, int] = {}
    for drv, flags in provenance.items():
        pkg_id = package_ids[drv.pk]
        package_flags[pkg_id] = package_flags.get(pkg_id, 0) | flags

    return [
        PackageClusterProposalLink(
            proposal=proposal,
            package_id=pkg_id,
            provenance_flags=ProvenanceFlags(flags),
        )
        for pkg_id, flags in package_flags.items()
    ]


def build_links(
    proposal: CVEDerivationClusterProposal,
    provenance: dict[NixDerivation, ProvenanceFlags],
) -> None:
    # Force-cluster just this batch to avoid race condition with bulk clustering not having caught these derivations yet.
    # Most of the time this should be a cheap noop since bulk clustering is doing most of the work.
    # By construction we get the latest derivations here, so update packages.
    cluster_packages(
        NixDerivation.objects.filter(pk__in=[drv.pk for drv in provenance]),
        update_packages=True,
    )

    drv_links = build_derivation_links(proposal, provenance)
    DerivationClusterProposalLink.objects.bulk_create(drv_links)

    pkg_links = build_package_links(proposal, provenance)
    PackageClusterProposalLink.objects.bulk_create(pkg_links)

    logger.info(
        "Matched to '%s': %d derivations, %d packages.",
        proposal.cve,
        len(drv_links),
        len(pkg_links),
    )


def _cpe_vendor_product_pairs(
    filtered_affected: list[AffectedProduct],
) -> set[tuple[str, str]]:
    """Collect (vendor, product) pairs from non-hardware CPE strings on affected products."""
    pairs: set[tuple[str, str]] = set()
    for affected in filtered_affected:
        for cpe in affected.cpes.all():
            parsed = cpe.parsed
            if parsed.is_hardware():
                continue
            for vendor, product in zip(
                parsed.get_vendor(), parsed.get_product(), strict=False
            ):
                if vendor and product and vendor != "*" and product != "*":
                    pairs.add((vendor, product))
    return pairs


def name_match(term: str, min_similarity: float) -> Q:
    # Many derivations share a name, so each distinct name is scored once.
    # Wrapping the name in an aggregate keeps the score from being computed per row.
    similar_names = (
        NixDerivation.objects.filter(name__icontains=term)
        .values("name")
        .alias(similarity=TrigramWordSimilarity(Value(term), Min("name")))
        .filter(similarity__gte=min_similarity)
        .values("name")
    )
    return Q(name__icontains=term) & Q(name__in=similar_names)


@dataclass(frozen=True)
class PackageName:
    name: str


@dataclass(frozen=True)
class Product:
    name: str


@dataclass(frozen=True)
class CPEpair:
    vendor: str
    product: str


MatchKey = PackageName | Product | CPEpair


def collect_match_keys(affected_products: list[AffectedProduct]) -> set[MatchKey]:
    return (
        {
            PackageName(affected.package_name)
            for affected in affected_products
            if affected.package_name is not None
        }
        | {
            Product(affected.product)
            for affected in affected_products
            if affected.product is not None
        }
        | {
            CPEpair(vendor, product)
            for vendor, product in _cpe_vendor_product_pairs(affected_products)
        }
    )


@dataclass
class Candidates:
    provenance: dict[int, ProvenanceFlags]
    count: int


def produce_linkage_candidates(
    match_keys: set[MatchKey],
) -> Candidates:
    package_q = Q()
    product_q = Q()
    cpe_q = Q()
    for key in match_keys:
        match key:
            case PackageName(name):
                package_q |= name_match(name, min_similarity=0.58)
            case Product(name):
                product_q |= name_match(name, min_similarity=0.58)
            case CPEpair(vendor, product):
                cpe_q |= Q(
                    metadata__cpe_vendor__iexact=vendor,
                    metadata__cpe_product__iexact=product,
                )

    name_q = package_q | product_q
    # This does not seem to happen in practice though
    if not (name_q or cpe_q):
        return Candidates(provenance={}, count=0)

    candidates = NixDerivation.objects.none().union(
        *(
            NixDerivation.objects.exclude(
                # Test derivations are a Nixpkgs implementation detail and never represent software to be distributed.
                attribute__startswith="tests.",
            )
            .filter(
                q,
                metadata__isnull=False,
                parent_evaluation__in=NixEvaluation.objects.latest_completed_per_branch(),
            )
            .values("pk")
            for q in (name_q, cpe_q)
            if q
        )
    )

    annotations = {}
    if package_q:
        annotations["package_match"] = Case(
            When(package_q, then=Value(ProvenanceFlags.PACKAGE_NAME_MATCH)),
            default=Value(0),
            output_field=IntegerField(),
        )
    if product_q:
        annotations["product_match"] = Case(
            When(product_q, then=Value(ProvenanceFlags.PRODUCT_MATCH)),
            default=Value(0),
            output_field=IntegerField(),
        )
    if cpe_q:
        annotations["cpe_match"] = Case(
            When(cpe_q, then=Value(ProvenanceFlags.CPE_MATCH)),
            default=Value(0),
            output_field=IntegerField(),
        )

    # Methodology:
    # We start with a large list and we remove things as we sort out that list.
    # Our initialization must be as large as possible.
    # TODO: record what is used to expand the candidate list.
    # TODO: improve accuracy by using bigrams similarity with a `| Q(...)` query.
    ids = list(candidates.values_list("pk", flat=True)[: settings.MAX_MATCHES + 1])
    if len(ids) <= settings.MAX_MATCHES:
        count = len(ids)
        matches = NixDerivation.objects.filter(pk__in=ids)
    else:
        count = candidates.count()
        matches = NixDerivation.objects.none()

    # TODO: restrain further the list by checking all version constraints.
    # TODO: restrain further the list by checking hardware constraints or kernel constraints.
    # Remove anything that says that it's *not* the list of potential kernel that are in use:
    # macOS, Linux, Windows, *BSD.
    # TODO: teach it about newcomers kernels such as Redox.

    return Candidates(
        provenance={
            drv.pk: ProvenanceFlags(
                getattr(drv, "package_match", 0)
                | getattr(drv, "product_match", 0)
                | getattr(drv, "cpe_match", 0)
            )
            for drv in matches.only("pk").annotate(**annotations)
        },
        count=count,
    )


def build_new_links(container: Container) -> bool:
    if container.cve.triaged:
        logger.info(
            "Container received for '%s', but already triaged, skipping linkage.",
            container.cve,
        )
        return False

    if CVEDerivationClusterProposal.objects.filter(
        cve=container.cve,
        algorithm_version=CVEDerivationClusterProposal.CURRENT_ALGORITHM_VERSION,
    ).exists():
        logger.info("Suggestion already exists for '%s', skipping", container.cve)
        return False

    outcome = resolve_linkage_candidates([container])[container]

    with transaction.atomic():
        proposal = CVEDerivationClusterProposal.objects.create(
            cve=container.cve,
            status=(
                CVEDerivationClusterProposal.Status.REJECTED
                if outcome.rejection
                else CVEDerivationClusterProposal.Status.PENDING
            ),
            rejection_reason=outcome.rejection.reason if outcome.rejection else None,
            too_many_matches_count=outcome.too_many_matches.count
            if outcome.too_many_matches
            else None,
            too_many_matches_limit=outcome.too_many_matches.limit
            if outcome.too_many_matches
            else None,
            algorithm_version=CVEDerivationClusterProposal.CURRENT_ALGORITHM_VERSION,
        )

        if outcome.provenance:
            build_links(proposal, outcome.provenance)

    return True


def refresh_suggestion_derivation_links(
    suggestion: CVEDerivationClusterProposal,
) -> None:
    """
    Re-match a suggestion against the latest evaluations and reconcile its
    derivation links, mirroring all rejection/match conditions from build_new_links.
    """
    container = (
        suggestion.cve.container.filter(
            affected__package_name__isnull=False,
        ).first()
        or suggestion.cve.container.first()
    )

    if container is None:
        return

    outcome = resolve_linkage_candidates([container])[container]

    update_fields = [
        "algorithm_version",
        "too_many_matches_count",
        "too_many_matches_limit",
    ]
    suggestion.algorithm_version = (
        CVEDerivationClusterProposal.CURRENT_ALGORITHM_VERSION
    )
    too_many = outcome.too_many_matches
    suggestion.too_many_matches_count = too_many.count if too_many else None
    suggestion.too_many_matches_limit = too_many.limit if too_many else None

    if outcome.rejection is not None:
        suggestion.status = CVEDerivationClusterProposal.Status.REJECTED
        suggestion.rejection_reason = outcome.rejection.reason
        update_fields += ["status", "rejection_reason"]

    with pghistory.context(system=True):
        suggestion.save(update_fields=update_fields)
        pghistory.create_event(suggestion, label="rematch")

        DerivationClusterProposalLink.objects.filter(proposal=suggestion).delete()
        PackageClusterProposalLink.objects.filter(proposal=suggestion).delete()

        if outcome.provenance:
            build_links(suggestion, outcome.provenance)
        # Added packages follow the latest evaluations too, even if the suggestion was just rejected.
        if added := suggestion.added_package_attributes():
            linked = suggestion.link_added_packages(added)
            available = set(
                NixDerivation.objects.filter(
                    attribute__in=added - linked,
                    parent_evaluation__in=NixEvaluation.objects.latest_completed_per_branch(),
                    metadata__isnull=False,
                ).values_list("attribute", flat=True)
            )
            if available:
                # Being clustered concurrently, so they show as unavailable until the next refresh.
                logger.warning(
                    "Added packages of suggestion %d are in a tracked channel but got no links: %s",
                    suggestion.pk,
                    ", ".join(sorted(available)),
                )

    logger.info(
        "Refreshed derivation links for suggestion %d (rejection_reason=%s, too_many_matches=%s, derivations=%s).",
        suggestion.pk,
        outcome.rejection.reason if outcome.rejection else None,
        too_many is not None,
        len(outcome.provenance),
    )


@pgpubsub.post_insert_listener(NewContainer)
def build_new_links_following_new_containers(old: Container, new: Container) -> None:
    build_new_links(new)
