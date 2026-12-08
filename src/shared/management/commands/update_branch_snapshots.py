from argparse import ArgumentParser
from typing import Any

from django.core.management.base import BaseCommand, CommandError

from shared.models.nix_evaluation import NixChannel, NixEvaluation, NixpkgsBranch
from shared.snapshot import Outcome, update_branch_snapshot


class Command(BaseCommand):
    help = (
        "Take a snapshot of the latest completed evaluation of every tracked branch. "
        "Evaluations normally get one when they complete, this is for branches that were missed."
    )

    def add_arguments(self, parser: ArgumentParser) -> None:
        parser.add_argument(
            "--allow-shrinking",
            action="store_true",
            help="Accept evaluations that lack most attributes of their branch, which are otherwise refused as broken",
        )

    def handle(self, *args: Any, **options: Any) -> None:
        branches = NixpkgsBranch.objects.filter(
            channels__state__in=NixChannel.TRACKED_STATES
        ).distinct()
        failed = []
        for branch in branches.order_by("name"):
            evaluation = (
                NixEvaluation.objects.filter(
                    on_branches=branch, state=NixEvaluation.EvaluationState.COMPLETED
                )
                .order_by("-created_at", "-pk")
                .first()
            )
            if evaluation is None:
                self.stdout.write(f"{branch}: no completed evaluation")
                continue
            (result,) = update_branch_snapshot(
                evaluation,
                branches=[branch],
                allow_shrinking=options["allow_shrinking"],
            )
            changes = ", ".join(
                f"{count} {kind}" for kind, count in sorted(result.changes.items())
            )
            self.stdout.write(
                f"{branch}: {result.outcome} at {evaluation}, "
                f"{result.attributes} attributes, {changes or 'no changes'}"
            )
            if result.outcome == Outcome.FAILED:
                failed.append(branch.name)
        if failed:
            raise CommandError(f"Failed to take snapshots of: {', '.join(failed)}")
