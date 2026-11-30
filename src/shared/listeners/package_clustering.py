import logging

import pgpubsub
from django.db import transaction

from shared.cache_suggestions import cache_suggestion
from shared.channels import RefreshSuggestion, UpdatedEvaluation
from shared.listeners.automatic_linkage import refresh_suggestion_derivation_links
from shared.models import NixDerivation, NixEvaluation
from shared.models.linkage import CVEDerivationClusterProposal, PackageOverlay
from shared.package_clustering import cluster_packages

logger = logging.getLogger(__name__)


@pgpubsub.post_update_listener(UpdatedEvaluation)
def cluster_after_evaluation(old: NixEvaluation, new: NixEvaluation) -> None:
    if old.state == new.state:
        return
    if new.state != NixEvaluation.EvaluationState.COMPLETED:
        return
    logger.info("Clustering derivations from evaluation %s", new)
    result = cluster_packages(
        NixDerivation.objects.filter(parent_evaluation_id=new.pk),
        update_packages=new.is_on_tracking_branch,
    )
    logger.info(
        f"Done. Clustered {result.derivations_processed} derivations: "
        f"updated {result.packages_updated}, created {result.packages_created} packages, "
        f"updated {result.attrpaths_updated}, created {result.attrpaths_created} attrpaths."
    )

    # Schedule a refresh of derivation links and suggestion caches for every suggestion affected by this evaluation's clustering.
    def _run_after_commit() -> None:
        statuses = [
            CVEDerivationClusterProposal.Status.PENDING,
            CVEDerivationClusterProposal.Status.ACCEPTED,
        ]
        linked = CVEDerivationClusterProposal.objects.filter(
            derivations__parent_evaluation__on_branches__in=new.on_branches.all(),
            status__in=statuses,
        ).values_list("pk", flat=True)
        # An added package that was in no tracked channel may be back in this evaluation.
        # There are few added packages, so look them up rather than going through the whole evaluation.
        additions = PackageOverlay.objects.filter(
            suggestion__status__in=statuses, type=PackageOverlay.Type.ADDITIONAL
        )
        back = NixDerivation.objects.filter(
            parent_evaluation=new,
            # Like linking, which leaves out derivations without metadata.
            metadata__isnull=False,
            attribute__in=list(
                additions.values_list("package_attribute", flat=True).distinct()
            ),
        ).values_list("attribute", flat=True)
        added = additions.filter(package_attribute__in=list(back)).values_list(
            "suggestion_id", flat=True
        )
        suggestion_pks = sorted(set(linked) | set(added))

        for pk in suggestion_pks:
            pgpubsub.notify(RefreshSuggestion, pk=pk)

    transaction.on_commit(_run_after_commit)


@pgpubsub.listener(RefreshSuggestion)
def refresh_and_cache_suggestion(pk: int) -> None:
    """
    Refresh derivation links, then rebuild the cache, in that order, since
    caching depends on the refreshed links.
    """
    try:
        suggestion = CVEDerivationClusterProposal.objects.select_for_update().get(
            pk=pk,
            status__in=[
                CVEDerivationClusterProposal.Status.PENDING,
                CVEDerivationClusterProposal.Status.ACCEPTED,
            ],
        )
        refresh_suggestion_derivation_links(suggestion)
        cache_suggestion(suggestion)
    except CVEDerivationClusterProposal.DoesNotExist:
        # We don't want to try again! If we crash here, the work is put back on the queue.
        logger.info("Suggestion %d no longer pending/accepted, skipping refresh", pk)
