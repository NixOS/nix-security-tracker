from collections.abc import Callable
from datetime import timedelta
from io import StringIO

import pytest
from django.contrib.auth.models import User
from django.core.management import call_command
from django.utils import timezone
from pgpubsub.models import Notification as PgpubsubNotification

from shared.channels import (
    NewContainer,
    RefreshSuggestion,
    UpdatedEvaluation,
)
from shared.management.commands.garbage_collect import DEFAULT_CUTOFF_DAYS, Command
from shared.models.cve import Container, CveRecord
from shared.models.linkage import (
    CVEDerivationClusterProposal,
    DerivationClusterProposalLink,
    MaintainerOverlay,
    PackageOverlay,
    ProvenanceFlags,
    ReferenceUrlOverlay,
)
from shared.models.nix_evaluation import (
    NixChannel,
    NixDerivation,
    NixDerivationMeta,
    NixEvaluation,
    NixMaintainer,
)
from shared.models.package import PackageAttrpath, PackageDerivation
from shared.package_clustering import cluster_packages


def test_cve_record_not_deleted_with_stale_proposal(
    make_drv: Callable[..., NixDerivation],
    make_suggestion: Callable[..., CVEDerivationClusterProposal],
) -> None:
    """CveRecord and Container survive when their stale proposal is removed."""
    make_suggestion(age=timedelta(days=400))

    call_command("garbage_collect", stdout=StringIO())

    assert CVEDerivationClusterProposal.objects.count() == 0
    assert CveRecord.objects.count() == 1
    assert Container.objects.count() == 1


@pytest.mark.parametrize(
    "suggestion_data, remaining_suggestions, remaining_links",
    [
        (
            {
                "status": CVEDerivationClusterProposal.Status.PENDING,
                "age": timedelta(days=400),
            },
            0,
            0,
        ),
        (
            {
                "status": CVEDerivationClusterProposal.Status.ACCEPTED,
                "age": timedelta(days=400),
            },
            1,
            1,
        ),
        (
            {
                "status": CVEDerivationClusterProposal.Status.PENDING,
                "age": timedelta(days=100),
            },
            1,
            1,
        ),
        (
            {
                "status": CVEDerivationClusterProposal.Status.REJECTED,
                "rejection_reason": CVEDerivationClusterProposal.RejectionReason.NOT_IN_NIXPKGS,
                "age": timedelta(days=400),
            },
            1,
            1,
        ),
    ],
)
def test_delete_only_pending_proposals(
    make_drv: Callable[..., NixDerivation],
    make_suggestion: Callable[..., CVEDerivationClusterProposal],
    suggestion_data: dict[str, str],
    remaining_suggestions: int,
    remaining_links: int,
) -> None:
    make_suggestion(
        **suggestion_data,
    )

    call_command("garbage_collect", stdout=StringIO())

    assert CVEDerivationClusterProposal.objects.count() == remaining_suggestions
    assert DerivationClusterProposalLink.objects.count() == remaining_links


@pytest.mark.parametrize(
    "type",
    [
        "maintainer",
        "package",
        "reference",
    ],
)
def test_preserves_proposal_with_maintainer_overlay(
    make_drv: Callable[..., NixDerivation],
    make_suggestion: Callable[..., CVEDerivationClusterProposal],
    maintainer: NixMaintainer,
    type: str,
) -> None:
    """Old PENDING proposal with user data attached is preserved."""
    suggestion = make_suggestion(age=timedelta(days=400))

    if type == "maintainer":
        MaintainerOverlay.objects.create(
            type=MaintainerOverlay.Type.ADDITIONAL,
            maintainer=maintainer,
            suggestion=suggestion,
        )
    elif type == "package":
        PackageOverlay.objects.create(
            type=PackageOverlay.Type.IGNORED,
            package_attribute="foo",
            suggestion=suggestion,
        )
    elif type == "reference":
        ReferenceUrlOverlay.objects.create(
            type=ReferenceUrlOverlay.Type.IGNORED,
            reference_url="https://reference.com",
            deduplicated_name="test",
            suggestion=suggestion,
        )
    else:
        pytest.fail(f"Unknown overlay type: {type}")

    call_command("garbage_collect", stdout=StringIO())

    assert CVEDerivationClusterProposal.objects.count() == 1


