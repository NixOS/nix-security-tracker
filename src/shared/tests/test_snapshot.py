from collections.abc import Callable
from datetime import timedelta
from io import StringIO
from typing import Any
from unittest import mock

import pytest
from django.core.management import CommandError, call_command
from django.db import transaction
from django.db.backends.utils import CursorWrapper

from shared import snapshot
from shared.listeners.package_clustering import cluster_after_evaluation
from shared.models.nix_evaluation import (
    NixChannel,
    NixDerivation,
    NixEvaluation,
    NixpkgsBranch,
    parse_drv_name,
)
from shared.models.package import PackageAttrpath
from shared.models.snapshot import BranchAttribute, BranchAttributeChange
from shared.snapshot import BranchSnapshot, Outcome, update_branch_snapshot

Kind = BranchAttributeChange.Kind


@pytest.fixture
def make_attr(
    make_drv: Callable[..., NixDerivation],
) -> Callable[..., NixDerivation]:
    """A derivation of `attribute` in `evaluation`"""

    def wrapped(
        evaluation: NixEvaluation,
        attribute: str,
        version: str = "1.0",
        pname: str | None = None,
        **kwargs: Any,
    ) -> NixDerivation:
        return make_drv(
            pname=pname or attribute,
            version=version,
            attribute=attribute,
            evaluation=evaluation,
            **kwargs,
        )

    return wrapped


def outcomes(results: list[BranchSnapshot]) -> dict[str, Outcome]:
    return {result.branch: result.outcome for result in results}


def changes(evaluation: NixEvaluation) -> dict[str, tuple[str, list[str]]]:
    """Kind and changed fields by attribute of what changed on `master` with `evaluation`"""
    return {
        change.attrpath: (change.kind, change.changed_fields)
        for change in BranchAttributeChange.objects.filter(
            branch="master", new_evaluation=evaluation
        )
    }


def present() -> dict[str, str]:
    """Version by attribute of what's currently on `master`"""
    return dict(
        BranchAttribute.objects.current()
        .filter(branch="master")
        .values_list("attrpath", "version")
    )


def test_first_snapshot(
    branch: NixpkgsBranch,
    evaluation: NixEvaluation,
    make_attr: Callable[..., NixDerivation],
) -> None:
    make_attr(
        evaluation,
        "foo",
        version="1.2.3",
        description="Foo",
        homepage="https://foo.org",
        cpe_vendor="foo-project",
        cpe_product="foo",
        known_vulnerabilities=["CVE-2025-0001"],
    )
    make_attr(evaluation, "python3Packages.bar", pname="python3.13-bar")

    results = update_branch_snapshot(evaluation)

    assert results == [BranchSnapshot("master", Outcome.INITIALISED, attributes=2)]
    assert not BranchAttributeChange.objects.exists()
    foo = BranchAttribute.objects.get(attrpath="foo")
    assert (foo.name, foo.pname, foo.version) == ("foo-1.2.3", "foo", "1.2.3")
    assert (foo.description, foo.homepage) == ("Foo", "https://foo.org")
    assert (foo.cpe_vendor, foo.cpe_product) == ("foo-project", "foo")
    assert foo.known_vulnerabilities == ["CVE-2025-0001"]
    assert foo.systems == ["x86_64-linux"]
    assert (foo.branch, foo.evaluation, foo.present) == (branch, evaluation, True)
    bar = BranchAttribute.objects.get(attrpath="python3Packages.bar")
    assert (bar.pname, bar.version) == ("python3.13-bar", "1.0")
    branch.refresh_from_db()
    assert branch.current_evaluation == evaluation


def test_newer_evaluation_replaces_snapshot(
    branch: NixpkgsBranch,
    make_evaluation: Callable[..., NixEvaluation],
    make_attr: Callable[..., NixDerivation],
) -> None:
    old = make_evaluation()
    make_attr(old, "updated", version="1.0", homepage="https://old.org")
    make_attr(old, "same")
    update_branch_snapshot(old)

    new = make_evaluation()
    make_attr(new, "updated", version="2.0", homepage="https://new.org")
    make_attr(new, "same")
    make_attr(new, "added")
    results = update_branch_snapshot(new)

    assert results == [
        BranchSnapshot(
            "master",
            Outcome.ADVANCED,
            attributes=3,
            changes={Kind.VERSION_CHANGED: 1, Kind.ADDED: 1},
        )
    ]
    assert present() == {"updated": "2.0", "same": "1.0", "added": "1.0"}
    assert BranchAttribute.objects.get(attrpath="updated").homepage == "https://new.org"
    assert set(BranchAttribute.objects.values_list("evaluation", flat=True)) == {new.pk}
    branch.refresh_from_db()
    assert branch.current_evaluation == new


