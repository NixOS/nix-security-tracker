import functools
import re

from cpe import CPE
from django.contrib.postgres.indexes import BTreeIndex, GinIndex
from django.contrib.postgres.search import SearchVectorField
from django.core.exceptions import ValidationError
from django.core.validators import RegexValidator
from django.db import models
from django.db.models import Index, Q
from django.utils.translation import gettext_lazy as _
from pgtrigger import UpdateSearchVector
from univers.versions import DebianVersion, InvalidVersion


class Organization(models.Model):
    """Class representing an organization, use for assigners and requesters."""

    uuid = models.UUIDField(primary_key=True)
    short_name = models.CharField(max_length=32, null=True, default=None)

    def __str__(self) -> str:
        return self.short_name or ""


class CveRecord(models.Model):
    """Class representing a CVE record."""

    class RecordState(models.TextChoices):
        PUBLISHED = "PUBLISHED", _("PUBLISHED")
        REJECTED = "REJECTED", _("REJECTED")

    container: models.QuerySet["Container"]

    state = models.CharField(
        max_length=126,
        choices=RecordState.choices,
        default=RecordState.PUBLISHED,
    )
    cve_id = models.CharField(
        max_length=32, validators=[RegexValidator(regex="^CVE-[0-9]{4}-[0-9]{4,19}$")]
    )
    assigner = models.ForeignKey(
        Organization, related_name="assigned", on_delete=models.CASCADE
    )
    requester = models.ForeignKey(
        Organization, related_name="requested", null=True, on_delete=models.SET_NULL
    )
    serial = models.PositiveIntegerField(default=1)

    date_updated = models.DateTimeField(null=True, default=None)
    date_reserved = models.DateTimeField(null=True, default=None)
    date_published = models.DateTimeField(null=True, default=None)

    local_timestamp = models.DateTimeField(auto_now_add=True)

    triaged = models.BooleanField(default=False)

    def __str__(self) -> str:
        return self.cve_id

    class Meta:  # type: ignore[override]
        indexes = [
            BTreeIndex(fields=["cve_id"]),
        ]


class Product(models.Model):
    vendor = models.CharField(max_length=512)


class SupportingMedia(models.Model):
    _type = models.CharField(max_length=256)
    base64 = models.BooleanField(default=False)
    value = models.TextField()


class Description(models.Model):
    """
    Class representing a description, typically for a vulnerability
    or an impact scenario.
    """

    lang = models.CharField(
        max_length=16,
        validators=[
            RegexValidator(
                "^[A-Za-z]{2,4}([_-][A-Za-z]{4})?([_-]([A-Za-z]{2}|[0-9]{3}))?$"
            )
        ],
        default="en",
    )
    value = models.TextField()
    media = models.ManyToManyField(SupportingMedia)

    search_vector = SearchVectorField(null=True)

    def __str__(self) -> str:
        return f"{self.value[:32]}..."

    class Meta:  # type: ignore[override]
        indexes = [
            # Add a GIN index to speed up vector search queries
            GinIndex(fields=["search_vector"]),
        ]
        triggers = [
            # Add a trigger to maintain the search vector updated with row changes
            UpdateSearchVector(
                name="description_search_vector_idx",
                vector_field="search_vector",
                document_fields=[
                    "value",
                ],
            )
        ]


class Tag(models.Model):
    """Class representing a tag related to a CVE record."""

    value = models.CharField(max_length=128)


class Reference(models.Model):
    """Class representing a reference."""

    url = models.CharField(max_length=2048)
    name = models.CharField(max_length=512)
    tags = models.ManyToManyField(Tag)


class ProblemType(models.Model):
    """Class representing a problem type."""

    cwe_id = models.CharField(
        max_length=9, validators=[RegexValidator("^CWE-[1-9][0-9]*$")], null=True
    )
    description = models.ManyToManyField(Description)
    _type = models.CharField(max_length=128, null=True)
    references = models.ManyToManyField(Reference)


class Metric(models.Model):
    """Class representing an impact information related to a CVE record."""

    class Format(models.TextChoices):
        V40 = "cvssV4_0", "4.0"
        V31 = "cvssV3_1", "3.1"
        V30 = "cvssV3_0", "3.0"

    format = models.CharField(max_length=64, choices=Format.choices)

    vector_string = models.CharField(max_length=128)


class Event(models.Model):
    """Class representing an event related to a CVE record."""

    time = models.DateTimeField()
    description = models.ForeignKey(Description, on_delete=models.CASCADE)


