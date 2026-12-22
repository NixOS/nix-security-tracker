"""
Races between concurrent edits of suggestions.

A request loads the suggestion it edits before changing it, so two concurrent requests can both load it before either
writes. Loading two copies of a suggestion and editing one after the other reproduces that without threads.
The deadlock needs two transactions waiting for each other at once, so it runs them in threads.
"""

import threading
from collections.abc import Callable

import pytest
from django.core.exceptions import ValidationError
from django.db import connection

from shared.models.cached import CachedSuggestions
from shared.models.cve import Container
from shared.models.linkage import CVEDerivationClusterProposal, ProvenanceFlags
from shared.models.nix_evaluation import NixDerivation, NixMaintainer

Status = CVEDerivationClusterProposal.Status


@pytest.fixture
def suggestions(
    make_drv: Callable[..., NixDerivation],
    make_maintainer: Callable[..., NixMaintainer],
    make_cached_suggestion: Callable[..., CVEDerivationClusterProposal],
    make_container: Callable[..., Container],
) -> list[CVEDerivationClusterProposal]:
    """Two cached suggestions of a derivation with two maintainers, 321 and 654, the later one created last."""
    drv = make_drv()
    assert drv.metadata is not None
    drv.metadata.maintainers.add(make_maintainer(github_id=654, github="other"))
    return [
        make_cached_suggestion(
            container=make_container(cve_id=f"CVE-2025-000{n}"),
            drvs={drv: ProvenanceFlags.PACKAGE_NAME_MATCH},
        )
        for n in (1, 2)
    ]


def load(suggestion: CVEDerivationClusterProposal) -> CVEDerivationClusterProposal:
    """Load the suggestion as a request does."""
    return CVEDerivationClusterProposal.objects.select_related("cached").get(
        pk=suggestion.pk
    )


@pytest.mark.django_db
def test_concurrent_maintainer_edits_keep_each_other(
    suggestions: list[CVEDerivationClusterProposal],
) -> None:
    first, second = load(suggestions[0]), load(suggestions[0])
    first.ignore_maintainer(321)
    second.ignore_maintainer(654)

    payload = CachedSuggestions.objects.get(pk=suggestions[0].pk).payload
    assert payload["maintainers"]["321"]["status"] == "ignored"
    assert payload["maintainers"]["654"]["status"] == "ignored"


@pytest.mark.xfail(strict=True, reason="a status change saves the whole row it read")
@pytest.mark.django_db
def test_status_change_keeps_concurrent_comment(
    suggestions: list[CVEDerivationClusterProposal],
) -> None:
    commenting, accepting = load(suggestions[0]), load(suggestions[0])
    commenting.set_comment("Only the CLI is affected")
    accepting.change_status(Status.ACCEPTED)

    suggestions[0].refresh_from_db()
    assert suggestions[0].comment == "Only the CLI is affected"


@pytest.mark.xfail(strict=True, reason="a status change checks the status it read")
@pytest.mark.django_db
def test_concurrent_accepts_refuse_one(
    suggestions: list[CVEDerivationClusterProposal],
) -> None:
    first, second = load(suggestions[0]), load(suggestions[0])
    first.change_status(Status.ACCEPTED)
    with pytest.raises(ValidationError, match="Already in status"):
        second.change_status(Status.ACCEPTED)


@pytest.mark.xfail(
    strict=True, reason="bulk operations lock suggestions in `-updated_at` order"
)
@pytest.mark.django_db(transaction=True)
def test_concurrent_bulk_edits_do_not_deadlock(
    suggestions: list[CVEDerivationClusterProposal],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    The first bulk edit locks the most recently updated suggestion, the later one.
    Accepting the earlier one makes it the most recently updated, so the second bulk edit locks it first,
    and each bulk edit then waits for the suggestion the other holds.
    """
    earlier, later = suggestions
    # As the bulk endpoints select suggestions.
    selection = CVEDerivationClusterProposal.objects.filter(
        pk__in=[earlier.pk, later.pk]
    ).order_by("-updated_at")

    holds_one = {"first": threading.Event(), "second": threading.Event()}
    current = threading.local()
    check_not_frozen = CVEDerivationClusterProposal.check_not_frozen

    def check_then_pause(self: CVEDerivationClusterProposal) -> None:
        """After the first lock it takes, a bulk edit waits for the other to hold one too, if it ever does."""
        check_not_frozen(self)
        name = getattr(current, "name", None)
        if name is not None and not holds_one[name].is_set():
            holds_one[name].set()
            holds_one["second" if name == "first" else "first"].wait(timeout=2)

    monkeypatch.setattr(
        CVEDerivationClusterProposal, "check_not_frozen", check_then_pause
    )

    errors: dict[str, Exception] = {}

    def ignore(name: str, github_id: int) -> None:
        current.name = name
        try:
            selection.all().ignore_maintainer(github_id)
        except Exception as error:
            errors[name] = error
        finally:
            connection.close()

    first = threading.Thread(target=ignore, args=("first", 321))
    first.start()
    assert holds_one["first"].wait(timeout=10)
    load(earlier).change_status(Status.ACCEPTED)
    second = threading.Thread(target=ignore, args=("second", 654))
    second.start()
    first.join(timeout=30)
    second.join(timeout=30)

    assert errors == {}