def test_removed_attribute_is_kept_and_can_reappear(
    make_evaluation: Callable[..., NixEvaluation],
    make_attr: Callable[..., NixDerivation],
) -> None:
    first = make_evaluation()
    for attribute in ["foo", "bar", "baz"]:
        make_attr(first, attribute)
    update_branch_snapshot(first)

    second = make_evaluation()
    for attribute in ["foo", "bar"]:
        make_attr(second, attribute)
    results = update_branch_snapshot(second)

    assert results == [
        BranchSnapshot(
            "master",
            Outcome.ADVANCED,
            attributes=2,
            removed=1,
            changes={Kind.REMOVED: 1},
        )
    ]
    assert present() == {"foo": "1.0", "bar": "1.0"}
    baz = BranchAttribute.objects.get(attrpath="baz")
    assert (baz.present, baz.version, baz.evaluation) == (False, "1.0", first)
    assert changes(second) == {"baz": (Kind.REMOVED, [])}
    removed = BranchAttributeChange.objects.get(new_evaluation=second)
    assert (removed.old_version, removed.new_version) == ("1.0", None)

    # It stays removed, which is no further change.
    third = make_evaluation()
    for attribute in ["foo", "bar"]:
        make_attr(third, attribute)
    update_branch_snapshot(third)

    assert changes(third) == {}

    fourth = make_evaluation()
    for attribute in ["foo", "bar"]:
        make_attr(fourth, attribute)
    make_attr(fourth, "baz", version="2.0")
    update_branch_snapshot(fourth)

    assert present() == {"foo": "1.0", "bar": "1.0", "baz": "2.0"}
    baz.refresh_from_db()
    assert (baz.present, baz.evaluation) == (True, fourth)
    assert changes(fourth) == {"baz": (Kind.ADDED, [])}
    added = BranchAttributeChange.objects.get(new_evaluation=fourth)
    assert (added.old_version, added.new_version) == ("1.0", "2.0")


def test_kinds_of_changes(
    make_evaluation: Callable[..., NixEvaluation],
    make_attr: Callable[..., NixDerivation],
) -> None:
    old = make_evaluation()
    make_attr(old, "version", cpe_vendor="v")
    make_attr(old, "meta", homepage="https://old.org", cpe_product="old")
    make_attr(old, "moved", position="/tmp/tmpold/pkgs/moved/default.nix:3")
    make_attr(old, "same", position="/tmp/tmpold/pkgs/same.nix:1", description="Old")
    make_attr(old, "removed")
    update_branch_snapshot(old)

    new = make_evaluation()
    make_attr(new, "version", version="2.0", cpe_vendor="w")
    make_attr(new, "meta", homepage="https://new.org", cpe_product="new")
    make_attr(new, "moved", position="/tmp/tmpnew/pkgs/by-name/mo/moved/package.nix:3")
    # Neither is another line in another working tree a change, nor another description.
    make_attr(new, "same", position="/tmp/tmpnew/pkgs/same.nix:2", description="New")
    make_attr(new, "added")
    update_branch_snapshot(new)

    assert changes(new) == {
        "version": (Kind.VERSION_CHANGED, ["cpe_vendor"]),
        "meta": (Kind.META_CHANGED, ["homepage", "cpe_product"]),
        "moved": (Kind.META_CHANGED, ["position"]),
        "removed": (Kind.REMOVED, []),
        "added": (Kind.ADDED, []),
    }
    version = BranchAttributeChange.objects.get(attrpath="version")
    assert (version.old_version, version.new_version) == ("1.0", "2.0")
    assert (version.old_evaluation, version.new_evaluation) == (old, new)
    added = BranchAttributeChange.objects.get(attrpath="added")
    assert (added.old_version, added.new_version) == (None, "1.0")
    # The snapshot itself takes everything.
    same = BranchAttribute.objects.get(attrpath="same")
    assert (same.position, same.description) == ("pkgs/same.nix:2", "New")