class Credit(models.Model):
    """Class representing a credit information related to a CVE record."""

    class Type(models.TextChoices):
        FINDER = "finder", _("finder")
        REPORTER = "reporter", _("reporter")
        ANALYST = "analyst", _("analyst")
        COORDINATOR = "coordinator", _("coordinator")
        REMEDIATION_DEVELOPER = "remediation developer", _("remediation developer")
        REMEDIATION_REVIEWER = "remediation reviewer", _("remediation reviewer")
        REMEDIATION_VERIFIER = "remediation verifier", _("remediation_verifier")
        TOOL = "tool", _("tool")
        SPONSOR = "sponsor", _("sponsor")
        OTHER = "other", _("other")

    _type = models.CharField(max_length=126, choices=Type.choices, default=Type.FINDER)
    user = models.ForeignKey(
        Organization, null=True, default=None, on_delete=models.SET_NULL
    )
    description = models.ForeignKey(Description, on_delete=models.CASCADE)


class Platform(models.Model):
    name = models.CharField(max_length=1024)


@functools.lru_cache(maxsize=65536)
def parse_version(version: str) -> DebianVersion | None:
    """
    Parse a version string into a Debian version for constraint checks.
    Common decorations are normalized away first, and pre-release markers are rewritten to sort before the release.
    Returns None for versions that do not parse.
    """
    cleaned = re.sub(r"^v", "", version)
    cleaned = re.sub(r"-?unstable-.*$", "", cleaned)
    cleaned = cleaned.replace("_", ".")
    cleaned = re.sub(r"[-._]?(pre|rc|alpha|beta|dev)(?=[0-9.]|$)", r"~\1", cleaned)
    try:
        # The attrs-generated constructor is invisible to pyright.
        return DebianVersion(cleaned)  # pyright: ignore [reportCallIssue]
    except InvalidVersion:
        return None


# TODO Maybe change this to VersionConstraint one day?
class Version(models.Model):
    @functools.total_ordering
    class Status(models.TextChoices):
        AFFECTED = "affected", _("affected")
        UNAFFECTED = "unaffected", _("unaffected")
        UNKNOWN = "unknown", _("unknown")

        @property
        def _rank(self) -> int:
            return {
                self.UNAFFECTED: 0,
                self.UNKNOWN: 1,
                self.AFFECTED: 2,
            }[self]

        def __lt__(self, other: object) -> bool:
            if not isinstance(other, Version.Status):
                return NotImplemented
            return self._rank < other._rank

    status = models.CharField(
        max_length=126, choices=Status.choices, default=Status.UNKNOWN
    )
    version_type = models.CharField(max_length=128, null=True)
    version = models.CharField(max_length=1024, null=True)
    less_than = models.CharField(max_length=1024, null=True)
    less_equal = models.CharField(max_length=1024, null=True)

    def version_constraint_str(self) -> str | None:
        """
        Represent a version constraint in a string, that is going to be displayed to the user.
        E.g. =<0.4.6
        """
        if self.less_equal:
            return f"=<{self.less_equal}"
        elif self.less_than:
            if self.less_than == "*":
                return "*"
            else:
                return f"<{self.less_than}"
        elif self.version:
            return f"=={self.version}"
        else:
            return None

    def affects(self, version: str | None) -> "Version.Status":
        """
        Determines whether a given version string is affected by this version constraint.
        Versions that cannot be parsed resolve to an unknown status.
        """
        if not version:
            return Version.Status.UNKNOWN
        # FIXME(@Hijanhv): With an upper bound, `self.version` is the start of the range, but it's ignored here, see #1627.
        # Cover this with property tests in `shared/tests/test_properties.py` rather than more examples.
        bound = self.less_equal or self.less_than or self.version
        if not bound:
            return Version.Status.UNKNOWN
        if bound == "*":
            return Version.Status(self.status)
        parsed_version = parse_version(version)
        parsed_bound = parse_version(bound)
        if parsed_version is None or parsed_bound is None:
            return Version.Status.UNKNOWN
        if self.less_equal:
            if parsed_version <= parsed_bound:
                return Version.Status(self.status)
        elif self.less_than:
            if parsed_version < parsed_bound:
                return Version.Status(self.status)
        elif parsed_version == parsed_bound:
            return Version.Status(self.status)
        return Version.Status.UNKNOWN


def validate_cpe(value: str) -> None:
    try:
        CPE(value)
    except (NotImplementedError, ValueError) as e:
        raise ValidationError(str(e)) from e


