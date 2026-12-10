from collections.abc import Callable
from datetime import timedelta
from unittest import mock

import pytest
from django.conf import settings
from django.test import override_settings

from shared.cache_suggestions import cache_suggestion
from shared.listeners.automatic_linkage import (
    build_new_links,
    refresh_suggestion_derivation_links,
)
from shared.logs.events import RawRematchEvent
from shared.logs.fetchers import fetch_suggestion_events
from shared.models.cve import Container, Tag
from shared.models.linkage import (
    CVEDerivationClusterProposal,
    DerivationClusterProposalLink,
    PackageClusterProposalLink,
    ProvenanceFlags,
)
from shared.models.nix_evaluation import (
    NixChannel,
    NixDerivation,
    NixEvaluation,
    NixpkgsBranch,
)
from shared.models.package import Package, PackageDerivation
from shared.package_clustering import cluster_packages


def test_link_only_latest_eval(
    make_container: Callable[..., Container],
    make_channel: Callable[..., NixChannel],
    make_evaluation: Callable[..., NixEvaluation],
    make_drv: Callable[..., NixDerivation],
) -> None:
    """
    Check that only derivations from the latest complete evaluation of each channel are matched.
    """

    channels = [
        make_channel(
            channel_branch="nixos-26.05", state=NixChannel.ChannelState.STABLE
        ),
        make_channel(
            channel_branch="nixos-unstable", state=NixChannel.ChannelState.UNSTABLE
        ),
    ]

    evaluations = []
    # We don't really need to test for `WAITING` since we don't expect derivations to exist for such an evaluation that hasn't started yet.
    # But for simplicity we simply iterate over all states.
    for state in NixEvaluation.EvaluationState.values:
        for channel in channels:
            evaluations.extend(
                [
                    make_evaluation(
                        channel=channel, state=state, age=timedelta(days=0)
                    ),
                    make_evaluation(
                        channel=channel, state=state, age=timedelta(days=1)
                    ),
                ]
            )

    for i, ev in enumerate(evaluations):
        make_drv(evaluation=ev, pname="foobar", version=f"1.{i}")

    container = make_container(package_name="foo", affected_version="<3.2")
    assert build_new_links(container)
    suggestion = CVEDerivationClusterProposal.objects.first()
    assert suggestion
    states = suggestion.derivations.values_list("parent_evaluation__state", flat=True)
    assert set(states) == {NixEvaluation.EvaluationState.COMPLETED}
    assert suggestion.derivations.count() == 1
    assert suggestion.derivations.count() < len(evaluations)

    # Check the whole data pipeline by also caching the suggestion
    cache_suggestion(suggestion)


def test_eol_channel_produces_no_matches(
    make_container: Callable[..., Container],
    make_branch: Callable[..., NixpkgsBranch],
    make_channel: Callable[..., NixChannel],
    make_evaluation: Callable[..., NixEvaluation],
    make_drv: Callable[..., NixDerivation],
) -> None:
    """
    Derivations on unmaintained channels must not produce matches.
    """
    assert NixChannel.ChannelState.END_OF_LIFE not in NixChannel.TRACKED_STATES
    eol_channel = make_channel(
        channel_branch="nixos-24.05",
        release_branch=make_branch("release-24.05"),
        state=NixChannel.ChannelState.END_OF_LIFE,
    )
    eol_eval = make_evaluation(channel=eol_channel)
    make_drv(pname="foo", evaluation=eol_eval)

    container = make_container(package_name="foo")
    assert build_new_links(container) is True
    proposal = CVEDerivationClusterProposal.objects.get(cve=container.cve)
    assert proposal.status == CVEDerivationClusterProposal.Status.REJECTED
    assert (
        proposal.rejection_reason
        == CVEDerivationClusterProposal.RejectionReason.NO_MATCHES
    )
    assert proposal.derivations.count() == 0


def test_link_latest_eval_by_creation_not_completion(
    make_container: Callable[..., Container],
    make_evaluation: Callable[..., NixEvaluation],
    make_drv: Callable[..., NixDerivation],
) -> None:
    """
    Check that an evaluation of an older commit isn't matched when it finishes after a newer one.
    """
    older = make_evaluation(
        state=NixEvaluation.EvaluationState.IN_PROGRESS, age=timedelta(days=1)
    )
    make_drv(evaluation=older, pname="foobar", version="1.0")
    newer = make_evaluation()
    make_drv(evaluation=newer, pname="foobar", version="2.0")
    older.state = NixEvaluation.EvaluationState.COMPLETED
    older.save()

    assert build_new_links(make_container(package_name="foo"))
    suggestion = CVEDerivationClusterProposal.objects.get()
    assert list(suggestion.derivations.values_list("name", flat=True)) == ["foobar-2.0"]