def test_systems_are_folded(
    make_evaluation: Callable[..., NixEvaluation],
    make_attr: Callable[..., NixDerivation],
) -> None:
    def evaluate(systems: list[str]) -> NixEvaluation:
        evaluation = make_evaluation()
        for system in systems:
            # Systems disagree on the version.
            version = "1.0" if system == "x86_64-linux" else f"1.0-{system}"
            make_attr(evaluation, "foo", version=version, system=system)
        make_attr(evaluation, "bar")
        return evaluation

    update_branch_snapshot(
        evaluate(["aarch64-darwin", "x86_64-linux", "aarch64-linux"])
    )
    foo = BranchAttribute.objects.get(attrpath="foo")
    assert foo.systems == ["aarch64-darwin", "aarch64-linux", "x86_64-linux"]
    assert foo.version == "1.0"

    # Without `x86_64-linux`, the next preferred system describes the attribute.
    update_branch_snapshot(evaluate(["aarch64-darwin", "aarch64-linux"]))
    foo.refresh_from_db()
    assert foo.systems == ["aarch64-darwin", "aarch64-linux"]
    assert foo.version == "1.0-aarch64-linux"


def test_derivation_with_metadata_describes_attribute(
    evaluation: NixEvaluation,
    make_attr: Callable[..., NixDerivation],
) -> None:
    make_attr(evaluation, "foo", system="aarch64-darwin", cpe_vendor="foo")
    without_metadata = make_attr(evaluation, "foo", system="x86_64-linux")
    without_metadata.metadata = None
    without_metadata.save()

    update_branch_snapshot(evaluation)

    assert BranchAttribute.objects.get(attrpath="foo").cpe_vendor == "foo"


@pytest.mark.parametrize(
    "position,relative",
    [
        (
            "/tmp/tmpfh7ff2xs/pkgs/development/python-modules/qemu/default.nix:67",
            "pkgs/development/python-modules/qemu/default.nix:67",
        ),
        (
            "/nix/store/0123abcd-source/pkgs/by-name/he/hello/package.nix:4",
            "pkgs/by-name/he/hello/package.nix:4",
        ),
        ("pkgs/top-level/all-packages.nix:10", "pkgs/top-level/all-packages.nix:10"),
        (None, None),
    ],
)
def test_position_is_relative_to_nixpkgs(
    evaluation: NixEvaluation,
    make_attr: Callable[..., NixDerivation],
    position: str | None,
    relative: str | None,
) -> None:
    make_attr(evaluation, "foo", position=position)

    update_branch_snapshot(evaluation)

    assert BranchAttribute.objects.get(attrpath="foo").position == relative


@pytest.mark.parametrize(
    "name",
    [
        "hello-2.12",
        "python3.13-requests-2.32.3",
        "nix-2.24.0pre20240101_abcdef",
        "linux-6.6.1-rt",
        "foo",
        "foo-bar",
        "foo-bar-1",
        "foo--1",
        "-1.0",
        "gcc-wrapper-13.2.0",
        "openssl-3.0.13-dev",
    ],
)
def test_name_is_split_as_by_parse_drv_name(
    evaluation: NixEvaluation,
    make_attr: Callable[..., NixDerivation],
    name: str,
) -> None:
    drv = make_attr(evaluation, "foo")
    drv.name = name
    drv.save()

    update_branch_snapshot(evaluation)

    foo = BranchAttribute.objects.get(attrpath="foo")
    assert (foo.pname, foo.version) == parse_drv_name(name)


