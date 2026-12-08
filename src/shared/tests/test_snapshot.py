from collections.abc import Callable
from datetime import timedelta
from typing import Any

import pytest

from shared.models.nix_evaluation import (
    NixChannel,
    NixDerivation,
    NixEvaluation,
    NixpkgsBranch,
    parse_drv_name,
)
from shared.models.snapshot import BranchAttribute
from shared.snapshot import BranchSnapshot, Outcome, update_branch_snapshot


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

    result = update_branch_snapshot(evaluation, branch)

    assert result == BranchSnapshot("master", Outcome.INITIALISED, attributes=2)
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
    update_branch_snapshot(old, branch)

    new = make_evaluation()
    make_attr(new, "updated", version="2.0", homepage="https://new.org")
    make_attr(new, "same")
    make_attr(new, "added")
    result = update_branch_snapshot(new, branch)

    assert result == BranchSnapshot("master", Outcome.ADVANCED, attributes=3)
    assert present() == {"updated": "2.0", "same": "1.0", "added": "1.0"}
    assert BranchAttribute.objects.get(attrpath="updated").homepage == "https://new.org"
    assert set(BranchAttribute.objects.values_list("evaluation", flat=True)) == {new.pk}
    branch.refresh_from_db()
    assert branch.current_evaluation == new


def test_removed_attribute_is_kept_and_can_reappear(
    branch: NixpkgsBranch,
    make_evaluation: Callable[..., NixEvaluation],
    make_attr: Callable[..., NixDerivation],
) -> None:
    first = make_evaluation()
    for attribute in ["foo", "bar", "baz"]:
        make_attr(first, attribute)
    update_branch_snapshot(first, branch)

    second = make_evaluation()
    for attribute in ["foo", "bar"]:
        make_attr(second, attribute)
    result = update_branch_snapshot(second, branch)

    assert result == BranchSnapshot("master", Outcome.ADVANCED, attributes=2, removed=1)
    assert present() == {"foo": "1.0", "bar": "1.0"}
    baz = BranchAttribute.objects.get(attrpath="baz")
    assert (baz.present, baz.version, baz.evaluation) == (False, "1.0", first)

    third = make_evaluation()
    for attribute in ["foo", "bar"]:
        make_attr(third, attribute)
    make_attr(third, "baz", version="2.0")
    update_branch_snapshot(third, branch)

    assert present() == {"foo": "1.0", "bar": "1.0", "baz": "2.0"}
    baz.refresh_from_db()
    assert (baz.present, baz.evaluation) == (True, third)


def test_systems_are_folded(
    branch: NixpkgsBranch,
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
        evaluate(["aarch64-darwin", "x86_64-linux", "aarch64-linux"]), branch
    )
    foo = BranchAttribute.objects.get(attrpath="foo")
    assert foo.systems == ["aarch64-darwin", "aarch64-linux", "x86_64-linux"]
    assert foo.version == "1.0"

    # Without `x86_64-linux`, the next preferred system describes the attribute.
    update_branch_snapshot(evaluate(["aarch64-darwin", "aarch64-linux"]), branch)
    foo.refresh_from_db()
    assert foo.systems == ["aarch64-darwin", "aarch64-linux"]
    assert foo.version == "1.0-aarch64-linux"


def test_derivation_with_metadata_describes_attribute(
    branch: NixpkgsBranch,
    evaluation: NixEvaluation,
    make_attr: Callable[..., NixDerivation],
) -> None:
    make_attr(evaluation, "foo", system="aarch64-darwin", cpe_vendor="foo")
    without_metadata = make_attr(evaluation, "foo", system="x86_64-linux")
    without_metadata.metadata = None
    without_metadata.save()

    update_branch_snapshot(evaluation, branch)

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
    branch: NixpkgsBranch,
    evaluation: NixEvaluation,
    make_attr: Callable[..., NixDerivation],
    position: str | None,
    relative: str | None,
) -> None:
    make_attr(evaluation, "foo", position=position)

    update_branch_snapshot(evaluation, branch)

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
    branch: NixpkgsBranch,
    evaluation: NixEvaluation,
    make_attr: Callable[..., NixDerivation],
    name: str,
) -> None:
    drv = make_attr(evaluation, "foo")
    drv.name = name
    drv.save()

    update_branch_snapshot(evaluation, branch)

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
    update_branch_snapshot(newer, branch)
    older.state = NixEvaluation.EvaluationState.COMPLETED
    older.save()

    result = update_branch_snapshot(older, branch)

    assert result.outcome == Outcome.SKIPPED_OLDER
    assert present() == {"foo": "2.0"}
    branch.refresh_from_db()
    assert branch.current_evaluation == newer


