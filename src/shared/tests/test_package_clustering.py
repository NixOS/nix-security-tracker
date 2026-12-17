import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from io import StringIO

import pglock
import pytest
from django.conf import settings
from django.core.management import call_command
from django.db import OperationalError, close_old_connections, connection, transaction
from rest_framework.exceptions import ValidationError

from shared.listeners.package_clustering import (
    cluster_after_evaluation,
)
from shared.models.nix_evaluation import (
    NixChannel,
    NixDerivation,
    NixEvaluation,
    NixMaintainer,
    NixpkgsBranch,
)
from shared.models.package import Package, PackageAttrpath, PackageDerivation
from shared.package_clustering import (
    PackageCorrectionConflictError,
    cluster_packages,
    merge_packages,
    split_package,
)


def test_attrpath_match(
    drv: NixDerivation,
    make_package: Callable[..., Package],
) -> None:
    """
    Test Known attrpath maps to existing package.
    No new package or attrpath is created.
    """
    pkg = make_package(drv)

    cluster_packages(NixDerivation.objects.filter(pk=drv.pk))

    assert PackageDerivation.objects.get(derivation=drv).package == pkg
    assert Package.objects.count() == 1
    assert PackageAttrpath.objects.count() == 1


def test_name_homepage_match(
    drv: NixDerivation,
    make_package: Callable[..., Package],
) -> None:
    """
    Test derivation with no registered attrpath but matching (pname, homepage) maps to existing package.
    Its attrpath is registered alongside the existing one.
    """

    assert drv.metadata
    pkg = make_package(drv, homepage=drv.metadata.homepage, attrpath="some-other-attr")

    cluster_packages(NixDerivation.objects.filter(pk=drv.pk))

    assert PackageDerivation.objects.get(derivation=drv).package == pkg
    assert Package.objects.count() == 1
    assert PackageAttrpath.objects.count() == 2
    assert PackageAttrpath.objects.filter(attrpath=drv.attribute).exists()


def test_new_package(
    drv: NixDerivation,
) -> None:
    """
    Test unmatched derivation creates a new `Package` and `PackageAttrpath`.
    `homepage` and `description` are seeded on the package and nulled on the derivation metadata.
    """
    assert drv.metadata
    original_homepage = drv.metadata.homepage
    original_description = drv.metadata.description

    cluster_packages(NixDerivation.objects.filter(pk=drv.pk))

    link = PackageDerivation.objects.get(derivation=drv)
    assert link.package.name == drv.pname
    assert link.package.homepage == original_homepage
    assert link.package.description == original_description
    assert Package.objects.count() == 1
    assert PackageAttrpath.objects.count() == 1
    assert PackageAttrpath.objects.filter(attrpath=drv.attribute).exists()

    drv.metadata.refresh_from_db()
    assert drv.metadata.homepage is None
    assert drv.metadata.description is None


def test_intra_batch_dedup(
    make_drv: Callable[..., NixDerivation],
) -> None:
    """
    Test two derivations with the same (pname, homepage) but distinct drv paths share a single Package.
    """
    drv1 = make_drv(attribute="foo", version="1.0")
    drv2 = make_drv(attribute="fooAlias", version="2.0")

    cluster_packages(NixDerivation.objects.filter(pk__in=[drv1.pk, drv2.pk]))

    pkg1 = PackageDerivation.objects.get(derivation=drv1).package
    pkg2 = PackageDerivation.objects.get(derivation=drv2).package
    assert pkg1 == pkg2
    assert Package.objects.count() == 1
    assert PackageAttrpath.objects.count() == 2


def test_drv_path_grouping(
    make_drv: Callable[..., NixDerivation],
) -> None:
    """
    Test derivations sharing a drv path are assigned to one package with all their attrpaths registered.
    """
    drv1 = make_drv(attribute="foo")
    drv2 = make_drv(attribute="fooAlias")
    assert drv1.derivation_path == drv2.derivation_path

    cluster_packages(NixDerivation.objects.filter(pk__in=[drv1.pk, drv2.pk]))

    pkg1 = PackageDerivation.objects.get(derivation=drv1).package
    pkg2 = PackageDerivation.objects.get(derivation=drv2).package
    assert pkg1 == pkg2
    assert Package.objects.count() == 1
    assert PackageAttrpath.objects.count() == 2