def test_evaluation_latest_only_on_untracked_branch_produces_no_matches(
    make_container: Callable[..., Container],
    make_branch: Callable[..., NixpkgsBranch],
    make_channel: Callable[..., NixChannel],
    make_evaluation: Callable[..., NixEvaluation],
    make_drv: Callable[..., NixDerivation],
) -> None:
    """
    An evaluation shared by a tracked and an untracked branch must not count as latest just because it is the newest on the untracked one.
    """
    tracked_channel = make_channel()
    untracked_channel = make_channel(
        channel_branch="nixos-24.05-small",
        release_branch=make_branch("release-24.05"),
        state=NixChannel.ChannelState.END_OF_LIFE,
    )
    shared = make_evaluation(channel=tracked_channel, age=timedelta(days=2))
    shared.on_branches.add(untracked_channel.release_branch)
    newer = make_evaluation(channel=tracked_channel, age=timedelta(days=0))
    make_drv(pname="foo", evaluation=shared)
    make_drv(pname="foo", evaluation=newer)

    container = make_container(package_name="foo")
    assert build_new_links(container) is True
    proposal = CVEDerivationClusterProposal.objects.get(cve=container.cve)
    assert set(proposal.derivations.values_list("parent_evaluation", flat=True)) == {
        newer.pk
    }


@pytest.mark.parametrize(
    "package_name,product,drv_pname,expected_flags",
    [
        ("foo", None, "foo", ProvenanceFlags.PACKAGE_NAME_MATCH),
        ("foo", None, "bar", None),
        (None, "bar", "bar", ProvenanceFlags.PRODUCT_MATCH),
        (None, "bar", "foo", None),
        ("foo", "bar", "foo", ProvenanceFlags.PACKAGE_NAME_MATCH),
        ("foo", "bar", "bar", ProvenanceFlags.PRODUCT_MATCH),
        ("foo", "bar", "baz", None),
        (
            "foo",
            "foo",
            "foo",
            ProvenanceFlags.PACKAGE_NAME_MATCH | ProvenanceFlags.PRODUCT_MATCH,
        ),
        # This does not seem happen in practice though
        (None, None, "foo", None),
    ],
)
def test_link_product_or_package_name(
    make_container: Callable[..., Container],
    make_drv: Callable[..., NixDerivation],
    package_name: str | None,
    product: str | None,
    drv_pname: str,
    expected_flags: ProvenanceFlags,
) -> None:
    container = make_container(package_name=package_name, product=product)
    drv = make_drv(pname=drv_pname)

    match = build_new_links(container)
    assert match
    if expected_flags:
        link = DerivationClusterProposalLink.objects.get(derivation=drv)
        assert link.provenance_flags == expected_flags
        assert link.proposal.status == CVEDerivationClusterProposal.Status.PENDING
        # Check the whole data pipeline by also caching the suggestion
        cache_suggestion(link.proposal)
    else:
        proposal = CVEDerivationClusterProposal.objects.get(cve=container.cve)
        assert proposal.status == CVEDerivationClusterProposal.Status.REJECTED
        assert (
            proposal.rejection_reason
            == CVEDerivationClusterProposal.RejectionReason.NO_MATCHES
        )


def test_exclusively_hosted_service_creates_rejected_proposal(
    make_container: Callable[..., Container],
) -> None:
    """Containers tagged exclusively-hosted-service must be stored but immediately rejected."""
    container = make_container()
    tag, _ = Tag.objects.get_or_create(value="exclusively-hosted-service")
    container.tags.add(tag)

    result = build_new_links(container)

    assert result is True
    proposal = CVEDerivationClusterProposal.objects.get(cve=container.cve)
    assert proposal.status == CVEDerivationClusterProposal.Status.REJECTED
    assert (
        proposal.rejection_reason
        == CVEDerivationClusterProposal.RejectionReason.EXCLUSIVELY_HOSTED_SERVICE
    )
    assert proposal.derivations.count() == 0


@override_settings(MAX_MATCHES=1)
def test_too_many_matches_creates_untriaged_proposal(
    make_container: Callable[..., Container],
    make_drv: Callable[..., NixDerivation],
) -> None:
    container = make_container(package_name="foo", product="foo")
    make_drv(pname="foo", attribute="foo1")
    make_drv(pname="foo", attribute="foo2")

    assert build_new_links(container) is True
    proposal = CVEDerivationClusterProposal.objects.get(cve=container.cve)
    assert proposal.status == CVEDerivationClusterProposal.Status.PENDING
    assert proposal.rejection_reason is None
    assert proposal.derivations.count() == 0
    assert proposal.too_many_matches
    assert proposal.too_many_matches_count == 2
    assert proposal.too_many_matches_limit == 1


