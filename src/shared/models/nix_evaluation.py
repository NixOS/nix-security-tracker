import re

from django.conf import settings
from django.contrib.postgres import fields
from django.contrib.postgres.indexes import BTreeIndex, GinIndex, OpClass
from django.contrib.postgres.search import SearchVectorField
from django.core.exceptions import ObjectDoesNotExist
from django.db import models
from django.db.models import Exists, OuterRef, Subquery
from django.db.models.functions import Upper
from django.utils.translation import gettext_lazy as _
from pgtrigger import UpdateSearchVector

SHA1_COMMIT_REGEX = r"^[0-9a-f]{40}$"


class TimeStampMixin(models.Model):
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:  # type: ignore[override]
        abstract = True


class NixMaintainer(models.Model):
    """
    This represents a maintainer in the `maintainers` field of a package.
    """

    github_id = models.IntegerField(unique=True, primary_key=True)
    github = models.CharField(max_length=200)
    email = models.CharField(max_length=200, null=True)
    matrix = models.CharField(max_length=200, null=True)
    name = models.CharField(max_length=200, null=True)

    def __str__(self) -> str:
        return f"@{self.github}"


class NixLicense(models.Model):
    """
    This represents a Nix license data, we don't keep only the SPDX ID
    for maximal faithfulness to what nixpkgs tells us.

    We refuse any license without an SPDX ID, it is not realistic
    to handle them without as this would make reconcilation hard.
    """

    spdx_id = models.CharField(max_length=255, unique=True)
    deprecated = models.BooleanField()
    free = models.BooleanField()
    full_name = models.CharField(max_length=255, null=True)
    short_name = models.CharField(max_length=255, null=True)
    redistributable = models.BooleanField()
    url = models.URLField(null=True)

    def __str__(self) -> str:
        return f"{self.spdx_id}"


class NixSourceProvenance(models.Model):
    """
    Source provenance informs you about whether
    something is a binary native code or comes from a real source build.
    """

    qualifier = models.CharField(max_length=255)
    source = models.BooleanField()

    @property
    def binary(self) -> bool:
        return not self.source


class NixPlatform(models.Model):
    """
    e.g. x86_64-linux.
    """

    system_double = models.CharField(max_length=255, unique=True)

    def __str__(self) -> str:
        return self.system_double


class NixDerivationMeta(models.Model):
    """
    All the meta attribute of a derivation
    is synthesized here.
    """

    name = models.CharField(max_length=255, null=True)
    maintainers = models.ManyToManyField(NixMaintainer)
    licenses = models.ManyToManyField(NixLicense)
    source_provenances = models.ManyToManyField(NixSourceProvenance)

    known_vulnerabilities = fields.ArrayField(
        models.CharField(max_length=255), default=list
    )

    insecure = models.BooleanField()
    available = models.BooleanField()
    broken = models.BooleanField()
    unfree = models.BooleanField()
    unsupported = models.BooleanField()

    homepage = models.URLField(null=True)

    description = models.TextField(null=True)
    main_program = models.CharField(max_length=255, null=True)

    # FIXME(raitobezarius):
    # Ridiculously big, we should encode all reasonable known platforms
    # into a static BitField (~120 of them, so 7 bits?).
    # Ideally, we should find a way to deal with "inspect patterns"
    # which are really dynamic things, maybe just project over our set of statically
    # known platforms.
    # platforms = models.ManyToManyField(NixPlatform)

    position = models.URLField(null=True)

    # From nixpkgs meta.identifiers.cpeParts (maintainer-provided CPE mapping).
    cpe_vendor = models.CharField(max_length=512, null=True)
    cpe_product = models.CharField(max_length=2048, null=True)

    class Meta:  # type: ignore[override]
        indexes = [
            BTreeIndex(
                Upper("cpe_vendor"),
                Upper("cpe_product"),
                name="nixderivationmeta_cpe_upper_idx",
            ),
        ]

    def get_description(self) -> str | None:
        description: str | None = None
        try:
            description = self.derivation.package_link.package.description
        except ObjectDoesNotExist:
            description = self.description
        return description

    def __str__(self) -> str:
        return self.description or ""


