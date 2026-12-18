import os
import secrets
import subprocess
from collections import defaultdict
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import ParamSpec

import pytest
from allauth.socialaccount.models import SocialAccount
from allauth.socialaccount.providers.github.provider import GitHubProvider
from django.conf import settings
from django.contrib.auth.models import Group, User
from django.utils import timezone
from knox.models import AuthToken
from pytest_postgresql import factories
from pytest_postgresql.executor import PostgreSQLExecutor

from shared.cache_suggestions import cache_suggestion
from shared.fetchers import make_metrics
from shared.models.cve import (
    AffectedProduct,
    Container,
    Cpe,
    CveRecord,
    Description,
    Metric,
    Organization,
    Reference,
    Tag,
    Version,
)
from shared.models.issue import EventType, GitHubItem, NixpkgsIssue
from shared.models.linkage import (
    CVEDerivationClusterProposal,
    DerivationClusterProposalLink,
    PackageClusterProposalLink,
    ProvenanceFlags,
)
from shared.models.nix_evaluation import (
    NixChannel,
    NixDerivation,
    NixDerivationMeta,
    NixEvaluation,
    NixMaintainer,
    NixpkgsBranch,
)
from shared.models.package import Package, PackageAttrpath, PackageDerivation
from shared.notify_users import create_package_subscription_notifications
from shared.package_clustering import cluster_packages
from webview.models import SuggestionNotification as Notification

postgresql_proc = factories.postgresql_proc()

# A database with all migrations applied, made by `nix/migrated-db`.
MIGRATED_DB = os.environ.get("MIGRATED_DB")


@pytest.fixture(scope="session")
def django_db_modify_db_settings(postgresql_proc: PostgreSQLExecutor) -> None:
    settings.DATABASES["default"].update(
        HOST=postgresql_proc.host,
        PORT=postgresql_proc.port,
        USER=postgresql_proc.user,
        PASSWORD=postgresql_proc.password or "",
    )
    if MIGRATED_DB:
        # Start from a database with all migrations applied, so `migrate` only applies what it misses.
        test_settings = settings.DATABASES["default"].setdefault("TEST", {})
        test_settings["NAME"] = "test"
        env = os.environ | {
            "PGHOST": postgresql_proc.host,
            "PGPORT": str(postgresql_proc.port),
            "PGUSER": postgresql_proc.user,
            "PGPASSWORD": postgresql_proc.password or "",
        }
        createdb = Path(postgresql_proc.executable).parent / "createdb"
        subprocess.run([createdb, test_settings["NAME"]], check=True, env=env)
        subprocess.run(
            [Path(MIGRATED_DB) / "bin/restore-migrated-db", test_settings["NAME"]],
            check=True,
            env=env,
        )


@pytest.fixture(scope="session")
def django_db_keepdb(request: pytest.FixtureRequest) -> bool:
    # Keep the database restored from the dump, instead of creating a new one.
    return bool(MIGRATED_DB or request.config.getvalue("reuse_db"))


@pytest.fixture
def cvss_v3_metric() -> dict:
    return {
        "cvssV3_0": {
            "version": "3.0",
            "vectorString": "CVSS:3.0/AV:N/AC:L/PR:N/UI:N/S:U/C:H/I:H/A:H",
            "baseScore": 9.8,
            "baseSeverity": "CRITICAL",
        }
    }


@pytest.fixture
def cvss_v4_metric() -> dict:
    return {
        "cvssV4_0": {
            "version": "4.0",
            "vectorString": "CVSS:4.0/AV:N/AC:L/AT:N/PR:N/UI:N/VC:H/VI:H/VA:H/SC:N/SI:N/SA:N",
            "baseScore": 9.3,
            "baseSeverity": "CRITICAL",
        },
    }


