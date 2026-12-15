"""
What the ranges of a CVE record say about one version of a package.

`classify_product` is the CVE JSON 5 rule for one affected product, `classify` combines several.
The ranges come from `shared.versions.ranges`.
"""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Literal

from shared.versions.parsing import (
    PackageVersion,
    Ver,
    bound_text,
    compare_versions,
    leading_numbers,
    parse_bound,
    parse_package_version,
    strip_wildcard,
    wildcard_ceiling,
)
from shared.versions.ranges import (
    Bound,
    NoData,
    ProductRanges,
    RecordStatus,
    VersionEntry,
    VersionRange,
    products_from_rows,
)

if TYPE_CHECKING:
    from shared.models.cve import AffectedProduct


class Status(StrEnum):
    """What a CVE record says about one version of a package"""

    AFFECTED = "affected"
    # The record says so for this version, or the version is at or past the end of an affected range.
    UNAFFECTED = "unaffected"
    # The record lists other versions as affected and has no fix that this version could contain,
    # typically because the version is older than the first affected one.
    # That's only as good as the record's lower bounds.
    OUTSIDE_RANGE = "outside_range"
    UNKNOWN = "unknown"


class Reason(StrEnum):
    """How a status was decided"""

    # An entry of the record covers the version.
    ENTRY = "entry"
    # No entry covers the version.
    DEFAULT = "default"
    # The product has no versions to compare with.
    NO_DATA = "no_data"
    # An entry may or may not cover the version.
    UNDECIDABLE = "undecidable"


@dataclass(frozen=True)
class Classification:
    """
    The answer for one package version.

    `product` is the affected product it comes from.
    `entry` and `range` are the entry that decided it, or that prevented a decision.
    """

    status: Status
    reason: Reason
    product: ProductRanges | None = None
    entry: VersionEntry | None = None
    range: VersionRange | None = None
    detail: str = ""
    # The product has nothing to compare any package version with.
    silent: bool = False
    # The record has no `defaultStatus`: unaffected was concluded from the version being outside all affected ranges.
    inferred: bool = False


type Tri = bool | None


def _is_pre_release_of(version: PackageVersion, target: Ver) -> bool:
    """`7.3-rc6` against `7.3`: a release candidate may or may not contain what the release does."""
    return (
        version.base.kind == "pre"
        and target.kind != "pre"
        and version.base.core == target.core
    )


def _compare(
    version: PackageVersion, bound: Bound, side: Literal["lower", "upper"]
) -> Tri:
    """
    Whether `version` satisfies `bound` on `side`, or None if that cannot be told.

    A wildcard upper bound covers the whole series: `<= 6.1.*` and `< 6.1.*` both admit 6.1.9.
    """
    if bound.text.strip() == "*":
        return True
    if bound.is_wildcard:
        if side == "upper":
            ceiling = wildcard_ceiling(bound.text)
            return None if ceiling is None else _lt(version, ceiling)
        target = parse_bound(strip_wildcard(bound.text.strip()))
        inclusive = True
    else:
        target = parse_bound(bound.text)
        inclusive = bound.inclusive
    if target is None:
        return None
    if side == "lower":
        return _ge(version, target) if inclusive else _gt(version, target)
    return _le(version, target) if inclusive else _lt(version, target)


def _ge(version: PackageVersion, target: Ver) -> Tri:
    """At or after `target`, which is where something starts: was it already in its pre-releases?"""
    if _is_pre_release_of(version, target):
        return None
    c = compare_versions(version.base, target)
    if c is None:
        return None
    if c >= 0:
        return True
    # A snapshot is somewhere after its base release.
    return None if version.snapshot else False


def _gt(version: PackageVersion, target: Ver) -> Tri:
    c = compare_versions(version.base, target)
    if c is None:
        return None
    if c > 0 or (c == 0 and version.snapshot):
        return True
    return None if version.snapshot else False


def _lt(version: PackageVersion, target: Ver) -> Tri:
    """Before `target`, which is where something ends: did its pre-releases still have it?"""
    if _is_pre_release_of(version, target):
        return None
    c = compare_versions(version.base, target)
    if c is None:
        return None
    if c >= 0:
        return False
    return None if version.snapshot else True