def test_same_homepage_different_pname_creates_new_package(
    make_drv: Callable[..., NixDerivation],
    make_package: Callable[..., Package],
) -> None:
    """
    Test a derivation with an unknown attrpath that shares only the homepage with an existing package gets its own package.
    E.g. `python3.foo` (pname `python-foo`) next to `foo`, both pointing at `foo.com`.
    """
    existing = make_package(name="foo", homepage="https://foo.com", attrpath="foo")
    drv = make_drv(
        pname="python-foo", attribute="python3.foo", homepage="https://foo.com"
    )

    cluster_packages(NixDerivation.objects.filter(pk=drv.pk))

    pkg = PackageDerivation.objects.get(derivation=drv).package
    assert pkg != existing
    assert pkg.name == "python-foo"
    assert pkg.homepage == "https://foo.com"
    assert list(pkg.attrpaths.values_list("attrpath", flat=True)) == ["python3.foo"]
    assert Package.objects.count() == 2


def test_attrpath_match_takes_precedence_over_pname(
    make_drv: Callable[..., NixDerivation],
    make_package: Callable[..., Package],
) -> None:
    """
    Test a derivation whose attrpath is already registered joins that package even if its pname differs.
    The package keeps its name, since it is shorter than the derivation's pname.
    """
    existing = make_package(name="foo", homepage="https://foo.com", attrpath="foo")
    drv = make_drv(pname="python-foo", attribute="foo", homepage="https://foo.com")

    cluster_packages(NixDerivation.objects.filter(pk=drv.pk), update_packages=True)

    assert PackageDerivation.objects.get(derivation=drv).package == existing
    existing.refresh_from_db()
    assert existing.name == "foo"
    assert Package.objects.count() == 1
    assert PackageAttrpath.objects.count() == 1


def test_update_packages_takes_shortest_pname(
    make_drv: Callable[..., NixDerivation],
    make_package: Callable[..., Package],
) -> None:
    """
    Test when several derivations in a batch update the same package, it gets the shortest pname.
    """
    existing = make_package(name="old-name", homepage="https://foo.com", attrpath="foo")
    PackageAttrpath.objects.create(package=existing, attrpath="python3.foo")
    drvs = [
        make_drv(
            pname="python3-foo", attribute="python3.foo", homepage="https://foo.com"
        ),
        make_drv(pname="foo", attribute="foo", homepage="https://foo.com"),
    ]

    cluster_packages(
        NixDerivation.objects.filter(pk__in=[drv.pk for drv in drvs]),
        update_packages=True,
    )

    existing.refresh_from_db()
    assert existing.name == "foo"
    assert Package.objects.count() == 1


def test_update_packages_keeps_shorter_current_name(
    make_drv: Callable[..., NixDerivation],
    make_package: Callable[..., Package],
) -> None:
    """
    Test a package keeps its current name if it is shorter than the derivation's pname,
    while `homepage` and `description` are still updated.
    """
    existing = make_package(
        name="foo", homepage="https://old.foo.com", attrpath="python3.foo"
    )
    drv = make_drv(
        pname="python3-foo", attribute="python3.foo", homepage="https://foo.com"
    )

    cluster_packages(NixDerivation.objects.filter(pk=drv.pk), update_packages=True)

    existing.refresh_from_db()
    assert existing.name == "foo"
    assert existing.homepage == "https://foo.com"


def test_duplicate_name_homepage_joins_oldest_package(
    make_drv: Callable[..., NixDerivation],
    make_package: Callable[..., Package],
) -> None:
    """
    Test `(name, homepage)` is no longer unique: with several matching packages, an unknown attrpath joins the oldest one.
    """
    oldest = make_package(name="foo", homepage="https://foo.com", attrpath="foo")
    make_package(name="foo", homepage="https://foo.com", attrpath="fooFork")
    drv = make_drv(pname="foo", attribute="fooAlias", homepage="https://foo.com")

    cluster_packages(NixDerivation.objects.filter(pk=drv.pk))

    assert PackageDerivation.objects.get(derivation=drv).package == oldest
    assert PackageAttrpath.objects.get(attrpath="fooAlias").package == oldest
    assert Package.objects.count() == 2


