import logging
from datetime import timedelta

import pgpubsub
from django.db import transaction
from django.utils import timezone

from shared.cache_suggestions import cache_suggestion
from shared.channels import RefreshSuggestion, UpdatedEvaluation
from shared.listeners.automatic_linkage import refresh_suggestion_derivation_links
from shared.models import NixDerivation, NixEvaluation
from shared.models.linkage import CVEDerivationClusterProposal
from shared.package_clustering import cluster_packages
from shared.snapshot import update_branch_snapshot

logger = logging.getLogger(__name__)


PENDING_STATES = (
    NixEvaluation.EvaluationState.WAITING,
    NixEvaluation.EvaluationState.IN_PROGRESS,
)


@pgpubsub.post_update_listener(UpdatedEvaluation)
def cluster_after_evaluation(old: NixEvaluation, new: NixEvaluation) -> None:
    if old.state == new.state or new.state in PENDING_STATES:
        return
    if new.state == NixEvaluation.EvaluationState.COMPLETED:
        # Before clustering, which moves descriptions and homepages from the derivations to their packages.
        # A snapshot that fails is logged, and the next evaluation or deployment catches up.
        # By name, the order in which other code locks several branches, so that they can't deadlock.
        for branch in new.on_branches.order_by("name"):
            update_branch_snapshot(new, branch)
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
    # Do this even when the evaluation failed to refresh potential earlier succesful ones.
    transaction.on_commit(refresh_suggestions_if_queue_drained)


def refresh_suggestions_if_queue_drained() -> None:
    """
    Schedule a refresh of derivation links and suggestion caches for every pending or accepted suggestion, but only when no futher evaluations are pending.

    This can be called after every evaluation finish, but will run re-matching when no evaluations are pending, to avoid duplicate work.
    """
    # Only look at evaluations in the past 24 hours, to prevent getting stuck on stale evaluations
    if NixEvaluation.objects.filter(
        state__in=PENDING_STATES,
        updated_at__gte=timezone.now() - timedelta(hours=24),
    ).exists():
        logger.info("Deferring suggestion refresh until pending evaluations finish")
        return

    suggestion_pks = CVEDerivationClusterProposal.objects.filter(
        status__in=[
            CVEDerivationClusterProposal.Status.PENDING,
            CVEDerivationClusterProposal.Status.ACCEPTED,
        ],
    ).values_list("pk", flat=True)

    count = 0
    for pk in suggestion_pks.iterator():
        pgpubsub.notify(RefreshSuggestion, pk=pk)
        count += 1
    logger.info("Scheduled refresh of %d suggestions", count)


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