@pytest.fixture
def make_container(
    db: None,
    cvss_v3_metric: dict,
    cvss_v4_metric: dict,
) -> Callable[..., Container]:
    def wrapped(
        cve_id: str = "CVE-2025-0001",
        title: str | None = "Dummy Title",
        description: str = "Test description",
        affected_version: str = "1.0",
        package_name: str | None = "foo",
        product: str | None = "bar",
        extra_affected: list[tuple[str, list[tuple[str, str]]]] = [],
        references: list[tuple[str, str, list[str]]] = [],
        cpes: list[str] = [],
        metrics: list[Metric] = make_metrics([cvss_v3_metric, cvss_v4_metric]),
    ) -> Container:
        org, _created = Organization.objects.get_or_create(
            uuid=1, short_name="test-org"
        )
        cve = CveRecord.objects.create(
            cve_id=cve_id,
            assigner=org,
        )
        version = Version.objects.create(
            status=Version.Status.AFFECTED, version=affected_version
        )
        affected = AffectedProduct.objects.create(
            package_name=package_name,
            product=product,
        )
        affected.versions.add(version)
        for cpe_name in cpes:
            cpe, _ = Cpe.objects.get_or_create(name=cpe_name)
            affected.cpes.add(cpe)

        # Additional products, each with its own version constraints
        extra_affected_objects = []
        for extra_name, constraints in extra_affected:
            extra = AffectedProduct.objects.create(package_name=extra_name)
            for status, constraint_version in constraints:
                extra.versions.add(
                    Version.objects.create(status=status, version=constraint_version)
                )
            extra_affected_objects.append(extra)

        container = cve.container.create(provider=org, title=title)
        refs = []
        for text, link, tags in references:
            tag_objs: dict[str, Tag] = {}
            for tag in tags:
                tag_objs[tag], _ = Tag.objects.get_or_create(value=tag)
            ref = Reference.objects.create(
                url=link,
                name=text,
            )
            ref.tags.set(tag_objs.values())
            refs.append(ref)
        container.references.set(refs)
        container.affected.add(affected)
        for extra in extra_affected_objects:
            container.affected.add(extra)
        if description is not None:
            desc = Description.objects.create(value=description)
            container.descriptions.add(desc)
        container.metrics.set(metrics)

        return container

    return wrapped


@pytest.fixture
def cve(make_container: Callable[..., Container]) -> Container:
    return make_container()


@pytest.fixture
def make_branch(db: None) -> Callable[..., NixpkgsBranch]:
    def wrapped(name: str = "master") -> NixpkgsBranch:
        branch, _ = NixpkgsBranch.objects.get_or_create(
            name=name,
            defaults={"head_sha1_commit": secrets.token_hex(20)},
        )
        return branch

    return wrapped


@pytest.fixture
def branch(make_branch: Callable[..., NixpkgsBranch]) -> NixpkgsBranch:
    return make_branch()


@pytest.fixture
def make_channel(
    db: None,
    branch: NixpkgsBranch,
) -> Callable[..., NixChannel]:
    # FIXME(@fricklerhandwerk): This will fall apart when we obtain the channel structure dynamically [ref:channel-structure]
    def wrapped(
        channel_branch: str = settings.TRACKING_BRANCH,
        release_branch: NixpkgsBranch = branch,
        state: NixChannel.ChannelState = NixChannel.ChannelState.UNSTABLE,
        variant: NixChannel.Variant | None = NixChannel.Variant.SMALL,
    ) -> NixChannel:
        channel, _ = NixChannel.objects.get_or_create(
            channel_branch=channel_branch,
            defaults=dict(
                head_sha1_commit=secrets.token_hex(20),
                state=state,
                variant=variant,
                release_branch=release_branch,
            ),
        )
        return channel

    return wrapped


@pytest.fixture
def channel(
    make_channel: Callable[..., NixChannel],
) -> NixChannel:
    return make_channel()


