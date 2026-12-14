from typing import Any

from django.conf import settings

from shared.models import NixMaintainer, NixpkgsBranch


# Request utilities
def isadmin(user: Any) -> bool:
    return user.is_staff or user.groups.filter(name=settings.DB_SECURITY_TEAM).exists()


def iscommitter(user: Any) -> bool:
    return user.groups.filter(name=settings.DB_COMMITTERS_TEAM).exists()


def can_access_matching_training_data(user: Any) -> bool:
    """Membership in the manually curated matching_training_data group."""
    return user.groups.filter(name=settings.DB_MATCHING_TRAINING_DATA_GROUP).exists()


def ismaintainer(user: Any) -> bool:
    return NixMaintainer.objects.filter(
        github_id=user.socialaccount_set.get(provider="github").uid,
        nixderivationmeta__derivation__parent_evaluation__in=NixpkgsBranch.objects.filter(
            name=settings.TRACKING_BRANCH
        )
        .with_latest_completed_evaluation()
        .values("latest_completed_evaluation"),
    ).exists()


def user_can_edit_suggestion(user: Any) -> bool:
    return isadmin(user) or iscommitter(user)
