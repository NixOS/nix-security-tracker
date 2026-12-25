from collections.abc import Callable
from datetime import timedelta
from typing import Any

import pytest
from django.conf import settings
from django.contrib.auth.models import User

from shared.auth.utils import ismaintainer
from shared.models.nix_evaluation import NixChannel, NixEvaluation, NixpkgsBranch


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("branch_name", "newer_evaluation_state", "expected"),
    [
        (settings.TRACKING_BRANCH, None, True),
        (settings.TRACKING_BRANCH, NixEvaluation.EvaluationState.COMPLETED, False),
        (settings.TRACKING_BRANCH, NixEvaluation.EvaluationState.IN_PROGRESS, True),
        ("release-26.05", None, False),
    ],
)
def test_ismaintainer_from_latest_completed_tracking_evaluation(
    branch_name: str,
    newer_evaluation_state: NixEvaluation.EvaluationState | None,
    expected: bool,
    user: User,
    make_branch: Callable[..., NixpkgsBranch],
    make_channel: Callable[..., NixChannel],
    make_evaluation: Callable[..., Any],
    make_drv: Callable[..., Any],
    make_maintainer_from_user: Callable[..., Any],
) -> None:
    channel = make_channel(
        channel_branch=branch_name, release_branch=make_branch(name=branch_name)
    )
    evaluation = make_evaluation(channel=channel)
    make_drv(evaluation=evaluation, maintainer=make_maintainer_from_user(user))
    if newer_evaluation_state is not None:
        make_evaluation(channel=channel, state=newer_evaluation_state)
    assert ismaintainer(user) is expected


@pytest.mark.django_db
def test_ismaintainer_not_from_superseded_shared_evaluation(
    user: User,
    make_branch: Callable[..., NixpkgsBranch],
    make_channel: Callable[..., NixChannel],
    make_evaluation: Callable[..., Any],
    make_drv: Callable[..., Any],
    make_maintainer_from_user: Callable[..., Any],
) -> None:
    """
    An evaluation the tracking branch has moved on from doesn't count, even while another branch is at it.
    """
    tracking = make_channel()
    release = make_channel(
        channel_branch="nixos-26.11",
        release_branch=make_branch(name="release-26.11"),
        state=NixChannel.ChannelState.BETA,
    )
    shared = make_evaluation(channel=tracking, age=timedelta(days=1))
    shared.on_branches.add(release.release_branch)
    NixpkgsBranch.objects.filter(pk=release.release_branch.pk).update(
        current_evaluation=shared
    )
    make_drv(evaluation=shared, maintainer=make_maintainer_from_user(user))
    make_evaluation(channel=tracking)

    assert ismaintainer(user) is False


@pytest.mark.django_db
def test_ismaintainer_false_for_non_maintainer(user: User) -> None:
    # user has no maintainer row at all
    assert ismaintainer(user) is False