@pytest.mark.parametrize(
    "channel_state",
    [
        NixChannel.ChannelState.END_OF_LIFE,
        NixChannel.ChannelState.DEPRECATED,
        NixChannel.ChannelState.BETA,
        NixChannel.ChannelState.STABLE,
        NixChannel.ChannelState.UNSTABLE,
    ],
)
@pytest.mark.parametrize(
    # `can_have_*` encodes invariants about code not under test here.
    # We rely on them hold true, to avoid testing uninteresting states.
    ("eval_state", "keep_eval", "keep_drvs", "can_have_drvs", "can_have_matches"),
    [
        (
            NixEvaluation.EvaluationState.WAITING,
            True,
            True,
            False,
            False,
        ),
        (
            NixEvaluation.EvaluationState.IN_PROGRESS,
            True,
            True,
            True,
            False,
        ),
        (
            NixEvaluation.EvaluationState.CRASHED,
            False,
            False,
            True,
            False,
        ),
        (
            NixEvaluation.EvaluationState.FAILED,
            False,
            False,
            True,
            False,
        ),
        (
            NixEvaluation.EvaluationState.COMPLETED,
            True,
            True,
            True,
            True,
        ),
    ],
)
def test_deletes_empty_old_evaluations(
    make_channel: Callable[..., NixChannel],
    make_evaluation: Callable[..., NixEvaluation],
    make_drv: Callable[..., NixDerivation],
    make_suggestion: Callable[..., CVEDerivationClusterProposal],
    channel_state: NixChannel.ChannelState,
    eval_state: NixEvaluation.EvaluationState,
    keep_eval: bool,
    keep_drvs: bool,
    can_have_drvs: bool,
    can_have_matches: bool,
) -> None:
    """
    Unmatched derivations and their metadata are both deleted; maintainers survive.
    Empty evaluations are deleted unless completed or not started.
    """
    channel = make_channel(
        state=channel_state,
        # FIXME(@fricklerhandwerk): When leaving this at the default value, the channel is created via `make_drv()` at parse time...
        channel_branch="nixos-unstable",
    )
    evaluation = make_evaluation(
        channel=channel,
        state=eval_state,
    )

    assert NixEvaluation.objects.filter(pk=evaluation.pk).exists()

    if can_have_drvs:
        drv = make_drv(evaluation=evaluation)
        meta_pk = drv.metadata_id
        assert NixDerivation.objects.filter(pk=drv.pk).exists()
        assert NixDerivationMeta.objects.filter(pk=meta_pk).exists()

        if can_have_matches:
            make_suggestion(
                drvs={drv: ProvenanceFlags.PACKAGE_NAME_MATCH},
            )

    initial_maintainer_count = NixMaintainer.objects.count()

    call_command("garbage_collect", stdout=StringIO())

    # NixMaintainer lookup rows are never deleted
    assert NixMaintainer.objects.count() == initial_maintainer_count

    if can_have_drvs:
        assert NixDerivation.objects.filter(pk=drv.pk).exists() is keep_drvs  # type: ignore[reportPossiblyUnbound]
        assert NixDerivationMeta.objects.filter(pk=meta_pk).exists() is keep_drvs  # type: ignore[reportPossiblyUnbound]

        assert NixEvaluation.objects.filter(pk=evaluation.pk).exists() is (
            keep_eval or keep_drvs
        )
    else:
        assert NixEvaluation.objects.filter(pk=evaluation.pk).exists() is keep_eval


def test_only_old_proposals_deleted_recent_kept(
    make_container: Callable[..., Container],
    make_suggestion: Callable[..., CVEDerivationClusterProposal],
) -> None:
    """When both old and recent proposals exist, only the old one is removed."""
    old_container = make_container(cve_id="CVE-2020-0001")
    make_suggestion(container=old_container, age=timedelta(days=400))

    recent_container = make_container(cve_id="CVE-2025-0001")
    make_suggestion(container=recent_container)
    # recent proposal's created_at is timezone.now() — no ageing needed

    assert CVEDerivationClusterProposal.objects.count() == 2

    call_command("garbage_collect", stdout=StringIO())

    assert CVEDerivationClusterProposal.objects.count() == 1
    assert CVEDerivationClusterProposal.objects.filter(
        cve=recent_container.cve
    ).exists()