def test_hardware_cpe_produces_no_match(
    make_container: Callable[..., Container],
    make_drv: Callable[..., NixDerivation],
) -> None:
    container = make_container(
        package_name="some_router",
        product="some_router",
        cpes=["cpe:2.3:h:cisco:some_router:1.0:*:*:*:*:*:*:*"],
    )
    make_drv(pname="some_router")

    assert build_new_links(container) is True
    proposal = CVEDerivationClusterProposal.objects.get(cve=container.cve)
    assert proposal.status == CVEDerivationClusterProposal.Status.REJECTED
    assert (
        proposal.rejection_reason
        == CVEDerivationClusterProposal.RejectionReason.HARDWARE_ONLY_CPE
    )
    assert proposal.derivations.count() == 0


def test_application_cpe_produces_match(
    make_container: Callable[..., Container],
    make_drv: Callable[..., NixDerivation],
) -> None:
    container = make_container(
        package_name="myapp",
        product="myapp",
        cpes=["cpe:2.3:a:vendor:myapp:1.0:*:*:*:*:*:*:*"],
    )
    make_drv(pname="myapp")

    assert build_new_links(container)


def test_mixed_cpe_parts_skips_hardware_only_affected_products(
    make_container: Callable[..., Container],
    make_drv: Callable[..., NixDerivation],
) -> None:
    # hardware-only affected product — should be skipped
    hw_container = make_container(
        cve_id="CVE-2025-0002",
        package_name="some_router",
        product="some_router",
        cpes=["cpe:2.3:h:cisco:some_router:1.0:*:*:*:*:*:*:*"],
    )
    # application affected product on a separate CVE — should match
    app_container = make_container(
        cve_id="CVE-2025-0003",
        package_name="myapp",
        product="myapp",
        cpes=["cpe:2.3:a:vendor:myapp:1.0:*:*:*:*:*:*:*"],
    )
    make_drv(pname="some_router", version="1.0")
    make_drv(pname="myapp", version="1.0", attribute="myapp")

    build_new_links(hw_container)
    assert not CVEDerivationClusterProposal.objects.get(
        cve=hw_container.cve
    ).derivations.exists()
    assert build_new_links(app_container)
    suggestion = CVEDerivationClusterProposal.objects.get(cve=app_container.cve)
    assert suggestion.derivations.filter(name__startswith="myapp").exists()
    assert not suggestion.derivations.filter(name__startswith="some_router").exists()


def test_cpe_vendor_product_match_without_name_overlap(
    make_container: Callable[..., Container],
    make_drv: Callable[..., NixDerivation],
) -> None:
    """CPE vendor/product matching works when derivation name does not substring-match."""
    container = make_container(
        package_name="unrelated-cve-name",
        product="also-unrelated",
        cpes=["cpe:2.3:a:gnu:hello:2.12:*:*:*:*:*:*:*"],
    )
    drv = make_drv(
        pname="hello-nix",
        attribute="hello",
        cpe_vendor="gnu",
        cpe_product="hello",
    )

    assert build_new_links(container)
    link = DerivationClusterProposalLink.objects.get(derivation=drv)
    assert link.provenance_flags == ProvenanceFlags.CPE_MATCH
    assert link.proposal.status == CVEDerivationClusterProposal.Status.PENDING


def test_cpe_matches_all_pairs_from_multiple_cpes(
    make_container: Callable[..., Container],
    make_drv: Callable[..., NixDerivation],
) -> None:
    """Each CPE contributes its own (vendor, product) pair — not a cross product."""
    container = make_container(
        package_name="unrelated",
        product="unrelated",
        cpes=[
            "cpe:2.3:a:gnu:hello:2.12:*:*:*:*:*:*:*",
            "cpe:2.3:a:openssl:openssl:3.0.0:*:*:*:*:*:*:*",
        ],
    )
    hello = make_drv(
        pname="hello-nix",
        attribute="hello",
        cpe_vendor="gnu",
        cpe_product="hello",
    )
    openssl = make_drv(
        pname="openssl-nix",
        attribute="openssl",
        cpe_vendor="openssl",
        cpe_product="openssl",
    )
    # Would match a bogus cross-product (gnu, openssl) if we merged lists independently.
    make_drv(
        pname="cross-product-trap",
        attribute="cross_product_trap",
        cpe_vendor="gnu",
        cpe_product="openssl",
    )

    assert build_new_links(container)
    proposal = CVEDerivationClusterProposal.objects.get(cve=container.cve)
    matched = set(proposal.derivations.values_list("attribute", flat=True))
    assert matched == {hello.attribute, openssl.attribute}


