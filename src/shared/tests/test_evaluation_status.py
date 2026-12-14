from collections.abc import Callable
from datetime import timedelta

from django.conf import settings

from shared.models.nix_evaluation import NixChannel, NixEvaluation, NixpkgsBranch


def test_latest_completed_per_branch_ignores_completion_order(
    make_evaluation: Callable[..., NixEvaluation],
) -> None:
    """
    An evaluation of an older commit doesn't supersede a newer one by finishing after it.
    """
    older = make_evaluation(
        state=NixEvaluation.EvaluationState.IN_PROGRESS,
        age=timedelta(days=1),
    )
    newer = make_evaluation()
    # For instance after waiting for an evaluation slot, or when re-run after a crash.
    older.state = NixEvaluation.EvaluationState.COMPLETED
    older.save()

    assert list(NixEvaluation.objects.latest_completed_per_branch()) == [newer]


def test_latest_completed_per_branch_shared_evaluation(
    make_branch: Callable[..., NixpkgsBranch],
    make_channel: Callable[..., NixChannel],
    make_evaluation: Callable[..., NixEvaluation],
) -> None:
    """
    An evaluation of a commit both branches were at stays the latest of the branch that hasn't moved on.
    """
    tracking = make_channel()
    release = make_channel(
        channel_branch="nixos-26.11",
        release_branch=make_branch(name="release-26.11"),
        state=NixChannel.ChannelState.BETA,
    )
    shared = make_evaluation(channel=tracking, age=timedelta(days=1))
    shared.on_branches.add(release.release_branch)
    newer = make_evaluation(channel=tracking)

    assert set(NixEvaluation.objects.latest_completed_per_branch()) == {shared, newer}
    assert dict(
        NixpkgsBranch.objects.with_latest_completed_evaluation().values_list(
            "name", "latest_completed_evaluation"
        )
    ) == {settings.TRACKING_BRANCH: newer.pk, "release-26.11": shared.pk}


def test_latest_completed_per_branch_branch_without_completed_evaluation(
    make_branch: Callable[..., NixpkgsBranch],
    make_channel: Callable[..., NixChannel],
    make_evaluation: Callable[..., NixEvaluation],
) -> None:
    """
    A branch without a completed evaluation yet doesn't keep other branches' superseded evaluations around.
    """
    tracking = make_channel()
    release = make_channel(
        channel_branch="nixos-26.11",
        release_branch=make_branch(name="release-26.11"),
        state=NixChannel.ChannelState.BETA,
    )
    older = make_evaluation(channel=tracking, age=timedelta(days=1))
    make_evaluation(channel=tracking)
    running = make_evaluation(
        channel=release, state=NixEvaluation.EvaluationState.IN_PROGRESS
    )

    superseded = NixEvaluation.objects.exclude(
        pk__in=NixEvaluation.objects.latest_completed_per_branch()
    )
    assert set(superseded) == {older, running}
