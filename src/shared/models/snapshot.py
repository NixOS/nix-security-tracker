from django.contrib.postgres import fields
from django.db import models

from shared.models.nix_evaluation import NixChannel, NixEvaluation, NixpkgsBranch


class BranchAttributeQuerySet(models.QuerySet):
    def current(self) -> "BranchAttributeQuerySet":
        """
        Attributes that exist on a tracked branch as of its latest snapshot.
        """
        return self.filter(
            present=True,
            branch__in=NixpkgsBranch.objects.filter(
                channels__state__in=NixChannel.TRACKED_STATES
            ),
        )


class BranchAttribute(models.Model):
    """
    What one attribute currently is on one branch, with its systems folded into one row.

    This is a snapshot of `NixpkgsBranch.current_evaluation`, updated in place with each newer evaluation.
    It doesn't refer to derivations, so those can be garbage-collected independently.
    """

    objects = BranchAttributeQuerySet.as_manager()

    # Covered by the unique constraint on (branch, attrpath).
    branch = models.ForeignKey(
        NixpkgsBranch,
        on_delete=models.CASCADE,
        related_name="attributes",
        db_index=False,
    )
    attrpath = models.CharField(max_length=255, db_index=True)
    # The last evaluation of the branch that had this attribute.
    # Not indexed: every snapshot sets it on nearly all rows of the branch.
    evaluation = models.ForeignKey(
        NixEvaluation, on_delete=models.PROTECT, related_name="+", db_index=False
    )
    # An attribute that disappears from the branch keeps its row, with what we last knew about it.
    present = models.BooleanField(default=True)
    # Derivation name, e.g. `python3.13-requests-2.32.3`
    name = models.CharField(max_length=255)
    # Split as in `parse_drv_name`, the version may be empty.
    pname = models.CharField(max_length=255)
    version = models.CharField(max_length=255)
    # The systems the attribute has derivations for, in alphabetical order, so that the same systems are always stored the same way.
    systems = fields.ArrayField(models.CharField(max_length=255), default=list)
    description = models.TextField(null=True)
    homepage = models.TextField(null=True)
    # Relative to the Nixpkgs repository, e.g. `pkgs/by-name/he/hello/package.nix:47`
    position = models.TextField(null=True)
    cpe_vendor = models.CharField(max_length=512, null=True)
    cpe_product = models.CharField(max_length=2048, null=True)
    known_vulnerabilities = fields.ArrayField(
        models.CharField(max_length=255), default=list
    )

    class Meta:  # type: ignore[override]
        constraints = [
            models.UniqueConstraint(
                fields=["branch", "attrpath"], name="branchattribute_branch_attrpath"
            ),
        ]

    def __str__(self) -> str:
        absent = "" if self.present else " (absent)"
        return f"{self.branch_id}:{self.attrpath} {self.version}{absent}"