def test_cpe_match_rejects_wrong_vendor(
    make_container: Callable[..., Container],
    make_drv: Callable[..., NixDerivation],
) -> None:
    container = make_container(
        package_name="unrelated",
        product="unrelated",
        cpes=["cpe:2.3:a:gnu:hello:2.12:*:*:*:*:*:*:*"],
    )
    make_drv(
        pname="hello-nix",
        attribute="hello",
        cpe_vendor="wrong_vendor",
        cpe_product="hello",
    )

    assert build_new_links(container)
    proposal = CVEDerivationClusterProposal.objects.get(cve=container.cve)
    assert proposal.status == CVEDerivationClusterProposal.Status.REJECTED
    assert (
        proposal.rejection_reason
        == CVEDerivationClusterProposal.RejectionReason.NO_MATCHES
    )


def test_cpe_match_combines_with_package_name_match(
    make_container: Callable[..., Container],
    make_drv: Callable[..., NixDerivation],
) -> None:
    container = make_container(
        package_name="hello",
        product="other",
        cpes=["cpe:2.3:a:gnu:hello:2.12:*:*:*:*:*:*:*"],
    )
    drv = make_drv(
        pname="hello",
        attribute="hello",
        cpe_vendor="gnu",
        cpe_product="hello",
    )

    assert build_new_links(container)
    link = DerivationClusterProposalLink.objects.get(derivation=drv)
    assert link.provenance_flags == (
        ProvenanceFlags.PACKAGE_NAME_MATCH | ProvenanceFlags.CPE_MATCH
    )


@pytest.mark.parametrize(
    ("package_name", "drv_pname", "matches"),
    [
        ("Foo_Bar", "foo_bar", True),
        ("foo_bar", "FOO_BAR", True),
        ("foo_bar", "fooxbar", False),
        ("foo%bar", "foo-anything-bar", False),
        ("foo%bar", "foo%bar", True),
    ],
)
def test_name_match_is_case_insensitive_and_literal(
    make_container: Callable[..., Container],
    make_drv: Callable[..., NixDerivation],
    package_name: str,
    drv_pname: str,
    matches: bool,
) -> None:
    container = make_container(package_name=package_name, product=None)
    drv = make_drv(pname=drv_pname)

    assert build_new_links(container)
    assert (
        DerivationClusterProposalLink.objects.filter(derivation=drv).exists() == matches
    )


@pytest.mark.parametrize(
    ("field", "term", "drv_pname", "matches"),
    [
        ("package_name", "go", "gomod", True),
        ("package_name", "go", "mongodb", False),
        ("package_name", "openssl", "openssl-legacy", True),
        ("package_name", "curl", "libcurl", True),
        ("product", "go", "gomod", True),
        ("product", "go", "mongodb", False),
    ],
)
def test_name_match_needs_word_similarity(
    make_container: Callable[..., Container],
    make_drv: Callable[..., NixDerivation],
    field: str,
    term: str,
    drv_pname: str,
    matches: bool,
) -> None:
    container = make_container(**{"package_name": None, "product": None, field: term})
    drv = make_drv(pname=drv_pname)

    assert build_new_links(container)
    assert (
        DerivationClusterProposalLink.objects.filter(derivation=drv).exists() == matches
    )


def test_cpe_match_is_case_insensitive(
    make_container: Callable[..., Container],
    make_drv: Callable[..., NixDerivation],
) -> None:
    container = make_container(
        package_name="unrelated-cve-name",
        product=None,
        cpes=["cpe:2.3:a:GNU:Hello:2.12:*:*:*:*:*:*:*"],
    )
    drv = make_drv(
        pname="hello-nix",
        attribute="hello",
        cpe_vendor="gnu",
        cpe_product="HELLO",
    )

    assert build_new_links(container)
    link = DerivationClusterProposalLink.objects.get(derivation=drv)
    assert link.provenance_flags == ProvenanceFlags.CPE_MATCH


def test_derivation_without_metadata_is_never_matched(
    make_container: Callable[..., Container],
    make_drv: Callable[..., NixDerivation],
) -> None:
    container = make_container(package_name="foo", product=None)
    drv = make_drv(pname="foo")
    NixDerivation.objects.filter(pk=drv.pk).update(metadata=None)

    assert build_new_links(container)
    assert not DerivationClusterProposalLink.objects.filter(derivation=drv).exists()