def test_garbage_collect_prunes_stale_package_attrpaths(
    make_channel: Callable[..., NixChannel],
    make_evaluation: Callable[..., NixEvaluation],
    make_drv: Callable[..., NixDerivation],
) -> None:
    channel = make_channel(state=NixChannel.ChannelState.END_OF_LIFE)
    evaluation = make_evaluation(
        channel=channel,
        state=NixEvaluation.EvaluationState.COMPLETED,
        age=timedelta(days=DEFAULT_CUTOFF_DAYS + 1),
    )
    drv = make_drv(evaluation=evaluation)
    cluster_packages(NixDerivation.objects.filter(pk=drv.pk))
    assert PackageAttrpath.objects.filter(attrpath=drv.attribute).exists()

    call_command("garbage_collect", stdout=StringIO())

    assert not NixDerivation.objects.filter(pk=drv.pk).exists()
    assert not PackageAttrpath.objects.filter(attrpath=drv.attribute).exists()


def test_garbage_collect_preserves_linked_attrpaths(
    make_channel: Callable[..., NixChannel],
    make_evaluation: Callable[..., NixEvaluation],
    make_drv: Callable[..., NixDerivation],
    make_suggestion: Callable[..., CVEDerivationClusterProposal],
) -> None:
    channel = make_channel(state=NixChannel.ChannelState.END_OF_LIFE)
    evaluation = make_evaluation(
        channel=channel,
        state=NixEvaluation.EvaluationState.COMPLETED,
        age=timedelta(days=DEFAULT_CUTOFF_DAYS + 1),
    )
    drv = make_drv(evaluation=evaluation)
    cluster_packages(NixDerivation.objects.filter(pk=drv.pk))
    make_suggestion(
        drvs={drv: ProvenanceFlags.PACKAGE_NAME_MATCH},
        status=CVEDerivationClusterProposal.Status.ACCEPTED,
    )

    call_command("garbage_collect", stdout=StringIO())

    assert NixDerivation.objects.filter(pk=drv.pk).exists()
    assert PackageDerivation.objects.filter(derivation=drv).exists()
    assert PackageAttrpath.objects.filter(attrpath=drv.attribute).exists()


def test_garbage_collect_preserves_attrpath_with_live_link(
    make_channel: Callable[..., NixChannel],
    make_evaluation: Callable[..., NixEvaluation],
    make_drv: Callable[..., NixDerivation],
    make_suggestion: Callable[..., CVEDerivationClusterProposal],
) -> None:
    channel = make_channel(state=NixChannel.ChannelState.END_OF_LIFE)
    evaluation = make_evaluation(
        channel=channel,
        state=NixEvaluation.EvaluationState.COMPLETED,
        age=timedelta(days=DEFAULT_CUTOFF_DAYS + 1),
    )
    drv_orphan = make_drv(evaluation=evaluation, attribute="shared-attr")
    drv_linked = make_drv(evaluation=evaluation, attribute="shared-attr")
    cluster_packages(
        NixDerivation.objects.filter(pk__in=[drv_orphan.pk, drv_linked.pk])
    )
    make_suggestion(
        drvs={drv_linked: ProvenanceFlags.PACKAGE_NAME_MATCH},
        status=CVEDerivationClusterProposal.Status.ACCEPTED,
    )

    call_command("garbage_collect", stdout=StringIO())

    assert not NixDerivation.objects.filter(pk=drv_orphan.pk).exists()
    assert NixDerivation.objects.filter(pk=drv_linked.pk).exists()
    assert PackageDerivation.objects.filter(derivation=drv_linked).exists()
    assert PackageAttrpath.objects.filter(attrpath="shared-attr").exists()


@pytest.mark.parametrize(
    "date_published_age, date_reserved_age, expected_count",
    [
        (DEFAULT_CUTOFF_DAYS + 1, None, 0),
        (DEFAULT_CUTOFF_DAYS - 1, None, 1),
        (None, DEFAULT_CUTOFF_DAYS + 1, 0),
        (None, DEFAULT_CUTOFF_DAYS - 1, 1),
    ],
)
def test_proposal_deletion_by_cve_date(
    make_container: Callable[..., Container],
    make_suggestion: Callable[..., CVEDerivationClusterProposal],
    date_published_age: int | None,
    date_reserved_age: int | None,
    expected_count: int,
) -> None:
    """
    Proposals are deleted when the relevant CVE date exceeds the cutoff, preserved when within it.
    Falls back to `date_reserved` when `date_published` is absent.
    """
    container = make_container()
    if date_published_age is not None:
        CveRecord.objects.filter(pk=container.cve.pk).update(
            date_published=timezone.now() - timedelta(days=date_published_age),
        )
    elif date_reserved_age is not None:
        CveRecord.objects.filter(pk=container.cve.pk).update(
            date_published=None,
            date_reserved=timezone.now() - timedelta(days=date_reserved_age),
        )
    make_suggestion(container=container)

    call_command("garbage_collect", stdout=StringIO())

    assert CVEDerivationClusterProposal.objects.count() == expected_count


