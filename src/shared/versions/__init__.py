"""
Is a version of a Nixpkgs package affected according to a CVE record?

This follows the CVE JSON 5 rules for the `versions` of one affected product.
It also reads what real records write that the schema doesn't describe: wildcard bounds, placeholder lower bounds, ranges spelled out in `version`, and commit ranges.
Whatever it can't read makes the answer unknown, never unaffected.

It works in two steps, both on plain values:
- `ranges` turns the affected products of a record into ranges of versions, see `extract_ranges` and, for `AffectedProduct` rows, `products_from_rows`.
- `classify` compares the version of a package with those ranges, see `classify`.

`parsing` reads the version strings that both deal with.
"""

from shared.versions.classify import (
    Classification,
    Reason,
    Status,
    classify,
    classify_affected_products,
    classify_product,
)
from shared.versions.ranges import (
    ProductRanges,
    ProductVersions,
    RecordStatus,
    VersionEntry,
    extract_ranges,
    products_from_rows,
)

__all__ = [
    "Classification",
    "ProductRanges",
    "ProductVersions",
    "Reason",
    "RecordStatus",
    "Status",
    "VersionEntry",
    "classify",
    "classify_affected_products",
    "classify_product",
    "extract_ranges",
    "products_from_rows",
]