def test_cpe_match_without_package_name_or_product(
    make_container: Callable[..., Container],
    make_drv: Callable[..., NixDerivation],
) -> None:
    container = make_container(
        package_name=None,
        product=None,
        cpes=["cpe:2.3:a:gnu:hello:2.12:*:*:*:*:*:*:*"],
    )
    drv = make_drv(
        pname="hello-nix",
        attribute="hello",
        cpe_vendor="gnu",
        cpe_product="hello",
    )
    unrelated = make_drv(
        pname="other",
        attribute="other",
        cpe_vendor="acme",
        cpe_product="other",
    )

    assert build_new_links(container)
    link = DerivationClusterProposalLink.objects.get(derivation=drv)
    assert link.provenance_flags == ProvenanceFlags.CPE_MATCH
    assert not DerivationClusterProposalLink.objects.filter(
        derivation=unrelated
    ).exists()


def test_ignore_tests(
    cve: Container,
    make_drv: Callable[..., NixDerivation],
) -> None:
    drv1 = make_drv(attribute="foo")
    drv2 = make_drv(attribute="tests.foo")

    assert build_new_links(cve)

    suggestion = CVEDerivationClusterProposal.objects.get(cve=cve.cve)
    assert suggestion.derivations.filter(attribute=drv1.attribute).exists()
    assert not suggestion.derivations.filter(attribute=drv2.attribute).exists()


def test_skip_known_vulnerability(
    cve: Container, make_drv: Callable[..., NixDerivation]
) -> None:
    drv1 = make_drv(pname="foo")
    drv2 = make_drv(pname="bar", known_vulnerabilities=[cve.cve.cve_id])

    assert build_new_links(cve)

    proposal = CVEDerivationClusterProposal.objects.get(cve=cve.cve)

    assert proposal.status == CVEDerivationClusterProposal.Status.REJECTED
    assert (
        proposal.rejection_reason
        == CVEDerivationClusterProposal.RejectionReason.KNOWN_VULNERABILITY
    )
    assert not proposal.derivations.filter(attribute=drv1.attribute).exists()
    assert proposal.derivations.filter(attribute=drv2.attribute).exists()


def test_refresh_links_replaced_with_latest_evaluation(
    cve: Container,
    make_evaluation: Callable[..., NixEvaluation],
    make_drv: Callable[..., NixDerivation],
    make_suggestion: Callable[..., CVEDerivationClusterProposal],
) -> None:
    """
    Links are replaced with derivations from the latest evaluation,
    using the same name-based matching as the initial linkage algorithm.
    """
    old_eval = make_evaluation()
    new_eval = make_evaluation()

    old_drv = make_drv(pname="foo", evaluation=old_eval)
    new_drv = make_drv(pname="foo", evaluation=new_eval, attribute=old_drv.attribute)

    suggestion = make_suggestion(
        container=cve, drvs={old_drv: ProvenanceFlags.PACKAGE_NAME_MATCH}
    )

    refresh_suggestion_derivation_links(suggestion)

    suggestion.refresh_from_db()
    assert (
        suggestion.algorithm_version
        == CVEDerivationClusterProposal.CURRENT_ALGORITHM_VERSION
    )
    links = DerivationClusterProposalLink.objects.filter(proposal=suggestion)
    assert links.count() == 1
    link = links.get()
    assert link.derivation == new_drv
    assert link.provenance_flags == ProvenanceFlags.PACKAGE_NAME_MATCH


def test_refresh_suggestion_rejected_when_package_gone(
    cve: Container,
    make_evaluation: Callable[..., NixEvaluation],
    drv: NixDerivation,
    make_suggestion: Callable[..., CVEDerivationClusterProposal],
) -> None:
    """
    When a package no longer appears in the latest evaluation the suggestion is
    rejected with NO_MATCHES and its links are cleared.
    """
    suggestion = make_suggestion(
        container=cve, drvs={drv: ProvenanceFlags.PACKAGE_NAME_MATCH}
    )

    make_evaluation()

    refresh_suggestion_derivation_links(suggestion)

    suggestion.refresh_from_db()
    assert suggestion.status == CVEDerivationClusterProposal.Status.REJECTED
    assert (
        suggestion.rejection_reason
        == CVEDerivationClusterProposal.RejectionReason.NO_MATCHES
    )
    assert not DerivationClusterProposalLink.objects.filter(
        proposal=suggestion
    ).exists()


