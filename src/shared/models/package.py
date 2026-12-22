from django.contrib.postgres.indexes import GinIndex, OpClass
from django.contrib.postgres.search import SearchVectorField
from django.db import models
from django.db.models import Exists, OuterRef
from django.db.models.functions import Cast, Upper
from pgtrigger import UpdateSearchVector

from shared.models.nix_evaluation import NixDerivation, NixMaintainer


class PackageAttrpathQuerySet(models.QuerySet):
    def stale(self) -> models.QuerySet:
        live = PackageDerivation.objects.filter(
            derivation__attribute=OuterRef("attrpath"),
        )
        return self.filter(~Exists(live))


class Package(models.Model):
    name = models.CharField(max_length=126)
    homepage = models.URLField(null=True)
    description = models.TextField(null=True)
    maintainers = models.ManyToManyField(NixMaintainer)
    # Set when a user merges or splits packages, so clustering doesn't overwrite the correction.
    user_edited = models.BooleanField(default=False)

    search_vector = SearchVectorField(null=True)

    class Meta:  # type: ignore[override]
        indexes = [
            GinIndex(fields=["search_vector"]),
            models.Index(fields=["name", "homepage"], name="package_name_homepage_idx"),
            GinIndex(
                name="package_name_trgm_idx",
                fields=["name"],
                opclasses=["gin_trgm_ops"],
            ),
            # Matches the expression of `name__istartswith`, for prefix search
            models.Index(
                OpClass(
                    Upper(Cast("name", output_field=models.TextField())),
                    name="text_pattern_ops",
                ),
                name="package_name_prefix_idx",
            ),
        ]
        triggers = [
            UpdateSearchVector(
                name="description_search_vector_idx",
                vector_field="search_vector",
                document_fields=[
                    "description",
                ],
            )
        ]


class PackageAttrpath(models.Model):
    """
    Maps a Nixpkgs attribute path to a package.
    The unique index on `attrpath` enables O(1) lookup during package clustering:
    given a derivation's attribute, find its package without scanning derivations.
    """

    pk = models.CompositePrimaryKey("package", "attrpath")
    package = models.ForeignKey(
        Package, on_delete=models.CASCADE, related_name="attrpaths"
    )
    attrpath = models.CharField(max_length=255, unique=True)

    objects = PackageAttrpathQuerySet.as_manager()

    class Meta:  # type: ignore[override]
        indexes = [
            GinIndex(
                name="packageattrpath_trgm_idx",
                fields=["attrpath"],
                opclasses=["gin_trgm_ops"],
            ),
            # Matches the expression of `attrpath__istartswith`, for prefix search
            models.Index(
                OpClass(
                    Upper(Cast("attrpath", output_field=models.TextField())),
                    name="text_pattern_ops",
                ),
                name="packageattrpath_prefix_idx",
            ),
        ]


class PackageDerivation(models.Model):
    derivation = models.OneToOneField(
        NixDerivation,
        primary_key=True,
        on_delete=models.CASCADE,
        related_name="package_link",
    )
    package = models.ForeignKey(
        Package, on_delete=models.CASCADE, related_name="derivations"
    )