@pytest.fixture
def make_evaluation(
    channel: NixChannel,
) -> Callable[..., NixEvaluation]:
    def wrapped(
        channel: NixChannel = channel,
        state: NixEvaluation.EvaluationState = NixEvaluation.EvaluationState.COMPLETED,
        age: timedelta = timedelta(0),
        commit_sha1: str | None = None,
    ) -> NixEvaluation:
        evaluation = NixEvaluation.objects.create(
            commit_sha1=commit_sha1
            if commit_sha1 is not None
            else secrets.token_hex(20),
            state=state,
        )
        evaluation.on_branches.add(channel.release_branch)

        if age > timedelta(0):
            NixEvaluation.objects.filter(pk=evaluation.pk).update(
                created_at=timezone.now() - age,
                updated_at=timezone.now() - age,
            )
            evaluation.refresh_from_db()

        return evaluation

    return wrapped


@pytest.fixture
def evaluation(make_evaluation: Callable[..., NixEvaluation]) -> NixEvaluation:
    return make_evaluation()


@pytest.fixture
def make_maintainer(db: None) -> Callable[..., NixMaintainer]:
    def wrapped(
        github_id: int = 321,
        github: str = "maintainer",
        name: str = "Test User",
        email: str = "test@example.com",
    ) -> NixMaintainer:
        maintainer, _ = NixMaintainer.objects.get_or_create(
            github_id=github_id,
            github=github,
            name=name,
            email=name,
        )
        return maintainer

    return wrapped


@pytest.fixture
def make_maintainer_from_user(
    make_maintainer: Callable[..., NixMaintainer],
    user: User,
) -> Callable[..., NixMaintainer]:
    def wrapped(user: User = user) -> NixMaintainer:
        social, _ = SocialAccount.objects.get_or_create(user=user)
        return make_maintainer(github_id=int(social.uid), github=user.username)

    return wrapped


@pytest.fixture
def maintainer(make_maintainer: Callable[..., NixMaintainer]) -> NixMaintainer:
    return make_maintainer()


@pytest.fixture
def make_drv(
    maintainer: NixMaintainer,
    evaluation: NixEvaluation,
) -> Callable[..., NixDerivation]:
    def wrapped(
        # Like `pname` in `mkDerivation`
        pname: str = "foo",
        version: str = "1.0",
        system: str = "x86_64-linux",
        attribute: str | None = None,
        homepage: str = "https://example.org",
        description: str = "Dummy derivation",
        evaluation: NixEvaluation = evaluation,
        maintainer: NixMaintainer = maintainer,
        known_vulnerabilities: list[str] | None = None,
        cpe_vendor: str | None = None,
        cpe_product: str | None = None,
        position: str | None = None,
    ) -> NixDerivation:
        meta = NixDerivationMeta.objects.create(
            description=description,
            homepage=homepage,
            insecure=False,
            available=True,
            broken=False,
            unfree=False,
            unsupported=False,
            known_vulnerabilities=known_vulnerabilities or [],
            cpe_vendor=cpe_vendor,
            cpe_product=cpe_product,
            position=position,
        )
        meta.maintainers.add(maintainer)

        if attribute is None:
            attribute = pname

        return NixDerivation.objects.create(
            attribute=attribute,
            derivation_path=f"/nix/store/<hash>-{pname}-{version}.drv",
            name=f"{pname}-{version}",
            metadata=meta,
            system=system,
            parent_evaluation=evaluation,
        )

    return wrapped


@pytest.fixture
def drv(
    make_drv: Callable[..., NixDerivation],
) -> NixDerivation:
    return make_drv()


@pytest.fixture
def make_package(db: None) -> Callable[..., Package]:
    def wrapped(
        *drvs: NixDerivation,
        name: str | None = None,
        homepage: str | None = None,
        description: str | None = "My package",
        attrpath: str | None = None,
    ) -> Package:
        if name is None:
            assert len(drvs) == 1, "name is ambiguous for multiple derivations"
            name = drvs[0].pname
        if not homepage:
            homepage = f"https://example.com/{name}"
        pkg = Package.objects.create(
            name=name,
            homepage=homepage,
            description=description,
        )
        for path in {attrpath} if attrpath else {drv.attribute for drv in drvs}:
            PackageAttrpath.objects.create(package=pkg, attrpath=path)
        return pkg

    return wrapped


@pytest.fixture
def package(
    make_package: Callable[..., NixDerivation],
    drv: NixDerivation,
) -> NixDerivation:
    return make_package(drv)