def _le(version: PackageVersion, target: Ver) -> Tri:
    c = compare_versions(version.base, target)
    if c is None:
        return None
    if c > 0 or (c == 0 and version.snapshot):
        return False
    return None if version.snapshot else True


def _eq(version: PackageVersion, target: Ver) -> Tri:
    if _is_pre_release_of(version, target):
        return None
    c = compare_versions(version.base, target)
    if c is None:
        return None
    if version.snapshot:
        return None if c < 0 else False
    return c == 0


def _and(a: Tri, b: Tri) -> Tri:
    if a is False or b is False:
        return False
    if a is None or b is None:
        return None
    return True


def _contains(version: PackageVersion | None, range_: VersionRange) -> Tri:
    """Whether `range_` contains `version`, where None is a version we can't compare."""
    if range_.opaque:
        return None
    if version is None:
        return True if range_.lower is None and range_.upper is None else None
    if range_.is_exact and range_.lower is not None:
        target = parse_bound(range_.lower.text)
        return None if target is None else _eq(version, target)
    lower: Tri = (
        True if range_.lower is None else _compare(version, range_.lower, "lower")
    )
    upper: Tri = (
        True if range_.upper is None else _compare(version, range_.upper, "upper")
    )
    return _and(lower, upper)


def classify_product(version: str | None, product: ProductRanges) -> Classification:
    """
    What one affected product says about `version`.

    This is the CVE JSON 5 rule: the first entry whose range contains the version gives the status.
    If no entry does, `defaultStatus` applies.

    Where the record has no `defaultStatus` the schema says "unknown".
    We read a product whose entries are all `affected`, with at least one range among them, as the list of its affected ranges: a version outside all of them is not affected, and `inferred` is set.
    Exact versions alone don't count as such a list, in real records they often name only the versions someone tested.

    Where the product has affected ranges, a version that is not affected by default is `unaffected` only if a fix is behind it: it is at or past the end of an affected range, and either newer than everything affected or of the release series that range ends in.
    Otherwise it is `outside_range`, as is 8.0 where 7.17.5 to 7.17.29 and 8.2.2 to 8.19.18 are affected.

    We deviate from the schema in these cases, always towards "unknown" and never towards a wrong "unaffected":
    - A product with nothing to compare with has no answer, whatever its `defaultStatus`, see `extract_ranges`.
    - An entry that can't be evaluated doesn't end the scan, be it for a range we can't read or for a snapshot version that may or may not be inside the range.
      The first entry that certainly contains the version, or the default, only counts if every such entry before it has the same status.
      Otherwise the answer is unknown, naming that entry.
    """
    if product.no_data is not None:
        return Classification(
            Status.UNKNOWN,
            Reason.UNDECIDABLE
            if product.no_data == NoData.COMMIT_RANGES
            else Reason.NO_DATA,
            product,
            product.no_data_entry,
            detail=product.no_data.value,
            silent=True,
        )
    ranged = [(r.entry, r.range) for r in product.ranges]

    # A version we can't compare is still in a range that covers all versions.
    parsed = parse_package_version(version)
    shown = parsed.text if parsed else repr(version)

    undecided: list[tuple[VersionEntry, VersionRange]] = []
    for entry, range_ in ranged:
        contained = _contains(parsed, range_)
        if contained is False:
            continue
        if contained is None:
            undecided.append((entry, range_))
            continue
        status = entry.status
        if blocker := next(((e, r) for e, r in undecided if e.status != status), None):
            return _undecidable(product, parsed, *blocker)
        return Classification(
            Status(status),
            Reason.ENTRY,
            product,
            entry,
            range_,
            detail=f"{shown} in {range_}",
        )

    affected = [r for e, r in ranged if e.status == RecordStatus.AFFECTED]
    inferred = (
        product.default_status is None
        and len(affected) == len(ranged)
        and any(not r.is_exact for r in affected)
    )
    default = (
        RecordStatus.UNAFFECTED
        if inferred
        else product.default_status or RecordStatus.UNKNOWN
    )
    if blocker := next(((e, r) for e, r in undecided if e.status != default), None):
        return _undecidable(product, parsed, *blocker)
    status = Status(default)
    if default == RecordStatus.UNAFFECTED and affected:
        if parsed is None or not _is_fixed(parsed, affected):
            status = Status.OUTSIDE_RANGE
    return Classification(
        status,
        Reason.DEFAULT,
        product,
        detail=f"{shown} outside {', '.join(str(r) for _, r in ranged)}",
        inferred=inferred,
    )