class NixpkgsBranchQuerySet(models.QuerySet):
    def tracked(self) -> "NixpkgsBranchQuerySet":
        """
        Branches with a channel in a tracked state.
        """
        return self.filter(
            Exists(
                NixChannel.objects.filter(
                    release_branch=OuterRef("pk"),
                    state__in=NixChannel.TRACKED_STATES,
                )
            )
        )

    def with_latest_completed_evaluation(self) -> "NixpkgsBranchQuerySet":
        """
        Annotate each branch with the primary key of its most recently created completed evaluation, as `latest_completed_evaluation`.
        Branches without a completed evaluation are left out.

        Evaluations are created in the order their branch advances.
        They don't necessarily finish in that order, so `updated_at` says nothing about which one is newer.
        An evaluation can be on several branches if their heads were at the same commit, and it counts for each of them.
        """
        latest = (
            NixEvaluation.objects.filter(
                on_branches=OuterRef("pk"),
                state=NixEvaluation.EvaluationState.COMPLETED,
            )
            .order_by("-created_at", "-pk")
            .values("pk")[:1]
        )
        return self.annotate(latest_completed_evaluation=Subquery(latest)).filter(
            latest_completed_evaluation__isnull=False
        )


class NixpkgsBranch(models.Model):
    """
    A Nixpkgs branch that gets evaluated, e.g. `master` or `release-26.05`.
    """

    objects = NixpkgsBranchQuerySet.as_manager()

    name = models.CharField(max_length=126, primary_key=True)
    head_sha1_commit = models.CharField(max_length=40)

    class Meta:
        constraints = [
            models.CheckConstraint(
                check=models.Q(head_sha1_commit__regex=SHA1_COMMIT_REGEX),
                name="nixpkgsbranch_head_sha1_commit_valid",
            )
        ]

    def __str__(self) -> str:
        return self.name


class NixChannel(TimeStampMixin):
    """
    This represents a "Nixpkgs" (*) channel, e.g.
    - a Git object representing a branch that moves regularly.
    - a state, e.g. EOL, deprecated, stable, unstable.
    - if it's not unstable, release number.

    (*): Anything that looks like Nixpkgs is also good.
    """

    class ChannelState(models.TextChoices):
        END_OF_LIFE = "unmaintained", _("End of life")
        DEPRECATED = "deprecated", _("Deprecated")
        BETA = "beta", _("Beta")
        STABLE = "stable", _("Stable")
        UNSTABLE = "rolling", _("Unstable")

    class Variant(models.TextChoices):
        PRIMARY = "primary", _("primary")
        SMALL = "small", _("small")
        DARWIN = "darwin", _("darwin")

    # States we care about for evaluation and prospective matching, as those are considered to be maintained.
    # Mutable per channel over time.
    TRACKED_STATES = (
        ChannelState.DEPRECATED,
        ChannelState.BETA,
        ChannelState.STABLE,
        ChannelState.UNSTABLE,
    )

    # The underlying Nixpkgs branch (e.g. `master` or `release-25.05`).
    release_branch = models.ForeignKey(
        NixpkgsBranch,
        on_delete=models.PROTECT,
        related_name="channels",
    )
    # A channel branch is the `nixos-$number` branch of
    # `nixos-unstable(-small)` for unstable(-small). Not to confuse with the
    # channel tarballs and scripts from releases.nixos.org.
    channel_branch = models.CharField(max_length=255, primary_key=True)
    # The currently known HEAD SHA1 commit of that channel.
    head_sha1_commit = models.CharField(max_length=40)
    state = models.CharField(max_length=126, choices=ChannelState.choices)
    variant = models.CharField(max_length=126, choices=Variant.choices, null=True)

    class Meta:  # type: ignore[override]
        constraints = [
            models.CheckConstraint(
                check=models.Q(head_sha1_commit__regex=SHA1_COMMIT_REGEX),
                name="nixchannel_head_sha1_commit_valid",
            )
        ]

    def __str__(self) -> str:
        return f"{self.release_branch} -> {self.channel_branch}"


class NixEvaluationQuerySet(models.QuerySet):
    def latest_completed_per_branch(self) -> "NixEvaluationQuerySet":
        """
        The latest completed evaluation of each tracked branch.
        See `NixpkgsBranchQuerySet.with_latest_completed_evaluation()`.

        To find which branch an evaluation is the latest of, ask the branches instead:
        a shared evaluation is on other branches too.
        """
        return self.filter(
            pk__in=NixpkgsBranch.objects.tracked()
            .with_latest_completed_evaluation()
            .values("latest_completed_evaluation")
        )