def test_null_homepage_matches_null_homepage(
    make_drv: Callable[..., NixDerivation],
) -> None:
    """
    Test a derivation without homepage matches an existing package with the same name and no homepage.
    """
    # Created directly: `make_package` substitutes a default for a missing homepage.
    existing = Package.objects.create(name="foo", homepage=None)
    PackageAttrpath.objects.create(package=existing, attrpath="foo")
    drv = make_drv(pname="foo", attribute="fooAlias", homepage=None)

    cluster_packages(NixDerivation.objects.filter(pk=drv.pk))

    assert PackageDerivation.objects.get(derivation=drv).package == existing
    assert Package.objects.count() == 1


def test_already_matched_skipped(
    drv: NixDerivation,
) -> None:
    """
    Derivations that already have a PackageDerivation are not processed again.
    """
    cluster_packages(NixDerivation.objects.filter(pk=drv.pk))
    cluster_packages(NixDerivation.objects.filter(pk=drv.pk))

    assert PackageDerivation.objects.filter(derivation=drv).count() == 1
    assert Package.objects.count() == 1


def test_update_packages_overwrites_existing(
    drv: NixDerivation,
    make_package: Callable[..., Package],
) -> None:
    """
    Test with `update_packages=True`, an existing matched package has its `homepage` and `description` overwritten from the derivation's metadata.
    """
    assert drv.metadata
    pkg = make_package(drv, homepage="https://old.example.com", description="stale")

    new_homepage = drv.metadata.homepage
    new_description = drv.metadata.description

    cluster_packages(NixDerivation.objects.filter(pk=drv.pk), update_packages=True)

    pkg.refresh_from_db()
    assert pkg.homepage == new_homepage
    assert pkg.description == new_description


def test_update_packages_false_preserves_existing(
    drv: NixDerivation,
    make_package: Callable[..., Package],
) -> None:
    """
    By default, an existing matched package retains its original `homepage` and `description`.
    """
    pkg = make_package(drv, homepage="https://old.example.com", description="stale")

    cluster_packages(NixDerivation.objects.filter(pk=drv.pk))

    pkg.refresh_from_db()
    assert pkg.homepage == "https://old.example.com"
    assert pkg.description == "stale"


def test_leading_no_metadata_does_not_stall_batch(
    evaluation: NixEvaluation,
    make_drv: Callable[..., NixDerivation],
) -> None:
    """
    A leading run of metadata-less derivations must not stall the outer loop.
    """
    no_meta = [
        NixDerivation.objects.create(
            name=f"no-meta-{i}",
            metadata=None,
            parent_evaluation=evaluation,
        )
        for i in range(3)
    ]
    with_meta = make_drv(pname="real", attribute="real")

    cluster_packages(
        NixDerivation.objects.filter(
            pk__in=[*(d.pk for d in no_meta), with_meta.pk],
        ),
        batch_size=2,
    )

    assert PackageDerivation.objects.filter(derivation=with_meta).exists()


def test_no_metadata_skipped(evaluation: NixEvaluation) -> None:
    """
    Test derivations without metadata are excluded from clustering, a package
    without any metadata is not useful.
    """
    drv = NixDerivation.objects.create(
        attribute="no-meta",
        derivation_path="/nix/store/zzz-no-meta-1.0.drv",
        name="no-meta-1.0",
        metadata=None,
        system="x86_64-linux",
        parent_evaluation=evaluation,
    )

    cluster_packages(NixDerivation.objects.filter(pk=drv.pk))

    assert not PackageDerivation.objects.filter(derivation=drv).exists()
    assert Package.objects.count() == 0


@pytest.mark.parametrize(
    "old_status, new_status, package_count",
    [
        (
            NixEvaluation.EvaluationState.COMPLETED,
            NixEvaluation.EvaluationState.COMPLETED,
            0,
        ),
        (
            NixEvaluation.EvaluationState.WAITING,
            NixEvaluation.EvaluationState.IN_PROGRESS,
            0,
        ),
    ],
)
def test_listener_no_processing_state(
    db: None, old_status: str, new_status: str, package_count: int
) -> None:
    """
    Test listener exits immediately when new evaluation state is not completed.
    """
    cluster_after_evaluation(
        old=NixEvaluation(state=old_status),
        new=NixEvaluation(state=new_status),
    )
    assert Package.objects.count() == package_count