class Cpe(models.Model):
    name = models.CharField(
        max_length=2048,
        validators=[validate_cpe],
    )

    @property
    def parsed(self) -> CPE:
        return CPE(self.name)


class Module(models.Model):
    name = models.CharField(max_length=4096)


class ProgramFile(models.Model):
    name = models.CharField(max_length=1024)


class ProgramRoutine(models.Model):
    name = models.CharField(max_length=4096)


class AffectedProduct(models.Model):
    class Status(models.TextChoices):
        AFFECTED = "affected", _("affected")
        UNAFFECTED = "unaffected", _("unaffected")
        UNKNOWN = "unknown", _("unknown")

    vendor = models.CharField(max_length=512, null=True)
    product = models.CharField(max_length=2048, null=True)
    collection_url = models.CharField(max_length=2048, null=True, default=None)
    package_name = models.CharField(max_length=2048, null=True, default=None)
    platforms = models.ManyToManyField(Platform)
    repo = models.CharField(max_length=2048, null=True, default=None)
    # What the record says about the versions that none of `versions` covers.
    # None when it has no `defaultStatus`, which is not the same as an explicit `unknown`.
    default_status = models.CharField(
        max_length=126, choices=Status.choices, null=True, default=None
    )
    versions = models.ManyToManyField(Version)
    cpes = models.ManyToManyField(Cpe)
    modules = models.ManyToManyField(Module)
    program_files = models.ManyToManyField(ProgramFile)
    program_routines = models.ManyToManyField(ProgramRoutine)

    search_vector = SearchVectorField(null=True)

    class Meta:  # type: ignore[override]
        indexes = [
            Index(
                fields=["package_name"],
                name="affprod_with_pkgnames_idx",
                condition=Q(package_name__isnull=False),
            ),
            # Add a GIN index to speed up vector search queries
            GinIndex(fields=["search_vector"]),
        ]
        triggers = [
            # Add a trigger to maintain the search vector updated with row changes
            UpdateSearchVector(
                name="affected_search_vector",
                vector_field="search_vector",
                document_fields=[
                    "vendor",
                    "product",
                    "package_name",
                    "repo",
                ],
            )
        ]


class Container(models.Model):
    """Class representing a container (i.e. structured data) related to a CVE record."""

    class Type(models.TextChoices):
        CNA = "cna", _("CVE Numbering Authority")
        ADP = "adp", _("Authorized Data Publisher")

    _type = models.CharField(max_length=3, choices=Type.choices, default=Type.CNA)

    cve = models.ForeignKey(
        CveRecord, related_name="container", on_delete=models.CASCADE
    )

    provider = models.ForeignKey(Organization, on_delete=models.CASCADE)
    title = models.CharField(max_length=256, null=True, default=None)
    descriptions = models.ManyToManyField(Description)
    date_assigned = models.DateTimeField(null=True, default=None)
    date_public = models.DateTimeField(null=True, default=None)

    affected = models.ManyToManyField(AffectedProduct)
    problem_types = models.ManyToManyField(ProblemType)
    references = models.ManyToManyField(Reference)
    metrics = models.ManyToManyField(Metric)
    configurations = models.ManyToManyField(
        Description, related_name="container_configurations"
    )
    workarounds = models.ManyToManyField(
        Description, related_name="container_workarounds"
    )
    solutions = models.ManyToManyField(Description, related_name="container_solutions")
    exploits = models.ManyToManyField(Description, related_name="container_exploits")
    timeline = models.ManyToManyField(Event)
    tags = models.ManyToManyField(Tag)
    credits = models.ManyToManyField(Credit)
    source = models.JSONField(default=dict)

    # Enable full-text search on CVE searches
    search_vector = SearchVectorField(null=True)

    def __str__(self) -> str:
        return self.cve.cve_id

    class Meta:  # type: ignore[override]
        indexes = [
            # Add a GIN index to speed up vector search queries
            GinIndex(fields=["search_vector"]),
        ]
        triggers = [
            # Add a trigger to maintain the search vector updated with row changes
            UpdateSearchVector(
                name="cve_container_search_vector",
                vector_field="search_vector",
                document_fields=[
                    "title",
                ],
            )
        ]


###
#
# Internal models
#
###


class CveIngestion(models.Model):
    """Class representing an ingestion of CVE data."""

    timestamp = models.DateTimeField(auto_now_add=True)
    valid_to = models.DateField()
    delta = models.BooleanField(default=True)