@pytest.fixture
def make_suggestion(
    cve: Container,
    request: pytest.FixtureRequest,
) -> Callable[..., CVEDerivationClusterProposal]:
    def wrapped(
        # FIXME(@fricklerhandwerk): This should be a whole CVE
        container: Container = cve,
        drvs: dict[NixDerivation, ProvenanceFlags] | None = None,
        status: CVEDerivationClusterProposal.Status = CVEDerivationClusterProposal.Status.PENDING,
        comment: str | None = None,
        rejection_reason: CVEDerivationClusterProposal.RejectionReason | None = None,
        in_issue_draft: bool = False,
        age: timedelta = timedelta(0),
        algorithm_version: int | None = None,
        packages: dict[NixDerivation, Package] = {},
        too_many_matches_count: int | None = None,
        too_many_matches_limit: int | None = None,
    ) -> CVEDerivationClusterProposal:
        if drvs is None:
            # Only create the default derivation when it's used.
            # Otherwise it can end up as a second derivation of an attribute the test makes itself, which no evaluation has.
            drvs = {request.getfixturevalue("drv"): ProvenanceFlags.PACKAGE_NAME_MATCH}
        suggestion = CVEDerivationClusterProposal.objects.create(
            status=status,
            rejection_reason=rejection_reason,
            too_many_matches_count=too_many_matches_count,
            too_many_matches_limit=too_many_matches_limit,
            in_issue_draft=in_issue_draft,
            cve=container.cve,
            comment=comment,
            algorithm_version=algorithm_version
            if algorithm_version is not None
            else CVEDerivationClusterProposal.CURRENT_ALGORITHM_VERSION,
        )

        if age > timedelta(0):
            CVEDerivationClusterProposal.objects.filter(pk=suggestion.pk).update(
                created_at=timezone.now() - age
            )
            suggestion.refresh_from_db()

        for drv, provenance in drvs.items():
            DerivationClusterProposalLink.objects.create(
                proposal=suggestion,
                derivation=drv,
                provenance_flags=provenance,
            )

        package_flags: dict[Package, int] = defaultdict(int)
        for drv, package in packages.items():
            PackageDerivation.objects.create(derivation=drv, package=package)
            package_flags[package] |= drvs[drv]
        PackageClusterProposalLink.objects.bulk_create(
            PackageClusterProposalLink(
                proposal=suggestion,
                package=package,
                provenance_flags=ProvenanceFlags(flags),
            )
            for package, flags in package_flags.items()
        )
        cluster_packages(NixDerivation.objects.filter(pk__in=[drv.pk for drv in drvs]))

        return suggestion

    return wrapped


P = ParamSpec("P")


@pytest.fixture
def make_cached_suggestion(  # noqa: UP047
    make_suggestion: Callable[P, CVEDerivationClusterProposal],
) -> Callable[P, CVEDerivationClusterProposal]:
    def wrapped(*args: P.args, **kwargs: P.kwargs) -> CVEDerivationClusterProposal:
        suggestion = make_suggestion(*args, **kwargs)
        cache_suggestion(suggestion)
        return suggestion

    return wrapped


@pytest.fixture
def suggestion(
    make_suggestion: Callable[..., CVEDerivationClusterProposal],
) -> CVEDerivationClusterProposal:
    return make_suggestion()


@pytest.fixture
def cached_suggestion(
    suggestion: CVEDerivationClusterProposal,
) -> CVEDerivationClusterProposal:
    cache_suggestion(suggestion)

    return suggestion


@pytest.fixture
def make_issue(
    cve: Container,
    make_cached_suggestion: Callable[..., CVEDerivationClusterProposal],
) -> Callable[..., NixpkgsIssue]:
    def wrapped(container: Container = cve) -> NixpkgsIssue:
        suggestion = make_cached_suggestion(
            container=container,
            status=CVEDerivationClusterProposal.Status.PUBLISHED,
        )
        title = suggestion.cached.payload.get("title") or suggestion.cached.payload.get(
            "description", "Issue title"
        )
        return NixpkgsIssue.create_nixpkgs_issue([suggestion], title)

    return wrapped