@override_settings(MAX_MATCHES=1)
@pytest.mark.parametrize(
    "status",
    [
        CVEDerivationClusterProposal.Status.PENDING,
        CVEDerivationClusterProposal.Status.ACCEPTED,
    ],
)
def test_refresh_suggestion_kept_when_too_many_matches(
    cve: Container,
    make_evaluation: Callable[..., NixEvaluation],
    make_drv: Callable[..., NixDerivation],
    make_suggestion: Callable[..., CVEDerivationClusterProposal],
    status: CVEDerivationClusterProposal.Status,
) -> None:
    """When matches exceed MAX_MATCHES the suggestion keeps its status and loses its matched links."""
    old_eval = make_evaluation()
    new_eval = make_evaluation()

    old_drv = make_drv(pname="foo", evaluation=old_eval)
    make_drv(pname="foo", evaluation=new_eval)
    make_drv(pname="foo", evaluation=new_eval)

    suggestion = make_suggestion(
        container=cve,
        drvs={old_drv: ProvenanceFlags.PACKAGE_NAME_MATCH},
        status=status,
    )

    refresh_suggestion_derivation_links(suggestion)

    suggestion.refresh_from_db()
    assert suggestion.status == status
    assert suggestion.rejection_reason is None
    assert suggestion.too_many_matches_count == 2
    assert suggestion.too_many_matches_limit == 1
    assert not suggestion.derivations.exists()


@override_settings(MAX_MATCHES=1)
def test_refresh_suggestion_under_the_limit_again_links_matches(
    cve: Container,
    make_evaluation: Callable[..., NixEvaluation],
    make_drv: Callable[..., NixDerivation],
    make_suggestion: Callable[..., CVEDerivationClusterProposal],
) -> None:
    new_drv = make_drv(pname="foo", evaluation=make_evaluation())
    suggestion = make_suggestion(
        container=cve, drvs={}, too_many_matches_count=2, too_many_matches_limit=1
    )

    refresh_suggestion_derivation_links(suggestion)

    suggestion.refresh_from_db()
    assert suggestion.status == CVEDerivationClusterProposal.Status.PENDING
    assert not suggestion.too_many_matches
    assert suggestion.too_many_matches_limit is None
    assert list(suggestion.derivations.all()) == [new_drv]


def test_refresh_suggestion_rejected_when_derivation_has_known_vulnerability(
    cve: Container,
    make_evaluation: Callable[..., NixEvaluation],
    make_drv: Callable[..., NixDerivation],
    make_suggestion: Callable[..., CVEDerivationClusterProposal],
) -> None:
    """Suggestion is rejected when the latest matching derivation lists the CVE as a known vulnerability."""
    old_eval = make_evaluation()
    new_eval = make_evaluation()

    old_drv = make_drv(pname="foo", evaluation=old_eval)
    make_drv(
        pname="foo",
        evaluation=new_eval,
        attribute=old_drv.attribute,
        known_vulnerabilities=[cve.cve.cve_id],
    )

    suggestion = make_suggestion(
        container=cve, drvs={old_drv: ProvenanceFlags.PACKAGE_NAME_MATCH}
    )
    assert suggestion.status == CVEDerivationClusterProposal.Status.PENDING

    refresh_suggestion_derivation_links(suggestion)

    suggestion.refresh_from_db()
    assert suggestion.status == CVEDerivationClusterProposal.Status.REJECTED
    assert (
        suggestion.rejection_reason
        == CVEDerivationClusterProposal.RejectionReason.KNOWN_VULNERABILITY
    )
    assert DerivationClusterProposalLink.objects.filter(proposal=suggestion).exists()


def test_package_links_populated_alongside_drv_links(
    make_container: Callable[..., Container],
    make_drv: Callable[..., NixDerivation],
    make_package: Callable[..., Package],
) -> None:
    """Package links are created alongside derivation links when a derivation is clustered."""
    drv = make_drv(pname="foo")
    pkg = make_package(drv)
    PackageDerivation.objects.create(derivation=drv, package=pkg)
    container = make_container(package_name="foo")

    assert build_new_links(container)

    proposal = CVEDerivationClusterProposal.objects.get(cve=container.cve)
    assert proposal.status == CVEDerivationClusterProposal.Status.PENDING
    link = PackageClusterProposalLink.objects.get(proposal=proposal)
    assert link.package == pkg
    assert link.provenance_flags == ProvenanceFlags.PACKAGE_NAME_MATCH