def test_older_evaluation_finishing_late_is_skipped(
    branch: NixpkgsBranch,
    make_evaluation: Callable[..., NixEvaluation],
    make_attr: Callable[..., NixDerivation],
) -> None:
    older = make_evaluation(
        state=NixEvaluation.EvaluationState.IN_PROGRESS, age=timedelta(hours=1)
    )
    make_attr(older, "foo", version="1.0")
    newer = make_evaluation()
    make_attr(newer, "foo", version="2.0")
    update_branch_snapshot(newer)
    older.state = NixEvaluation.EvaluationState.COMPLETED
    older.save()

    results = update_branch_snapshot(older)

    assert outcomes(results) == {"master": Outcome.SKIPPED_OLDER}
    assert present() == {"foo": "2.0"}
    branch.refresh_from_db()
    assert branch.current_evaluation == newer


def test_unfinished_evaluation_is_skipped(
    make_evaluation: Callable[..., NixEvaluation],
    make_attr: Callable[..., NixDerivation],
) -> None:
    evaluation = make_evaluation(state=NixEvaluation.EvaluationState.IN_PROGRESS)
    make_attr(evaluation, "foo")

    results = update_branch_snapshot(evaluation)

    assert outcomes(results) == {"master": Outcome.SKIPPED_NOT_COMPLETED}
    assert not BranchAttribute.objects.exists()


def test_same_evaluation_again_changes_nothing(
    make_evaluation: Callable[..., NixEvaluation],
    make_attr: Callable[..., NixDerivation],
) -> None:
    old = make_evaluation()
    make_attr(old, "foo")
    make_attr(old, "removed")
    update_branch_snapshot(old)
    new = make_evaluation()
    make_attr(new, "foo", version="2.0")
    update_branch_snapshot(new)
    rows = list(BranchAttribute.objects.order_by("pk").values())

    results = update_branch_snapshot(new)

    assert outcomes(results) == {"master": Outcome.ALREADY_CURRENT}
    assert list(BranchAttribute.objects.order_by("pk").values()) == rows
    assert BranchAttributeChange.objects.count() == 2


def test_evaluation_on_two_branches(
    branch: NixpkgsBranch,
    make_branch: Callable[..., NixpkgsBranch],
    make_channel: Callable[..., NixChannel],
    make_evaluation: Callable[..., NixEvaluation],
    make_attr: Callable[..., NixDerivation],
) -> None:
    release = make_branch("release-26.05")
    release_channel = make_channel(
        channel_branch="nixos-26.05",
        release_branch=release,
        state=NixChannel.ChannelState.STABLE,
    )
    on_release = make_evaluation(channel=release_channel)
    make_attr(on_release, "foo")
    update_branch_snapshot(on_release)

    on_both = make_evaluation()
    on_both.on_branches.add(release)
    make_attr(on_both, "foo", version="2.0")
    results = update_branch_snapshot(on_both)

    assert outcomes(results) == {
        "master": Outcome.INITIALISED,
        "release-26.05": Outcome.ADVANCED,
    }
    assert set(
        BranchAttribute.objects.values_list("branch", "attrpath", "version")
    ) == {
        ("master", "foo", "2.0"),
        ("release-26.05", "foo", "2.0"),
    }
    for b in (branch, release):
        b.refresh_from_db()
        assert b.current_evaluation == on_both
    assert list(
        BranchAttributeChange.objects.values_list("branch", "attrpath", "kind")
    ) == [("release-26.05", "foo", Kind.VERSION_CHANGED)]


def test_only_given_branches_are_updated(
    make_branch: Callable[..., NixpkgsBranch],
    make_evaluation: Callable[..., NixEvaluation],
    make_attr: Callable[..., NixDerivation],
) -> None:
    release = make_branch("release-26.05")
    evaluation = make_evaluation()
    evaluation.on_branches.add(release)
    make_attr(evaluation, "foo")

    results = update_branch_snapshot(evaluation, branches=[release])

    assert outcomes(results) == {"release-26.05": Outcome.INITIALISED}
    assert BranchAttribute.objects.get().branch == release