def test_listener_clusters_on_completed(
    make_channel: Callable[..., NixChannel],
    make_evaluation: Callable[..., NixEvaluation],
    make_drv: Callable[..., NixDerivation],
) -> None:
    """
    Test when an evaluation transitions to COMPLETED, the listener clusters all
    its derivations. Rolling channel pass update_packages=True.
    """
    channel = make_channel(channel_branch=settings.TRACKING_BRANCH)
    evaluation = make_evaluation(channel=channel)
    drv = make_drv(evaluation=evaluation)

    cluster_after_evaluation(
        old=NixEvaluation(state=NixEvaluation.EvaluationState.IN_PROGRESS),
        new=evaluation,
    )

    assert PackageDerivation.objects.filter(derivation=drv).exists()


def test_backfill_no_evaluations(db: None) -> None:
    """
    Test when there is no evaluation to process.
    """
    out = StringIO()
    call_command("backfill_package_clustering", stdout=out)
    assert "no completed evaluations; nothing to do.\n" == out.getvalue().lower()


def test_backfill_clusters_derivations(
    drv: NixDerivation,
) -> None:
    """
    Test command links all unmatched derivations from completed evaluations to packages.
    """
    call_command("backfill_package_clustering", stdout=StringIO())

    assert PackageDerivation.objects.filter(derivation=drv).exists()


def test_backfill_preserves_package_metadata(
    drv: NixDerivation,
    make_package: Callable[..., Package],
) -> None:
    """
    The backfill never updates existing package metadata regardless of channel type —
    that is the listener's responsibility. update_packages=False is always used.
    """
    pkg = make_package(
        drv, homepage="https://keep.example.com", description="keep this"
    )

    call_command("backfill_package_clustering", stdout=StringIO())

    pkg.refresh_from_db()
    assert pkg.homepage == "https://keep.example.com"
    assert pkg.description == "keep this"


@pytest.mark.django_db(transaction=True)
def test_concurrent_clustering_is_safe(
    evaluation: NixEvaluation,
    make_drv: Callable[..., NixDerivation],
) -> None:
    """
    The backfill command and the listener can fire concurrently over the same
    derivations without errors and without any derivation being linked twice.

    `transaction=True` is required so both threads commit real transactions
    that are visible to each other, the default test transaction wrapper
    would prevent that.
    """
    drvs = [make_drv(pname=f"pkg{i}", attribute=f"pkg{i}") for i in range(10)]
    pks = [d.pk for d in drvs]

    barrier = threading.Barrier(2)
    errors: list[Exception] = []

    def run() -> None:
        try:
            barrier.wait()  # both threads start at the same instant
            cluster_packages(
                NixDerivation.objects.filter(pk__in=pks),
                batch_size=3,
            )
        except Exception as exc:
            errors.append(exc)
        finally:
            close_old_connections()

    t1 = threading.Thread(target=run)
    t2 = threading.Thread(target=run)
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    assert not errors, f"concurrent clustering raised: {errors}"
    # Every derivation linked to exactly one package, no duplicates, no gaps.
    assert PackageDerivation.objects.count() == len(drvs)
    for drv in drvs:
        assert PackageDerivation.objects.filter(derivation=drv).count() == 1


@pytest.mark.django_db(transaction=True)
def test_clustering_waits_for_concurrent_clustering(
    evaluation: NixEvaluation,
    make_drv: Callable[..., NixDerivation],
) -> None:
    """
    Clustering does not proceed while another transaction is clustering.
    """
    drv = make_drv()
    locked = threading.Event()
    release = threading.Event()

    def hold_lock() -> None:
        try:
            with transaction.atomic():
                pglock.advisory("package-clustering", xact=True).acquire()
                locked.set()
                release.wait()
        finally:
            connection.close()

    holder = threading.Thread(target=hold_lock)
    holder.start()
    try:
        assert locked.wait(timeout=10)
        with connection.cursor() as cursor:
            cursor.execute("SET lock_timeout = '100ms'")

        try:
            with pytest.raises(OperationalError):
                cluster_packages(NixDerivation.objects.filter(pk=drv.pk))
        finally:
            with connection.cursor() as cursor:
                cursor.execute("RESET lock_timeout")
    finally:
        release.set()
        holder.join()

    assert not PackageDerivation.objects.exists()