class NixEvaluation(TimeStampMixin):
    """
    This is a Nix evaluation of a repository,
    potentially ongoing.

    It contains its derivations via `derivations` attribute
    set by the `NixDerivation` model.
    """

    objects = NixEvaluationQuerySet.as_manager()

    class EvaluationState(models.TextChoices):
        COMPLETED = "COMPLETED", _("Completed")
        WAITING = (
            "WAITING",
            _("Waiting to be started"),
        )
        IN_PROGRESS = (
            "IN_PROGRESS",
            _("In progress"),
        )
        # Crash means resource exhaustion, unexpected crash, or forced shutdown of the worker
        CRASHED = (
            "CRASHED",
            _("Crashed"),
        )
        # Failed means critical evaluation errors
        FAILED = "FAILED", _("Failed")

    # Release branches this evaluation is associated with.
    on_branches = models.ManyToManyField(NixpkgsBranch, related_name="evaluations")
    # Commit SHA1 on which the evaluation was done precisely.
    commit_sha1 = models.CharField(max_length=40)
    # State in which the evaluation is in.
    state = models.CharField(max_length=126, choices=EvaluationState.choices)
    # How many times have been we trying to evaluate
    # this? We use it for the crash backoff loop.
    attempt = models.IntegerField(default=0)
    # Last failure reason
    failure_reason = models.TextField(null=True)
    # Time elapsed in seconds for this evaluation.
    elapsed = models.FloatField(null=True)

    def __str__(self) -> str:
        return f"{self.commit_sha1[:8]}"

    @property
    def is_on_tracking_branch(self) -> bool:
        """Whether this evaluation is on the tracking branch."""
        return self.on_branches.filter(name=settings.TRACKING_BRANCH).exists()

    class Meta:  # type: ignore[override]
        constraints = [
            models.UniqueConstraint(
                fields=["commit_sha1"], name="nixevaluation_commit_sha1_unique"
            ),
            models.CheckConstraint(
                check=models.Q(commit_sha1__regex=SHA1_COMMIT_REGEX),
                name="nixevaluation_commit_sha1_valid",
            ),
        ]


def parse_drv_name(name: str) -> tuple[str, str]:
    """
    Split the input string `name` into a package name and version.

    https://nix.dev/manual/nix/latest/language/builtins.html#builtins-parseDrvName

    The package name is everything up to but not including the first dash
    not followed by a letter, and the version is everything after that dash.
    """
    match = re.match(r"^(.+?)-([^a-zA-Z].*)$", name)
    if match:
        return match.group(1), match.group(2)
    else:
        return name, ""


class NixDerivation(models.Model):
    """
    This represents a Nix derivation "evaluated",
    we fill this model using two things:

    - evaluation result
    - parsing the .drv
    """

    attribute = models.CharField(max_length=255)
    derivation_path = models.CharField(max_length=255)
    name = models.CharField(max_length=255)
    # FIXME(@fricklerhandwerk): [tag:deduplicate-metadata] We always need the metadata, so it shouldn't be in a separate table.
    # Also we're currently paying for the join for practically all accesses: only 2k out of 35M have no metadata at all.
    metadata = models.OneToOneField(
        NixDerivationMeta,
        related_name="derivation",
        on_delete=models.CASCADE,
        null=True,
    )
    system = models.CharField(max_length=255)
    parent_evaluation = models.ForeignKey(
        NixEvaluation, related_name="derivations", on_delete=models.PROTECT
    )

    search_vector = SearchVectorField(null=True)

    def __str__(self) -> str:
        hash = self.derivation_path.split("-")[0].split("/")[-1]
        return f"{self.name} {hash[:8]}"

    @property
    def pname(self) -> str:
        return parse_drv_name(self.name)[0]

    @property
    def version(self) -> str:
        return parse_drv_name(self.name)[1]

    class Meta:  # type: ignore[override]
        indexes = [
            BTreeIndex(fields=["name"]),
            GinIndex(
                OpClass(Upper("name"), name="gin_trgm_ops"),
                name="nixderivation_name_trgm_idx",
            ),
            BTreeIndex(fields=["attribute"]),
            GinIndex(fields=["search_vector"]),
        ]

        triggers = [
            # Add a trigger to maintain the search vector updated with row changes
            UpdateSearchVector(
                name="attribute_name_search_vector_idx",
                vector_field="search_vector",
                document_fields=[
                    "attribute",
                    "name",
                ],
            )
        ]
