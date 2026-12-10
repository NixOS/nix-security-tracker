from collections.abc import Callable
from typing import Any

import pytest
from django.conf import settings
from django.contrib.auth.models import User

from shared.auth.utils import ismaintainer
from shared.models.nix_evaluation import NixChannel, NixpkgsBranch


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("branch_name", "at_tip", "expected"),
    [
        (settings.TRACKING_BRANCH, True, True),
        (settings.TRACKING_BRANCH, False, False),
        pytest.param(
            "release-26.05", True, False, marks=pytest.mark.xfail(strict=True)
        ),
    ],
)
def test_ismaintainer_respects_channel_tip(
    branch_name: str,
    at_tip: bool,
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
    branch_head = channel.release_branch.head_sha1_commit if at_tip else None
    evaluation = make_evaluation(
        channel=channel,
        commit_sha1=branch_head,
    )
    make_drv(evaluation=evaluation, maintainer=make_maintainer_from_user(user))
    assert ismaintainer(user) is expected


@pytest.mark.django_db
def test_ismaintainer_false_for_non_maintainer(user: User) -> None:
    # user has no maintainer row at all
    assert ismaintainer(user) is False
