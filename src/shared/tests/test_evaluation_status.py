from collections.abc import Callable
from datetime import timedelta

import pytest

from shared.models.nix_evaluation import NixEvaluation


def test_latest_per_branch_selects_by_updated_at(
    make_evaluation: Callable[..., NixEvaluation],
) -> None:
    older = make_evaluation(
        state=NixEvaluation.EvaluationState.COMPLETED,
        commit_sha1="a" * 40,
        age=timedelta(days=2),
    )
    newer = make_evaluation(
        state=NixEvaluation.EvaluationState.CRASHED,
        commit_sha1="b" * 40,
        age=timedelta(days=0),
    )

    latest = NixEvaluation.objects.latest_per_branch().get()

    assert latest == newer
    assert latest != older


@pytest.mark.xfail(strict=True, reason="Not implemented")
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