def test_unfinished_evaluation_is_skipped(
    branch: NixpkgsBranch,
    make_evaluation: Callable[..., NixEvaluation],
    make_attr: Callable[..., NixDerivation],
) -> None:
    evaluation = make_evaluation(state=NixEvaluation.EvaluationState.IN_PROGRESS)
    make_attr(evaluation, "foo")

    result = update_branch_snapshot(evaluation, branch)

    assert result.outcome == Outcome.SKIPPED_NOT_COMPLETED
    assert not BranchAttribute.objects.exists()


def test_same_evaluation_again_changes_nothing(
    branch: NixpkgsBranch,
    make_evaluation: Callable[..., NixEvaluation],
    make_attr: Callable[..., NixDerivation],
) -> None:
    old = make_evaluation()
    make_attr(old, "foo")
    make_attr(old, "removed")
    update_branch_snapshot(old, branch)
    new = make_evaluation()
    make_attr(new, "foo", version="2.0")
    update_branch_snapshot(new, branch)
    rows = list(BranchAttribute.objects.order_by("pk").values())

    result = update_branch_snapshot(new, branch)

    assert result.outcome == Outcome.ALREADY_CURRENT
    assert list(BranchAttribute.objects.order_by("pk").values()) == rows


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
    update_branch_snapshot(on_release, release)

    on_both = make_evaluation()
    on_both.on_branches.add(release)
    make_attr(on_both, "foo", version="2.0")
    results = [update_branch_snapshot(on_both, b) for b in (branch, release)]

    assert [r.outcome for r in results] == [Outcome.INITIALISED, Outcome.ADVANCED]
    assert set(
        BranchAttribute.objects.values_list("branch", "attrpath", "version")
    ) == {
        ("master", "foo", "2.0"),
        ("release-26.05", "foo", "2.0"),
    }
    for b in (branch, release):
        b.refresh_from_db()
        assert b.current_evaluation == on_both


def test_only_the_given_branch_is_updated(
    make_branch: Callable[..., NixpkgsBranch],
    make_evaluation: Callable[..., NixEvaluation],
    make_attr: Callable[..., NixDerivation],
) -> None:
    release = make_branch("release-26.05")
    evaluation = make_evaluation()
    evaluation.on_branches.add(release)
    make_attr(evaluation, "foo")

    result = update_branch_snapshot(evaluation, release)

    assert result.outcome == Outcome.INITIALISED
    assert BranchAttribute.objects.get().branch == release


def test_current_excludes_untracked_branches(
    branch: NixpkgsBranch,
    make_branch: Callable[..., NixpkgsBranch],
    make_channel: Callable[..., NixChannel],
    make_evaluation: Callable[..., NixEvaluation],
    make_attr: Callable[..., NixDerivation],
) -> None:
    old_release = make_branch("release-20.03")
    end_of_life = make_channel(
        channel_branch="nixos-20.03",
        release_branch=old_release,
        state=NixChannel.ChannelState.END_OF_LIFE,
    )
    tracked = make_evaluation()
    make_attr(tracked, "foo")
    update_branch_snapshot(tracked, branch)
    untracked = make_evaluation(channel=end_of_life)
    make_attr(untracked, "bar")
    update_branch_snapshot(untracked, old_release)

    assert list(
        BranchAttribute.objects.current().values_list("attrpath", flat=True)
    ) == ["foo"]
