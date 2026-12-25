from collections.abc import Callable
from datetime import timedelta

import pytest

from shared.models.nix_evaluation import NixChannel, NixEvaluation, NixpkgsBranch


@pytest.fixture
def release(
    make_branch: Callable[..., NixpkgsBranch],
    make_channel: Callable[..., NixChannel],
) -> NixChannel:
    return make_channel(
        channel_branch="nixos-26.11",
        release_branch=make_branch(name="release-26.11"),
        state=NixChannel.ChannelState.BETA,
    )


def test_current_per_branch_shared_evaluation(
    channel: NixChannel,
    release: NixChannel,
    make_evaluation: Callable[..., NixEvaluation],
) -> None:
    """
    An evaluation of a commit both branches were at stays current on the branch that hasn't moved on.
    """
    shared = make_evaluation(channel=channel, age=timedelta(days=1))
    shared.on_branches.add(release.release_branch)
    NixpkgsBranch.objects.filter(pk=release.release_branch.pk).update(
        current_evaluation=shared
    )
    newer = make_evaluation(channel=channel)

    assert set(NixEvaluation.objects.current_per_branch()) == {shared, newer}


def test_current_per_branch_untracked_branch(
    make_branch: Callable[..., NixpkgsBranch],
    make_channel: Callable[..., NixChannel],
    make_evaluation: Callable[..., NixEvaluation],
) -> None:
    eol = make_channel(
        channel_branch="nixos-24.05",
        release_branch=make_branch(name="release-24.05"),
        state=NixChannel.ChannelState.END_OF_LIFE,
    )
    make_evaluation(channel=eol)

    assert not NixEvaluation.objects.current_per_branch().exists()


def test_current_per_branch_not_moved_yet(
    make_evaluation: Callable[..., NixEvaluation],
) -> None:
    """
    A branch moves to an evaluation some time after it completed.
    """
    current = make_evaluation(age=timedelta(days=1))
    make_evaluation(move_branch=False)

    assert list(NixEvaluation.objects.current_per_branch()) == [current]


def test_not_superseded_keeps_evaluations_a_branch_may_move_to(
    make_evaluation: Callable[..., NixEvaluation],
) -> None:
    older = make_evaluation(age=timedelta(days=2))
    current = make_evaluation(age=timedelta(days=1))
    pending = make_evaluation(move_branch=False)
    in_progress = make_evaluation(state=NixEvaluation.EvaluationState.IN_PROGRESS)

    superseded = NixEvaluation.objects.exclude(
        pk__in=NixEvaluation.objects.not_superseded()
    )
    assert set(superseded) == {older, in_progress}
    assert set(NixEvaluation.objects.not_superseded()) == {current, pending}


def test_not_superseded_ignores_completion_order(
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

    assert list(NixEvaluation.objects.not_superseded()) == [newer]


def test_not_superseded_shared_evaluation(
    channel: NixChannel,
    release: NixChannel,
    make_evaluation: Callable[..., NixEvaluation],
) -> None:
    """
    An evaluation on several branches is superseded once all of them moved past it.
    """
    shared = make_evaluation(channel=channel, age=timedelta(days=2))
    shared.on_branches.add(release.release_branch)
    make_evaluation(channel=channel)

    # The release branch has no snapshot yet.
    assert shared in NixEvaluation.objects.not_superseded()

    later = make_evaluation(channel=release, age=timedelta(days=1))
    assert later in NixEvaluation.objects.not_superseded()
    assert shared not in NixEvaluation.objects.not_superseded()


def test_not_superseded_untracked_branch(
    make_branch: Callable[..., NixpkgsBranch],
    make_channel: Callable[..., NixChannel],
    make_evaluation: Callable[..., NixEvaluation],
) -> None:
    eol = make_channel(
        channel_branch="nixos-24.05",
        release_branch=make_branch(name="release-24.05"),
        state=NixChannel.ChannelState.END_OF_LIFE,
    )
    make_evaluation(channel=eol)

    assert not NixEvaluation.objects.not_superseded().exists()