def test_unclustered_drv_gets_auto_clustered_for_package_links(
    make_container: Callable[..., Container],
    make_drv: Callable[..., NixDerivation],
) -> None:
    """Matching derivations not yet assigned to a package are auto-clustered on the fly."""
    make_drv(pname="foo")
    container = make_container(package_name="foo")

    assert build_new_links(container)

    proposal = CVEDerivationClusterProposal.objects.get(cve=container.cve)
    assert proposal.status == CVEDerivationClusterProposal.Status.PENDING
    assert DerivationClusterProposalLink.objects.filter(proposal=proposal).count() == 1
    assert PackageClusterProposalLink.objects.filter(proposal=proposal).count() == 1


def test_matching_keeps_tracking_branch_package_metadata(
    make_container: Callable[..., Container],
    make_branch: Callable[..., NixpkgsBranch],
    make_channel: Callable[..., NixChannel],
    make_evaluation: Callable[..., NixEvaluation],
    make_drv: Callable[..., NixDerivation],
) -> None:
    """
    Matching a derivation from another branch that is not clustered yet leaves the metadata the package got from the tracking branch alone.
    """
    stable = make_evaluation(
        channel=make_channel(
            channel_branch="nixos-26.05-small",
            release_branch=make_branch(name="release-26.05"),
            state=NixChannel.ChannelState.STABLE,
        )
    )
    rolling = make_evaluation(
        channel=make_channel(channel_branch=settings.TRACKING_BRANCH)
    )
    tracked = make_drv(
        pname="python3-foo",
        attribute="foo",
        evaluation=rolling,
        description="From tracking branch",
    )
    cluster_packages(NixDerivation.objects.filter(pk=tracked.pk))
    make_drv(
        pname="foo",
        evaluation=stable,
        description="From stable branch",
    )
    container = make_container(package_name="foo")

    assert build_new_links(container)

    package = tracked.package_link.package
    assert package.name == "python3-foo"
    assert package.description == "From tracking branch"


def test_multiple_drvs_same_package_produce_one_package_link(
    make_container: Callable[..., Container],
    make_drv: Callable[..., NixDerivation],
    make_package: Callable[..., Package],
) -> None:
    """Multiple matching derivations that belong to the same package produce a single package link."""
    drv1 = make_drv(pname="foo", attribute="foo")
    drv2 = make_drv(pname="foo-cli", attribute="foo-cli")
    pkg = make_package(drv1)
    PackageDerivation.objects.create(derivation=drv1, package=pkg)
    PackageDerivation.objects.create(derivation=drv2, package=pkg)

    container = make_container(package_name="foo")

    assert build_new_links(container)

    proposal = CVEDerivationClusterProposal.objects.get(cve=container.cve)
    assert DerivationClusterProposalLink.objects.filter(proposal=proposal).count() == 2
    assert PackageClusterProposalLink.objects.filter(proposal=proposal).count() == 1


def test_package_link_provenance_flags_merged_across_drvs(
    make_container: Callable[..., Container],
    make_drv: Callable[..., NixDerivation],
) -> None:
    """Provenance flags are OR-ed across all derivations belonging to the same package."""
    drv1 = make_drv(pname="alpha", attribute="alpha")
    drv2 = make_drv(pname="beta", attribute="beta")
    pkg = Package.objects.create(name="alpha-beta", homepage="https://example.com")
    PackageDerivation.objects.create(derivation=drv1, package=pkg)
    PackageDerivation.objects.create(derivation=drv2, package=pkg)

    container = make_container(package_name="alpha", product="beta")

    assert build_new_links(container)

    proposal = CVEDerivationClusterProposal.objects.get(cve=container.cve)
    link = PackageClusterProposalLink.objects.get(proposal=proposal)
    assert (
        link.provenance_flags
        == ProvenanceFlags.PACKAGE_NAME_MATCH | ProvenanceFlags.PRODUCT_MATCH
    )


def test_refresh_creates_package_links_alongside_drv_links(
    cve: Container,
    make_evaluation: Callable[..., NixEvaluation],
    make_drv: Callable[..., NixDerivation],
    make_package: Callable[..., Package],
    make_suggestion: Callable[..., CVEDerivationClusterProposal],
) -> None:
    """Refreshing a suggestion (re)creates its package links, not just derivation links."""
    old_eval = make_evaluation()
    new_eval = make_evaluation()

    old_drv = make_drv(pname="foo", evaluation=old_eval)
    new_drv = make_drv(pname="foo", evaluation=new_eval, attribute=old_drv.attribute)
    pkg = make_package(new_drv)
    PackageDerivation.objects.create(derivation=new_drv, package=pkg)

    suggestion = make_suggestion(
        container=cve, drvs={old_drv: ProvenanceFlags.PACKAGE_NAME_MATCH}
    )
    assert not PackageClusterProposalLink.objects.filter(proposal=suggestion).exists()

    refresh_suggestion_derivation_links(suggestion)

    drv_link = DerivationClusterProposalLink.objects.get(proposal=suggestion)
    assert drv_link.derivation == new_drv

    pkg_link = PackageClusterProposalLink.objects.get(proposal=suggestion)
    assert pkg_link.package == pkg
    assert pkg_link.provenance_flags == ProvenanceFlags.PACKAGE_NAME_MATCH


