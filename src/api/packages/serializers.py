from rest_framework import serializers

from api.suggestions.serializers import PackageGroupSerializer
from shared.models.package import Package


class PackageExistsSerializer(serializers.Serializer):
    exists = serializers.BooleanField(
        help_text="Whether a package with this attribute name currently exists in Nixpkgs."
    )


class PackageSearchQuerySerializer(serializers.Serializer):
    q = serializers.CharField(
        min_length=2,
        max_length=255,
        trim_whitespace=True,
        help_text="Attribute path or package name to search for. Prefix matches come first, then fuzzy matches.",
    )
    limit = serializers.IntegerField(
        min_value=1,
        max_value=50,
        default=20,
        help_text="Maximum number of package groups to return.",
    )


class PackageSearchAttributeSerializer(serializers.Serializer):
    homepage = serializers.URLField(allow_null=True)
    description = serializers.CharField(allow_null=True)


class PackageSearchResponseSerializer(serializers.Serializer):
    """Mirrors the `packages` / `attribute_package_groups` pair returned for suggestions."""

    packages = serializers.DictField(
        child=PackageSearchAttributeSerializer(),
        help_text="Matching attributes keyed by attribute path, best match first.",
    )
    attribute_package_groups = PackageGroupSerializer(
        many=True, help_text="Packages the attributes belong to, best match first."
    )

    @classmethod
    def from_matches(
        cls,
        prefix_matches: list[Package],
        fuzzy_matches: list[Package],
        limit: int,
    ) -> "PackageSearchResponseSerializer":
        """
        Prefix matches first, then fuzzy matches, each in their own ranking.
        A package found by both searches is listed once, as a prefix match.
        """
        packages = list(dict.fromkeys([*prefix_matches, *fuzzy_matches]))[:limit]
        return cls(
            {
                "packages": {
                    attrpath.attrpath: {
                        "homepage": package.homepage,
                        "description": package.description,
                    }
                    for package in packages
                    for attrpath in package.ranked_attrpaths
                },
                "attribute_package_groups": [
                    {
                        "package_id": package.pk,
                        "name": package.name,
                        "homepage": package.homepage,
                        "description": package.description,
                        "attributes": [a.attrpath for a in package.ranked_attrpaths],
                    }
                    for package in packages
                ],
            }
        )


class PackageSplitSerializer(serializers.Serializer):
    package_id = serializers.IntegerField()
    attrpaths = serializers.ListField(
        child=serializers.CharField(max_length=255), allow_empty=False
    )


class PackageMergeSerializer(serializers.Serializer):
    source_package_id = serializers.IntegerField()
    target_package_id = serializers.IntegerField()


class PackageSerializer(serializers.ModelSerializer):
    attrpaths = serializers.SerializerMethodField()

    class Meta:
        model = Package
        fields = ["id", "name", "homepage", "description", "attrpaths"]

    def get_attrpaths(self, package: Package) -> list[str]:
        return sorted(package.attrpaths.values_list("attrpath", flat=True))