def test_evaluation_that_lost_most_attributes_is_refused(
    branch: NixpkgsBranch,
    make_evaluation: Callable[..., NixEvaluation],
    make_attr: Callable[..., NixDerivation],
) -> None:
    old = make_evaluation()
    for attribute in ["a", "b", "c"]:
        make_attr(old, attribute)
    update_branch_snapshot(old)
    broken = make_evaluation()
    make_attr(broken, "a", version="2.0")

    results = update_branch_snapshot(broken)

    assert results == [
        BranchSnapshot("master", Outcome.SKIPPED_SHRUNK, attributes=1, removed=2)
    ]
    assert present() == {"a": "1.0", "b": "1.0", "c": "1.0"}
    assert not BranchAttributeChange.objects.exists()
    branch.refresh_from_db()
    assert branch.current_evaluation == old

    results = update_branch_snapshot(broken, allow_shrinking=True)

    assert outcomes(results) == {"master": Outcome.ADVANCED}
    assert present() == {"a": "2.0"}


def test_current_excludes_untracked_branches(
    make_branch: Callable[..., NixpkgsBranch],
    make_channel: Callable[..., NixChannel],
    make_evaluation: Callable[..., NixEvaluation],
    make_attr: Callable[..., NixDerivation],
) -> None:
    end_of_life = make_channel(
        channel_branch="nixos-20.03",
        release_branch=make_branch("release-20.03"),
        state=NixChannel.ChannelState.END_OF_LIFE,
    )
    tracked = make_evaluation()
    make_attr(tracked, "foo")
    update_branch_snapshot(tracked)
    untracked = make_evaluation(channel=end_of_life)
    make_attr(untracked, "bar")
    update_branch_snapshot(untracked)

    assert list(
        BranchAttribute.objects.current().values_list("attrpath", flat=True)
    ) == ["foo"]


@pytest.fixture
def complete() -> Callable[[NixEvaluation], None]:
    """Run what follows an evaluation completing, without scheduling suggestion refreshes"""

    def wrapped(evaluation: NixEvaluation) -> None:
        in_progress = NixEvaluation(state=NixEvaluation.EvaluationState.IN_PROGRESS)
        with (
            mock.patch("shared.listeners.package_clustering.pgpubsub.notify"),
            transaction.atomic(),
        ):
            cluster_after_evaluation(old=in_progress, new=evaluation)

    return wrapped


def test_completed_evaluation_gets_snapshot(
    branch: NixpkgsBranch,
    evaluation: NixEvaluation,
    make_attr: Callable[..., NixDerivation],
    complete: Callable[[NixEvaluation], None],
) -> None:
    make_attr(evaluation, "foo")

    complete(evaluation)

    assert present() == {"foo": "1.0"}
    branch.refresh_from_db()
    assert branch.current_evaluation == evaluation


def test_failed_evaluation_gets_no_snapshot(
    make_evaluation: Callable[..., NixEvaluation],
    make_attr: Callable[..., NixDerivation],
    complete: Callable[[NixEvaluation], None],
) -> None:
    evaluation = make_evaluation(state=NixEvaluation.EvaluationState.FAILED)
    make_attr(evaluation, "foo")

    complete(evaluation)

    assert not BranchAttribute.objects.exists()


def test_failing_snapshot_keeps_clustering(
    evaluation: NixEvaluation,
    make_attr: Callable[..., NixDerivation],
    complete: Callable[[NixEvaluation], None],
) -> None:
    make_attr(evaluation, "foo")

    with mock.patch(
        "shared.snapshot._upsert", side_effect=RuntimeError("Snapshot failed")
    ):
        complete(evaluation)

    assert not BranchAttribute.objects.exists()
    assert PackageAttrpath.objects.filter(attrpath="foo").exists()


@pytest.fixture
def fail_snapshot_of() -> Callable[[str], Any]:
    """Make taking a snapshot of the given branch raise"""
    upsert = snapshot._upsert

    def wrapped(failing: str) -> Any:
        def side_effect(
            cursor: CursorWrapper, branch: str, evaluation: NixEvaluation
        ) -> None:
            if branch == failing:
                raise RuntimeError("Snapshot failed")
            upsert(cursor, branch, evaluation)

        return mock.patch("shared.snapshot._upsert", side_effect=side_effect)

    return wrapped