def test_refresh_replaces_stale_package_links(
    cve: Container,
    make_evaluation: Callable[..., NixEvaluation],
    make_drv: Callable[..., NixDerivation],
    make_package: Callable[..., Package],
    make_suggestion: Callable[..., CVEDerivationClusterProposal],
) -> None:
    """
    A package link from a previous match is removed and replaced by refresh,
    not left stacked alongside the newly matched one.
    """
    old_eval = make_evaluation()
    new_eval = make_evaluation()

    old_drv = make_drv(pname="foo", evaluation=old_eval)
    new_drv = make_drv(pname="foo", evaluation=new_eval, attribute=old_drv.attribute)
    stale_pkg = make_package(
        old_drv, homepage="https://example.com/foo-old", attrpath="old-attr"
    )
    PackageDerivation.objects.create(derivation=old_drv, package=stale_pkg)
    fresh_pkg = make_package(
        new_drv, homepage="https://example.com/foo-new", attrpath="new-attr"
    )
    PackageDerivation.objects.create(derivation=new_drv, package=fresh_pkg)

    suggestion = make_suggestion(
        container=cve, drvs={old_drv: ProvenanceFlags.PACKAGE_NAME_MATCH}
    )
    PackageClusterProposalLink.objects.create(
        proposal=suggestion,
        package=stale_pkg,
        provenance_flags=ProvenanceFlags.PACKAGE_NAME_MATCH,
    )

    refresh_suggestion_derivation_links(suggestion)

    drv_links = DerivationClusterProposalLink.objects.filter(proposal=suggestion)
    assert drv_links.count() == 1
    assert drv_links.get().derivation == new_drv

    pkg_links = PackageClusterProposalLink.objects.filter(proposal=suggestion)
    assert pkg_links.count() == 1
    assert pkg_links.get().package == fresh_pkg


def test_refresh_clears_package_links_when_rejected(
    cve: Container,
    make_evaluation: Callable[..., NixEvaluation],
    drv: NixDerivation,
    make_package: Callable[..., Package],
    make_suggestion: Callable[..., CVEDerivationClusterProposal],
) -> None:
    """When a package no longer appears in the latest evaluation, stale derivation and package links are both cleared."""
    pkg = make_package(drv)
    PackageDerivation.objects.create(derivation=drv, package=pkg)

    suggestion = make_suggestion(
        container=cve, drvs={drv: ProvenanceFlags.PACKAGE_NAME_MATCH}
    )
    PackageClusterProposalLink.objects.create(
        proposal=suggestion,
        package=pkg,
        provenance_flags=ProvenanceFlags.PACKAGE_NAME_MATCH,
    )

    make_evaluation()

    refresh_suggestion_derivation_links(suggestion)

    suggestion.refresh_from_db()
    assert suggestion.status == CVEDerivationClusterProposal.Status.REJECTED
    assert not DerivationClusterProposalLink.objects.filter(
        proposal=suggestion
    ).exists()
    assert not PackageClusterProposalLink.objects.filter(proposal=suggestion).exists()


def test_refresh_records_rematch_event(
    cve: Container,
    make_suggestion: Callable[..., CVEDerivationClusterProposal],
) -> None:
    """
    Rematching records an event so operators can audit when the algorithm last ran.
    """
    suggestion = make_suggestion(container=cve)
    refresh_suggestion_derivation_links(suggestion)
    events = fetch_suggestion_events([suggestion.pk])
    assert any(isinstance(e, RawRematchEvent) for e in events[suggestion.pk])


def test_build_new_links_is_atomic(
    make_container: Callable[..., Container],
    make_drv: Callable[..., NixDerivation],
) -> None:
    make_drv(pname="foo")
    container = make_container(package_name="foo")

    with mock.patch.object(
        DerivationClusterProposalLink.objects,
        "bulk_create",
        side_effect=Exception("simulated DB failure"),
    ):
        with pytest.raises(Exception, match="simulated DB failure"):
            build_new_links(container)

    # A retry must succeed after a failed first attempt
    assert build_new_links(container)