def test_stale_proposal_deletion_cascades_to_cache(
    make_container: Callable[..., Container],
    make_cached_suggestion: Callable[..., CVEDerivationClusterProposal],
) -> None:
    """Deleting a stale proposal removes CachedSuggestions and link rows via CASCADE."""
    from shared.models.cached import CachedSuggestions

    container = make_container()
    suggestion = make_cached_suggestion(
        container=container, age=timedelta(days=DEFAULT_CUTOFF_DAYS + 1)
    )

    assert DerivationClusterProposalLink.objects.filter(proposal=suggestion).exists()
    assert hasattr(suggestion, "cached")

    call_command("garbage_collect", stdout=StringIO())

    assert CVEDerivationClusterProposal.objects.count() == 0
    assert DerivationClusterProposalLink.objects.count() == 0
    assert CachedSuggestions.objects.count() == 0


def test_stale_proposal_deletion_cascades_to_notifications(
    make_container: Callable[..., Container],
    make_suggestion: Callable[..., CVEDerivationClusterProposal],
    user: User,
) -> None:
    """Old suggestions with notifications are deleted via CASCADE and the unread counter is updated."""
    from webview.models import SuggestionNotification

    container = make_container()
    suggestion = make_suggestion(
        container=container, age=timedelta(days=DEFAULT_CUTOFF_DAYS + 1)
    )
    user.profile.create_notification(suggestion)

    assert SuggestionNotification.objects.count() == 1
    assert user.profile.unread_notifications_count == 1

    call_command("garbage_collect", stdout=StringIO())

    assert SuggestionNotification.objects.count() == 0
    user.profile.refresh_from_db()
    assert user.profile.unread_notifications_count == 0


def test_gc_deletes_unlinked_derivation_from_stale_eval(
    make_evaluation: Callable[..., NixEvaluation],
    make_drv: Callable[..., NixDerivation],
) -> None:
    """
    Unlinked derivations from non-latest completed evaluations are deleted.
    The now-empty evaluation itself is kept: empty-evaluation cleanup only
    targets crashed/failed evaluations, not completed ones.
    """
    eval_old = make_evaluation(age=timedelta(days=1))
    drv_old = make_drv(evaluation=eval_old)

    eval_new = make_evaluation()
    drv_new = make_drv(evaluation=eval_new)

    call_command("garbage_collect", stdout=StringIO())

    assert not NixDerivation.objects.filter(pk=drv_old.pk).exists()
    assert NixEvaluation.objects.filter(pk=eval_old.pk).exists()

    assert NixDerivation.objects.filter(pk=drv_new.pk).exists()
    assert NixEvaluation.objects.filter(pk=eval_new.pk).exists()


def test_gc_preserves_linked_derivation_from_stale_eval(
    make_evaluation: Callable[..., NixEvaluation],
    make_drv: Callable[..., NixDerivation],
    make_suggestion: Callable[..., CVEDerivationClusterProposal],
) -> None:
    """
    Linked derivations from non-latest completed evaluations are preserved.
    """
    eval_old = make_evaluation(age=timedelta(days=1))
    drv = make_drv(evaluation=eval_old)
    make_suggestion(
        drvs={drv: ProvenanceFlags.PACKAGE_NAME_MATCH},
        status=CVEDerivationClusterProposal.Status.ACCEPTED,
    )

    make_evaluation()

    call_command("garbage_collect", stdout=StringIO())

    assert NixDerivation.objects.filter(pk=drv.pk).exists()


def test_gc_preserves_unlinked_derivation_from_latest_eval(
    drv: NixDerivation,
    evaluation: NixEvaluation,
) -> None:
    """
    Unlinked derivations from the latest completed evaluation are preserved.
    """
    call_command("garbage_collect", stdout=StringIO())

    assert NixDerivation.objects.filter(pk=drv.pk).exists()