@pytest.mark.django_db(transaction=True)
def test_clustering_skips_when_locked_and_no_wait(
    evaluation: NixEvaluation,
    make_drv: Callable[..., NixDerivation],
) -> None:
    """
    With `lock_timeout=0`, clustering returns immediately without clustering if another transaction holds the lock.
    """
    drv = make_drv()
    locked = threading.Event()
    release = threading.Event()

    def hold_lock() -> None:
        try:
            with transaction.atomic():
                pglock.advisory("package-clustering", xact=True).acquire()
                locked.set()
                release.wait()
        finally:
            connection.close()

    holder = threading.Thread(target=hold_lock)
    holder.start()
    try:
        assert locked.wait(timeout=10)
        result = cluster_packages(
            NixDerivation.objects.filter(pk=drv.pk), lock_timeout=0
        )
    finally:
        release.set()
        holder.join()

    assert result.derivations_processed == 0
    assert not PackageDerivation.objects.exists()


@pytest.mark.django_db(transaction=True)
def test_concurrent_name_homepage_creates_one_package(
    make_drv: Callable[..., NixDerivation],
) -> None:
    """
    Two threads clustering derivations with different attrpaths but the same `(pname, homepage)` must end up in one package.
    Without a uniqueness constraint, only the clustering lock prevents both from creating it.
    """
    drv_a = make_drv(pname="foo", attribute="foo", homepage="https://foo.com")
    drv_b = make_drv(pname="foo", attribute="fooAlias", homepage="https://foo.com")

    at_barrier = threading.Barrier(2)
    errors: list[Exception] = []

    def run(pk: int) -> None:
        try:
            at_barrier.wait()
            cluster_packages(NixDerivation.objects.filter(pk=pk))
        except Exception as exc:
            errors.append(exc)
        finally:
            close_old_connections()

    threads = [threading.Thread(target=run, args=(pk,)) for pk in (drv_a.pk, drv_b.pk)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors, f"concurrent clustering raised: {errors}"
    assert Package.objects.count() == 1
    pkg = Package.objects.get()
    assert PackageDerivation.objects.get(derivation=drv_a).package == pkg
    assert PackageDerivation.objects.get(derivation=drv_b).package == pkg


@pytest.mark.parametrize(
    "homepage_foo, homepage_bar",
    [
        pytest.param("https://foo.example", None, id="removed"),
        pytest.param(None, "https://bar.example", id="added"),
        pytest.param("https://foo.example", "https://bar.example", id="changed"),
    ],
)
def test_homepage_change_within_batch(
    make_drv: Callable[..., NixDerivation],
    homepage_foo: str | None,
    homepage_bar: str | None,
) -> None:
    """
    The following setup produces two distinct packages with the same name.
    If one of them gets the other one's homepage, they stay distinct:
    `(pname, homepage)` is not unique, so the update needs no workaround.
    """
    drv_old = make_drv(
        pname="foo",
        attribute="foo",
        description="Something",
        homepage=homepage_foo,
    )

    drv_new = make_drv(
        pname="foo",
        attribute="bar",
        description="Something completely different",
        homepage=homepage_bar,
    )
    drv_new.derivation_path = "custom"
    drv_new.save()

    cluster_packages(
        NixDerivation.objects.filter(pk__in=[drv_old.pk, drv_new.pk]),
        update_packages=False,
    )

    assert Package.objects.count() == 2

    # This clustering update amounts to:
    # "Package `pkgs.foo` got the homepage of `pkgs.bar`."
    drv_next = make_drv(
        pname="foo",
        attribute="foo",
        description="Something new",
        homepage=homepage_bar,
    )

    cluster_packages(
        NixDerivation.objects.filter(pk=drv_next.pk),
        update_packages=True,
    )

    assert Package.objects.count() == 2
    pkg = PackageDerivation.objects.get(derivation=drv_next).package
    assert pkg == PackageDerivation.objects.get(derivation=drv_old).package
    assert pkg.homepage == homepage_bar
    assert pkg.description == "Something new"


def test_maintainers_from_tracking_branch(
    drv: NixDerivation,
) -> None:
    """
    Clustering a derivation on the tracking branch gives its package the derivation's maintainers.
    """
    cluster_packages(NixDerivation.objects.filter(pk=drv.pk))

    package = PackageDerivation.objects.get(derivation=drv).package
    assert drv.metadata
    assert list(package.maintainers.all()) == list(drv.metadata.maintainers.all())


def test_maintainers_only_from_tracking_branch(
    make_branch: Callable[..., NixpkgsBranch],
    make_channel: Callable[..., NixChannel],
    make_evaluation: Callable[..., NixEvaluation],
    make_drv: Callable[..., NixDerivation],
    make_maintainer: Callable[..., NixMaintainer],
) -> None:
    """
    Derivations off the tracking branch leave package maintainers alone, and the tracking branch replaces them.
    """
    stable = make_evaluation(
        channel=make_channel(
            channel_branch="nixos-26.05-small",
            release_branch=make_branch(name="release-26.05"),
        )
    )
    rolling = make_evaluation(
        channel=make_channel(channel_branch=settings.TRACKING_BRANCH)
    )
    stable_maintainer = make_maintainer(github_id=1, github="stable")
    old_maintainer = make_maintainer(github_id=2, github="old")
    new_maintainer = make_maintainer(github_id=3, github="new")

    drv = make_drv(evaluation=stable, version="1.0", maintainer=stable_maintainer)
    cluster_packages(NixDerivation.objects.filter(pk=drv.pk))
    package = PackageDerivation.objects.get(derivation=drv).package
    assert list(package.maintainers.all()) == []

    drv = make_drv(evaluation=rolling, version="2.0", maintainer=old_maintainer)
    cluster_packages(NixDerivation.objects.filter(pk=drv.pk))
    assert list(package.maintainers.all()) == [old_maintainer]

    drv = make_drv(evaluation=rolling, version="3.0", maintainer=new_maintainer)
    cluster_packages(NixDerivation.objects.filter(pk=drv.pk))
    assert list(package.maintainers.all()) == [new_maintainer]

    drv = make_drv(evaluation=stable, version="4.0", maintainer=stable_maintainer)
    cluster_packages(NixDerivation.objects.filter(pk=drv.pk))
    assert list(package.maintainers.all()) == [new_maintainer]


def test_drv_path_group_joins_oldest_package(
    make_drv: Callable[..., NixDerivation],
    make_package: Callable[..., Package],
) -> None:
    """
    Test derivations sharing a drv path whose attrpaths belong to different packages join the oldest of them.
    """
    oldest = make_package(name="foo", attrpath="fooAlias")
    make_package(name="foo", attrpath="foo")
    drv1 = make_drv(attribute="foo")
    drv2 = make_drv(attribute="fooAlias")

    cluster_packages(NixDerivation.objects.filter(pk__in=[drv1.pk, drv2.pk]))

    assert PackageDerivation.objects.get(derivation=drv1).package == oldest
    assert PackageDerivation.objects.get(derivation=drv2).package == oldest


def test_unknown_attrpath_joins_oldest_package_with_key(
    make_drv: Callable[..., NixDerivation],
    make_package: Callable[..., Package],
) -> None:
    """
    Test a derivation with an unknown attrpath joins the oldest package with its key,
    even if a newer package takes that key from another derivation in the same batch.
    """
    oldest = make_package(name="foo", homepage="https://example.org", attrpath="bar")
    newer = make_package(name="baz", attrpath="fooKnown")
    known = make_drv(attribute="fooKnown", version="1.0")
    unknown = make_drv(attribute="fooNew", version="2.0")

    cluster_packages(
        NixDerivation.objects.filter(pk__in=[known.pk, unknown.pk]),
        update_packages=True,
    )

    assert PackageDerivation.objects.get(derivation=known).package == newer
    assert PackageDerivation.objects.get(derivation=unknown).package == oldest


# Manual corrections: splitting and merging packages.


@pytest.fixture
def make_clustered_package(
    make_drv: Callable[..., NixDerivation],
    make_package: Callable[..., Package],
) -> Callable[..., Package]:
    """
    Make a package with a derivation for each of these `attribute: pname` pairs, linked by clustering.
    """

    def wrapped(name: str, **attributes: str) -> Package:
        drvs = [
            make_drv(pname=pname, attribute=attribute)
            for attribute, pname in attributes.items()
        ]
        package = make_package(*drvs, name=name)
        cluster_packages(NixDerivation.objects.filter(pk__in=[drv.pk for drv in drvs]))
        return package

    return wrapped


def attrpaths(package: Package) -> set[str]:
    return set(
        PackageAttrpath.objects.filter(package=package).values_list(
            "attrpath", flat=True
        )
    )


def derivation_attributes(package: Package) -> set[str]:
    return set(
        PackageDerivation.objects.filter(package=package).values_list(
            "derivation__attribute", flat=True
        )
    )


def test_split(
    make_drv: Callable[..., NixDerivation],
    make_package: Callable[..., Package],
) -> None:
    """
    Test splitting attributes off a package moves them and their derivations to a new package,
    named after the shortest pname of the moved derivations, ties broken lexicographically,
    with the homepage and description of the derivation with that pname.
    """
    drvs = [
        make_drv(pname="foo", attribute="foo"),
        make_drv(
            pname="python3-bar",
            attribute="python3.bar",
            homepage="https://python.bar.org",
            description="Python bar",
        ),
        make_drv(
            pname="baz",
            attribute="baz",
            homepage="https://baz.org",
            description="Baz",
        ),
        make_drv(
            pname="bar",
            attribute="bar",
            homepage="https://bar.org",
            description="Bar",
        ),
    ]
    package = make_package(*drvs, name="foo")
    for drv in drvs:
        PackageDerivation.objects.create(derivation=drv, package=package)

    new = split_package(package, ["bar", "baz", "python3.bar"])

    assert attrpaths(new) == {"bar", "baz", "python3.bar"}
    assert attrpaths(package) == {"foo"}
    assert derivation_attributes(new) == {"bar", "baz", "python3.bar"}
    assert derivation_attributes(package) == {"foo"}
    assert (new.name, new.homepage, new.description) == (
        "bar",
        "https://bar.org",
        "Bar",
    )
    assert new.user_edited


@pytest.mark.parametrize(
    "split",
    [
        pytest.param([], id="none"),
        pytest.param(["foo", "bar"], id="all"),
        pytest.param(["qux"], id="foreign"),
    ],
)
def test_split_rejects_invalid_attributes(
    make_clustered_package: Callable[..., Package],
    split: list[str],
) -> None:
    """
    Test splitting requires some, but not all, of the package's own attributes.
    """
    package = make_clustered_package("foo", foo="foo", bar="bar")

    with pytest.raises(ValidationError):
        split_package(package, split)

    assert attrpaths(package) == {"foo", "bar"}


def test_split_rejects_stale_attributes(
    make_clustered_package: Callable[..., Package],
) -> None:
    """
    Test splitting off an attribute without derivations fails, since garbage collection would prune it.
    """
    package = make_clustered_package("foo", foo="foo", bar="bar")
    PackageAttrpath.objects.create(package=package, attrpath="gone")

    with pytest.raises(ValidationError):
        split_package(package, ["gone"])


def test_split_allows_leaving_only_stale_attributes(
    make_clustered_package: Callable[..., Package],
) -> None:
    """
    Test a split may leave the original package with only stale attributes.
    """
    package = make_clustered_package("foo", foo="foo")
    PackageAttrpath.objects.create(package=package, attrpath="gone")

    new = split_package(package, ["foo"])

    assert attrpaths(new) == {"foo"}
    assert attrpaths(package) == {"gone"}


def test_merge(make_clustered_package: Callable[..., Package]) -> None:
    """
    Test merging moves all attributes and derivations to the target and deletes the source.
    """
    target = make_clustered_package("foo", foo="foo", bar="bar")
    source = make_clustered_package("baz", baz="baz", qux="qux")

    merged = merge_packages(target, source)

    assert merged.pk == target.pk
    assert attrpaths(target) == {"foo", "bar", "baz", "qux"}
    assert derivation_attributes(target) == {"foo", "bar", "baz", "qux"}
    assert not Package.objects.filter(pk=source.pk).exists()
    assert merged.user_edited


@pytest.mark.parametrize(
    "target_name, source_name, expected",
    [
        pytest.param("foo-full", "foo", "foo", id="source-shorter"),
        pytest.param("foo", "foo-full", "foo", id="target-shorter"),
        pytest.param("bbb", "aaa", "aaa", id="tie"),
    ],
)
def test_merge_takes_shortest_name(
    make_clustered_package: Callable[..., Package],
    target_name: str,
    source_name: str,
    expected: str,
) -> None:
    """
    Test the merged package takes the shorter name, with the homepage of the package it came from.
    """
    target = make_clustered_package(target_name, a="a")
    source = make_clustered_package(source_name, b="b")
    named = target if target_name == expected else source

    merged = merge_packages(target, source)

    assert merged.name == expected
    assert merged.homepage == named.homepage


def test_merge_into_itself_fails(
    make_clustered_package: Callable[..., Package],
) -> None:
    package = make_clustered_package("foo", foo="foo")

    with pytest.raises(ValidationError):
        merge_packages(package, package)


def test_clustering_keeps_user_edited_package_metadata(
    make_drv: Callable[..., NixDerivation],
    make_clustered_package: Callable[..., Package],
) -> None:
    """
    Test clustering with `update_packages` doesn't overwrite a package corrected by a user.
    """
    package = make_clustered_package("foo", foo="foo", bar="bar")
    new = split_package(package, ["bar"])
    drv = make_drv(pname="b", attribute="bar", version="2.0", homepage="https://b.org")

    cluster_packages(NixDerivation.objects.filter(pk=drv.pk), update_packages=True)

    before = (new.name, new.homepage, new.description)
    new.refresh_from_db()
    assert (new.name, new.homepage, new.description) == before


@contextmanager
def held_in_other_transaction(acquire: Callable[[], object]) -> Iterator[None]:
    """
    Hold locks taken by `acquire` in another connection while the block runs.
    """
    locked = threading.Event()
    release = threading.Event()

    def hold() -> None:
        try:
            with transaction.atomic():
                acquire()
                locked.set()
                release.wait()
        finally:
            connection.close()

    holder = threading.Thread(target=hold)
    holder.start()
    try:
        assert locked.wait(timeout=10)
        yield
    finally:
        release.set()
        holder.join()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("operation", ["split", "merge"])
def test_conflict_with_clustering(
    make_clustered_package: Callable[..., Package],
    operation: str,
) -> None:
    """
    Test merging or splitting while clustering runs fails with a conflict, and changes nothing.
    """
    package = make_clustered_package("foo", foo="foo", bar="bar")
    other = make_clustered_package("baz", baz="baz")

    with held_in_other_transaction(
        lambda: pglock.advisory("package-clustering", xact=True).acquire()
    ):
        with pytest.raises(PackageCorrectionConflictError):
            if operation == "split":
                split_package(package, ["foo"])
            else:
                merge_packages(package, other)

    assert attrpaths(package) == {"foo", "bar"}
    assert attrpaths(other) == {"baz"}


@pytest.mark.django_db(transaction=True)
def test_conflict_with_garbage_collection(
    make_clustered_package: Callable[..., Package],
) -> None:
    """
    Test splitting off an attribute that another transaction, such as garbage collection, holds fails with a conflict.
    """
    package = make_clustered_package("foo", foo="foo", bar="bar")

    with held_in_other_transaction(
        lambda: list(PackageAttrpath.objects.filter(attrpath="foo").select_for_update())
    ):
        with pytest.raises(PackageCorrectionConflictError):
            split_package(package, ["foo"])

    assert attrpaths(package) == {"foo", "bar"}


def test_split_attribute_removed_by_garbage_collection(
    make_clustered_package: Callable[..., Package],
) -> None:
    """
    Test splitting off an attribute that garbage collection already removed fails.
    """
    package = make_clustered_package("foo", foo="foo", bar="bar")
    PackageAttrpath.objects.filter(attrpath="foo").delete()

    with pytest.raises(ValidationError):
        split_package(package, ["foo"])