@pytest.mark.parametrize(
    "failing,working",
    [("master", "release-26.05"), ("release-26.05", "master")],
)
def test_failing_branch_keeps_snapshots_of_other_branches(
    make_branch: Callable[..., NixpkgsBranch],
    evaluation: NixEvaluation,
    make_attr: Callable[..., NixDerivation],
    complete: Callable[[NixEvaluation], None],
    fail_snapshot_of: Callable[[str], Any],
    failing: str,
    working: str,
) -> None:
    evaluation.on_branches.add(make_branch("release-26.05"))
    make_attr(evaluation, "foo")

    with fail_snapshot_of(failing):
        complete(evaluation)

    assert list(BranchAttribute.objects.values_list("branch", "attrpath")) == [
        (working, "foo")
    ]
    assert NixpkgsBranch.objects.get(name=working).current_evaluation == evaluation
    assert NixpkgsBranch.objects.get(name=failing).current_evaluation is None


def test_update_branch_snapshots_command_continues_after_failing_branch(
    make_branch: Callable[..., NixpkgsBranch],
    make_channel: Callable[..., NixChannel],
    make_evaluation: Callable[..., NixEvaluation],
    make_attr: Callable[..., NixDerivation],
    fail_snapshot_of: Callable[[str], Any],
) -> None:
    make_attr(make_evaluation(), "foo")
    release = make_channel(
        channel_branch="nixos-26.05",
        release_branch=make_branch("release-26.05"),
        state=NixChannel.ChannelState.STABLE,
    )
    make_attr(make_evaluation(channel=release), "foo")

    out = StringIO()
    with (
        fail_snapshot_of("master"),
        pytest.raises(CommandError, match="Failed to take snapshots of: master"),
    ):
        call_command("update_branch_snapshots", stdout=out)

    assert [line.split(" at ")[0] for line in out.getvalue().splitlines()] == [
        "master: failed",
        "release-26.05: initialised",
    ]
    assert BranchAttribute.objects.get().branch.name == "release-26.05"


def test_update_branch_snapshots_command(
    branch: NixpkgsBranch,
    make_branch: Callable[..., NixpkgsBranch],
    make_channel: Callable[..., NixChannel],
    make_evaluation: Callable[..., NixEvaluation],
    make_attr: Callable[..., NixDerivation],
) -> None:
    older = make_evaluation(
        state=NixEvaluation.EvaluationState.IN_PROGRESS, age=timedelta(days=1)
    )
    make_attr(older, "foo", version="1.0")
    latest = make_evaluation()
    make_attr(latest, "foo", version="2.0")
    # Finishing last doesn't make it the latest.
    older.state = NixEvaluation.EvaluationState.COMPLETED
    older.save()
    make_attr(make_evaluation(state=NixEvaluation.EvaluationState.CRASHED), "foo")
    end_of_life = make_channel(
        channel_branch="nixos-20.03",
        release_branch=make_branch("release-20.03"),
        state=NixChannel.ChannelState.END_OF_LIFE,
    )
    make_attr(make_evaluation(channel=end_of_life), "foo")
    make_channel(
        channel_branch="nixos-26.05",
        release_branch=make_branch("release-26.05"),
        state=NixChannel.ChannelState.STABLE,
    )

    out = StringIO()
    call_command("update_branch_snapshots", stdout=out)

    assert out.getvalue().splitlines() == [
        f"master: initialised at {latest}, 1 attributes, no changes",
        "release-26.05: no completed evaluation",
    ]
    assert list(BranchAttribute.objects.values_list("branch", "version")) == [
        ("master", "2.0")
    ]
    branch.refresh_from_db()
    assert branch.current_evaluation == latest

    out = StringIO()
    call_command("update_branch_snapshots", stdout=out)

    assert out.getvalue().splitlines()[0].startswith("master: already_current")


def test_update_branch_snapshots_command_allows_shrinking(
    make_evaluation: Callable[..., NixEvaluation],
    make_attr: Callable[..., NixDerivation],
) -> None:
    old = make_evaluation(age=timedelta(days=1))
    for attribute in ["a", "b", "c"]:
        make_attr(old, attribute)
    update_branch_snapshot(old)
    make_attr(make_evaluation(), "a")

    call_command("update_branch_snapshots", stdout=StringIO())
    assert present() == {"a": "1.0", "b": "1.0", "c": "1.0"}

    call_command("update_branch_snapshots", "--allow-shrinking", stdout=StringIO())
    assert present() == {"a": "1.0"}