def test_gc_preserves_unlinked_derivation_from_eval_the_branch_has_yet_to_move_to(
    make_evaluation: Callable[..., NixEvaluation],
    make_drv: Callable[..., NixDerivation],
) -> None:
    """
    A branch moves to an evaluation some time after it completed, so the derivations of both are still needed.
    """
    drv_current = make_drv()
    drv_pending = make_drv(evaluation=make_evaluation(move_branch=False))

    call_command("garbage_collect", stdout=StringIO())

    assert NixDerivation.objects.filter(pk=drv_current.pk).exists()
    assert NixDerivation.objects.filter(pk=drv_pending.pk).exists()


def test_gc_deletes_unlinked_derivation_from_superseded_eval_finishing_late(
    make_evaluation: Callable[..., NixEvaluation],
    make_drv: Callable[..., NixDerivation],
) -> None:
    """
    An evaluation of an older commit is stale even when it finishes after a newer one.
    """
    eval_old = make_evaluation(
        state=NixEvaluation.EvaluationState.IN_PROGRESS, age=timedelta(days=1)
    )
    drv_old = make_drv(evaluation=eval_old)

    eval_new = make_evaluation()
    drv_new = make_drv(evaluation=eval_new)

    eval_old.state = NixEvaluation.EvaluationState.COMPLETED
    eval_old.save()

    call_command("garbage_collect", stdout=StringIO())

    assert not NixDerivation.objects.filter(pk=drv_old.pk).exists()
    assert NixDerivation.objects.filter(pk=drv_new.pk).exists()


def test_gc_skips_batch_with_protected_derivation(
    make_drv: Callable[..., NixDerivation],
    make_suggestion: Callable[..., CVEDerivationClusterProposal],
) -> None:
    """
    A batch containing a derivation protected by a FK constraint is skipped with a warning, not a crash.
    This covers the race where a CVE match creates a link after the protected set was materialised during garbage collection.
    """
    drv = make_drv()
    make_suggestion(
        drvs={drv: ProvenanceFlags.PACKAGE_NAME_MATCH},
        status=CVEDerivationClusterProposal.Status.ACCEPTED,
    )

    out = StringIO()
    cmd = Command(stdout=out)
    cmd._delete_in_batches(
        qs=NixDerivation.objects.filter(pk=drv.pk),
        model=NixDerivation,
        pk_field="id",
        label="test",
        batch_size=1,
    )

    assert NixDerivation.objects.filter(pk=drv.pk).exists()
    assert "skipped" in out.getvalue()


def make_trigger_notification(
    channel_name: str, age: timedelta
) -> PgpubsubNotification:
    n = PgpubsubNotification.objects.create(channel=channel_name, payload={})
    PgpubsubNotification.objects.filter(pk=n.pk).update(created_at=timezone.now() - age)
    n.refresh_from_db()
    return n


@pytest.mark.parametrize(
    "channel_name",
    [
        RefreshSuggestion.name(),
        RefreshSuggestion.listen_safe_name(),
        UpdatedEvaluation.name(),
        UpdatedEvaluation.listen_safe_name(),
    ],
)
@pytest.mark.django_db
def test_gc_deletes_stale_rematching_notifications(channel_name: str) -> None:
    """
    `pgpubsub` records the channel identifier under two conventions depending on how the notification was emitted.
    Both conventions must be covered so that orphans left by any producer can be reclaimed.
    """
    make_trigger_notification(channel_name, age=timedelta(hours=25))

    call_command("garbage_collect", stdout=StringIO())

    assert not PgpubsubNotification.objects.filter(channel=channel_name).exists()


@pytest.mark.django_db
def test_gc_keeps_recent_rematching_notifications() -> None:
    """
    The threshold matches the interval at which fresh notifications are emitted by the evaluator.
    Anything younger might still be processed by the live listener.
    """
    make_trigger_notification(RefreshSuggestion.name(), age=timedelta(hours=23))

    call_command("garbage_collect", stdout=StringIO())

    assert PgpubsubNotification.objects.count() == 1


@pytest.mark.django_db
def test_gc_keeps_notifications_on_other_channels() -> None:
    """
    We only garbage-collect trigger channels that leave garbage.
    Unrelated channels stay untouched.
    """
    make_trigger_notification(NewContainer.listen_safe_name(), age=timedelta(days=30))

    call_command("garbage_collect", stdout=StringIO())

    assert PgpubsubNotification.objects.count() == 1