def _is_fixed(version: PackageVersion, affected: Sequence[VersionRange]) -> bool:
    """
    Whether `version`, which is in none of the `affected` ranges, has the fix one of them ends with.

    Past the last affected version that is the case.
    Between two ranges it depends on where the version comes from: 11.7.14 continues the series that was fixed in 11.7.8, while 8.0 has little to do with the fix in 7.17.30.
    """
    past = [r for r in affected if _is_past(version, r)]
    if not past:
        return False
    if all(_is_newer(version, r) for r in affected):
        return True
    return any(r.upper and _same_series(version, r.upper) for r in past)


def _is_past(version: PackageVersion, range_: VersionRange) -> bool:
    """
    Whether `version` is certainly at or past the end of `range_`.
    An exact version has no end in this sense: the next version is not known to be a fix.
    """
    if range_.opaque or range_.is_exact or range_.upper is None:
        return False
    return _compare(version, range_.upper, "upper") is False


def _is_newer(version: PackageVersion, range_: VersionRange) -> bool:
    """Whether `version` is certainly newer than all of `range_`"""
    if range_.is_exact and range_.lower is not None and not range_.opaque:
        target = parse_bound(range_.lower.text)
        return target is not None and _gt(version, target) is True
    return _is_past(version, range_)


def _same_series(version: PackageVersion, bound: Bound) -> bool:
    """Whether `version` has all but the last number of `bound`, or all of them for a wildcard: 11.7.14 and 11.7.8, 6.1.9 and 6.1.*"""
    head = bound_text(strip_wildcard(bound.text.strip()))
    series = leading_numbers(head) if head else None
    if series is None:
        return False
    if not bound.is_wildcard:
        series.pop()
    ours = [int(n) for n in version.base.core.split(".")]
    # Trailing zeros are dropped from `core`.
    ours += [0] * (len(series) - len(ours))
    return ours[: len(series)] == series


def _undecidable(
    product: ProductRanges,
    version: PackageVersion | None,
    entry: VersionEntry,
    range_: VersionRange,
) -> Classification:
    return Classification(
        Status.UNKNOWN,
        Reason.UNDECIDABLE,
        product,
        entry,
        range_,
        detail=f"can't tell whether {version.text} is in {range_}"
        if version
        else "can't compare the version",
    )


def classify(version: str | None, products: Sequence[ProductRanges]) -> Classification:
    """
    What the given affected products say about `version`, where it is not known which of them the package is.

    Products with the same `key` describe the same thing, as the Linux kernel's entries by commit and by version do.
    Among those, one with nothing to compare with gives way to the others.

    Otherwise the worst answer counts: affected if any product says so, then unknown, then outside the range.
    The version is unaffected only if every product says so.
    The classification returned is that of the product that decided.
    """
    if not products:
        return Classification(Status.UNKNOWN, Reason.NO_DATA, detail="no product")
    by_key: dict[str | int, list[Classification]] = {}
    for i, product in enumerate(products):
        by_key.setdefault(product.key or i, []).append(
            classify_product(version, product)
        )
    results: list[Classification] = []
    for same_product in by_key.values():
        results.extend([c for c in same_product if not c.silent] or same_product)
    for wanted in (Status.AFFECTED, Status.UNKNOWN, Status.OUTSIDE_RANGE):
        if hit := next((c for c in results if c.status == wanted), None):
            return hit
    return results[0]


def classify_affected_products(
    version: str | None, affected_products: Iterable["AffectedProduct"]
) -> Classification:
    """What the given affected products say about a package version"""
    return classify(version, products_from_rows(affected_products))