@pytest.fixture
def issue(make_issue: Callable[..., NixpkgsIssue]) -> NixpkgsIssue:
    return make_issue()


@pytest.fixture
def make_github_item(db: None) -> Callable[..., GitHubItem]:
    def wrapped(
        number: int,
        kind: GitHubItem.Kind,
        *events: EventType,
    ) -> GitHubItem:
        item = GitHubItem.objects.create(
            owner="NixOS",
            repository="nixpkgs",
            number=number,
            kind=kind,
        )
        now = timezone.now()
        for age, event_type in enumerate(reversed(events)):
            item.events.create(
                event_type=event_type,
                occurred_at=now - timedelta(days=age),
            )
        return item

    return wrapped


@pytest.fixture
def make_user(
    django_user_model: type[User],
) -> Callable[..., User]:
    def wrapped(
        is_staff: bool = False,
        is_committer: bool = False,
        can_access_matching_training_data: bool = False,
        username: str = "testuser",
        provider: str = GitHubProvider.id,
        uid: str = "123",
    ) -> User:
        user = django_user_model.objects.create_user(
            username=username,
        )
        if is_staff:
            group, _ = Group.objects.get_or_create(name=settings.DB_SECURITY_TEAM)
            user.groups.add(group)
        if is_committer:
            group, _ = Group.objects.get_or_create(name=settings.DB_COMMITTERS_TEAM)
            user.groups.add(group)
        if can_access_matching_training_data:
            group, _ = Group.objects.get_or_create(
                name=settings.DB_MATCHING_TRAINING_DATA_GROUP
            )
            user.groups.add(group)

        SocialAccount.objects.get_or_create(
            user=user,
            provider=provider,
            uid=uid,
            extra_data={"login": user.username},
        )
        return user

    return wrapped


@pytest.fixture
def user(make_user: Callable[..., User]) -> User:
    return make_user()


@pytest.fixture
def committer(make_user: Callable[..., User]) -> User:
    return make_user(username="committer", is_committer=True, uid="456")


@pytest.fixture
def staff(make_user: Callable[..., User]) -> User:
    return make_user(username="staff", is_staff=True, uid="789")


@pytest.fixture
def matching_training_user(make_user: Callable[..., User]) -> User:
    return make_user(
        username="matching-training",
        can_access_matching_training_data=True,
        uid="1011",
    )


@pytest.fixture
def make_maintainer_notification(
    make_cached_suggestion: Callable[..., CVEDerivationClusterProposal],
    make_maintainer_from_user: Callable[..., NixMaintainer],
    make_drv: Callable[..., NixDerivation],
) -> Callable[..., list[Notification]]:
    def wrapped(
        user: User,
    ) -> list[Notification]:
        maintainer = make_maintainer_from_user(user)
        drv = make_drv(maintainer=maintainer)
        suggestion = make_cached_suggestion(
            drvs={drv: ProvenanceFlags.PACKAGE_NAME_MATCH}
        )
        return create_package_subscription_notifications(suggestion)

    return wrapped


@pytest.fixture
def make_package_notification(
    make_cached_suggestion: Callable[..., CVEDerivationClusterProposal],
    make_maintainer_from_user: Callable[..., NixMaintainer],
    make_drv: Callable[..., NixDerivation],
) -> Callable[..., list[Notification]]:
    def wrapped(
        drv: NixDerivation,
    ) -> list[Notification]:
        suggestion = make_cached_suggestion(
            drvs={drv: ProvenanceFlags.PACKAGE_NAME_MATCH}
        )
        return create_package_subscription_notifications(suggestion)

    return wrapped


@pytest.fixture
def make_token(db: None) -> Callable[..., tuple[AuthToken, str]]:
    def wrapped(user: User) -> tuple[AuthToken, str]:
        return AuthToken.objects.create(  # type: ignore[return-value]
            user=user, expiry=settings.REST_KNOX["TOKEN_TTL"]
        )

    return wrapped
