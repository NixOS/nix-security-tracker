"""
The affected versions of a CVE record as ranges.

`extract_ranges` reads the `versions` of one affected product into a `ProductRanges`.
That is where everything records write beyond the schema is dealt with: wildcard bounds, placeholder lower bounds, ranges spelled out in `version`, and commit ranges.
`products_from_rows` does it for `AffectedProduct` rows.
"""

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Literal
from urllib.parse import urlsplit

from shared.versions.parsing import (
    is_commit,
    is_wildcard,
    parse_bound,
    strip_wildcard,
)

if TYPE_CHECKING:
    from shared.models.cve import AffectedProduct


class RecordStatus(StrEnum):
    """The status a CVE record gives to a range of versions"""

    AFFECTED = "affected"
    UNAFFECTED = "unaffected"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class VersionEntry:
    """One `versions` item of a CVE record"""

    status: RecordStatus
    version: str | None = None
    less_than: str | None = None
    less_equal: str | None = None
    version_type: str | None = None


@dataclass(frozen=True)
class ProductVersions:
    """
    The version data of one affected product.

    `default_status` is None when the record has no `defaultStatus`.
    `key` says which product this is, see `product_key`.
    `distribution` marks a distribution's build of some software, as in Red Hat's records: its versions and statuses are about that build, not about upstream releases.
    """

    entries: Sequence[VersionEntry]
    default_status: RecordStatus | None = None
    key: str | None = None
    distribution: bool = False


@dataclass(frozen=True)
class Bound:
    text: str
    inclusive: bool

    @property
    def is_wildcard(self) -> bool:
        return is_wildcard(self.text)


@dataclass(frozen=True)
class VersionRange:
    """
    An interval of versions, a missing bound is unbounded.

    `source` is `parsed` when the range was read from text such as `< 1.2.3`.
    `opaque` marks an entry we don't understand, such as a product name, a version with qualifiers or an ambiguous dash.
    Whether it contains a version is never known, so it can prevent an answer but never give one.
    """

    lower: Bound | None
    upper: Bound | None
    source: Literal["structured", "parsed"] = "structured"
    opaque: bool = False

    @property
    def is_exact(self) -> bool:
        return (
            self.lower is not None
            and self.upper is not None
            and self.lower == self.upper
            and self.lower.inclusive
        )

    def __str__(self) -> str:
        if self.opaque:
            return f"?{self.lower.text if self.lower else ''}"
        if self.lower is not None and self.is_exact:
            return f"={self.lower.text}"
        lower = (
            f"{'[' if self.lower.inclusive else '('}{self.lower.text}"
            if self.lower
            else "(*"
        )
        upper = (
            f"{self.upper.text}{']' if self.upper.inclusive else ')'}"
            if self.upper
            else "*)"
        )
        return f"{lower}, {upper}"


@dataclass(frozen=True)
class EntryRange:
    """One entry of a record and the range it stands for"""

    entry: VersionEntry
    range: VersionRange

    @property
    def status(self) -> RecordStatus:
        return self.entry.status


class NoData(StrEnum):
    """Why an affected product has nothing to compare a version with"""

    DISTRIBUTION = "describes a distribution's build"
    COMMIT_RANGES = "only commit ranges"
    NO_VERSIONS = "no versions"


@dataclass(frozen=True)
class ProductRanges:
    """
    What one affected product says about versions, as `extract_ranges` reads it.

    `ranges` are in the order of the record, which matters: the first one that contains a version decides.
    `default_status` and `key` are those of the product.
    `no_data` is set, and `ranges` is empty, when there is nothing to compare a version with.
    `no_data_entry` is an entry that shows it, if there is one.
    """

    ranges: Sequence[EntryRange]
    default_status: RecordStatus | None = None
    key: str | None = None
    no_data: NoData | None = None
    no_data_entry: VersionEntry | None = None


# Lower bounds and exact versions that carry no information ("from the beginning").
_PLACEHOLDERS = {
    "",
    "0",
    "0.0",
    "0.0.0",
    "*",
    "-",
    "n/a",
    "na",
    "unspecified",
    "unknown",
    "all",
    "all versions",
}
# `6.0.0-6.1.3`, `1.0-1.4`: two dotted versions joined by a dash, a range or a Debian revision.
_DASH_RANGE = re.compile(r"^(?P<lo>\d+(?:\.\d+)+)-(?P<up>\d+(?:\.\d+)+)$")
_V = r"v?\d[0-9A-Za-z.+~_-]*?"
_TEXTUAL: list[tuple[re.Pattern[str], str]] = [
    (re.compile(p, re.IGNORECASE), kind)
    for p, kind in [
        # ">= 2.0, < 2.3", ">=2.0 <2.3", "> 1.0 and <= 2.0"
        (
            rf"^(?P<lop>>=?)\s*(?P<lo>{_V})\s*(?:,|and|&&)?\s*(?P<uop><=?|=<)\s*(?P<up>{_V})$",
            "both_ops",
        ),
        (rf"^==?\s*(?P<lo>{_V})$", "exact"),
        (rf"^(?P<uop><=?|=<)\s*(?P<up>{_V})$", "upper_op"),
        (rf"^(?P<lop>>=?)\s*(?P<lo>{_V})$", "lower_op"),
        # "1.0 through 1.4", "1.0 to 1.4", "1.0 - 1.4", "from 1.0 up to and including 1.4"
        (
            rf"^(?:from\s+)?(?P<lo>{_V})\s+(?:through|thru|to|up to(?: and including)?|-)\s+(?P<up>{_V})$",
            "inclusive",
        ),
        # "from 1.0 before 1.4", "1.0 until 1.4"
        (
            rf"^(?:from\s+)?(?P<lo>{_V})\s+(?:before|until|prior to)\s+(?P<up>{_V})$",
            "exclusive",
        ),
        # "before 1.2.3", "All driver versions prior to 595.91.07 (...)", "versions earlier than 2"
        (
            rf"^(?:all\s+)?(?:\w+\s+)?(?:versions?\s+)?(?:before|prior to|earlier than|below|lower than|older than)\s+(?P<up>{_V})(?:[\s,;(].*)?$",
            "before",
        ),
        # "up to and including 1.2", "through 1.2", "all versions up to 1.2"
        (
            rf"^(?:all\s+)?(?:\w+\s+)?(?:versions?\s+)?(?:up to and including|up to|through|until and including)\s+(?P<up>{_V})(?:[\s,;(].*)?$",
            "through",
        ),
        # "1.2 and earlier", "Versions 1.2.3 and earlier", "All versions 16.20.08 and prior", "1.2 or prior", "595.71.05(All versions prior to and including vGPU 20.1)"
        (
            rf"^(?:all\s+)?(?:versions?\s+)?(?P<up>{_V})\s*(?:and|or|&)\s+(?:earlier|prior|below|lower|older|before)(?:\s.*)?$",
            "through",
        ),
        (
            rf"^(?P<up>{_V})\s*\(\s*all versions prior to and including\b.*\)$",
            "through",
        ),
        # "1.2 and later", "2.0+" (only with nothing else after)
        (
            rf"^(?:versions?\s+)?(?P<lo>{_V})\s*(?:and|or)\s+(?:later|above|newer|higher)$",
            "from",
        ),
    ]
]


def parse_textual_range(text: str) -> VersionRange | None:
    """A range spelled out in `version`, such as `< 1.2.3` or `1.0 through 1.4`"""
    s = " ".join(text.split())
    for pattern, kind in _TEXTUAL:
        m = pattern.match(s)
        if not m:
            continue
        groups = m.groupdict()
        # A full stop after a version ends the sentence: `before 3.0.1a.`
        lo, up = (
            group and group.rstrip(".")
            for group in (groups.get("lo"), groups.get("up"))
        )
        if (lo and parse_bound(lo) is None) or (up and parse_bound(up) is None):
            continue
        match kind:
            case "both_ops":
                assert lo and up
                return VersionRange(
                    Bound(lo, groups["lop"] == ">="),
                    Bound(up, groups["uop"] in ("<=", "=<")),
                    "parsed",
                )
            case "exact":
                assert lo
                return VersionRange(Bound(lo, True), Bound(lo, True), "parsed")
            case "upper_op":
                assert up
                return VersionRange(
                    None, Bound(up, groups["uop"] in ("<=", "=<")), "parsed"
                )
            case "lower_op":
                assert lo
                return VersionRange(Bound(lo, groups["lop"] == ">="), None, "parsed")
            case "inclusive":
                assert lo and up
                return VersionRange(Bound(lo, True), Bound(up, True), "parsed")
            case "exclusive":
                assert lo and up
                return VersionRange(Bound(lo, True), Bound(up, False), "parsed")
            case "before":
                assert up
                return VersionRange(None, Bound(up, False), "parsed")
            case "through":
                assert up
                return VersionRange(None, Bound(up, True), "parsed")
            case "from":
                assert lo
                return VersionRange(Bound(lo, True), None, "parsed")
    return None


def _is_placeholder(text: str | None) -> bool:
    return text is None or text.strip().lower() in _PLACEHOLDERS


def is_git_entry(entry: VersionEntry) -> bool:
    """
    Whether the bounds of an entry are commits, which can't be compared with a package version.
    Some CNAs, as Zabbix, label ranges of release numbers `versionType: "git"`: those are compared.
    """
    texts = (entry.version, entry.less_than, entry.less_equal)
    bounds = [
        b.strip() for b in texts if b and not _is_placeholder(b) and b.strip() != "*"
    ]
    if any(is_commit(b) for b in bounds):
        return True
    if (entry.version_type or "").lower() == "git":
        return any(parse_bound(strip_wildcard(b)) is None for b in bounds)
    return False


def _opaque(text: str) -> VersionRange:
    return VersionRange(Bound(text, True), Bound(text, True), opaque=True)


def interpret(entry: VersionEntry) -> VersionRange | None:
    """
    The range an entry stands for, or None for a placeholder that says nothing about versions, such as `version: "n/a"` without an upper bound.

    A `version` alone is an exact version only if it is a plain version.
    Otherwise it is read as a range if it is spelled like one we know, and is opaque if not.
    A dash between two dotted versions (`6.0.0-6.1.3`) is read as a range in an affected entry, the wider reading, and is opaque otherwise.
    """
    upper_text = entry.less_equal or entry.less_than
    if upper_text is not None and upper_text.strip():
        # Chromium records write `{version: X, lessThan: X, status: affected}` for "< X", which is an empty range.
        # It is only read that way in affected entries, where that widens the range.
        empty = (
            entry.less_equal is None
            and entry.version == upper_text
            and entry.status == RecordStatus.AFFECTED
        )
        lower = (
            None
            if _is_placeholder(entry.version) or empty
            else Bound(entry.version or "", True)
        )
        upper = (
            None
            if upper_text.strip() == "*"
            else Bound(upper_text, entry.less_equal is not None)
        )
        return VersionRange(lower, upper)
    version = (entry.version or "").strip()
    if version == "*":
        return VersionRange(None, None)
    if _is_placeholder(version):
        return None
    if is_wildcard(version):
        if parse_bound(strip_wildcard(version)) is None:
            return _opaque(version)
        return VersionRange(Bound(strip_wildcard(version), True), Bound(version, True))
    if m := _DASH_RANGE.match(version):
        if entry.status != RecordStatus.AFFECTED:
            return _opaque(version)
        return VersionRange(
            Bound(m.group("lo"), True), Bound(m.group("up"), True), "parsed"
        )
    if parse_bound(version) is not None and not re.match(r"^[<>=]", version):
        return VersionRange(Bound(version, True), Bound(version, True))
    if parsed := parse_textual_range(version):
        return parsed
    return _opaque(version)


def extract_ranges(product: ProductVersions) -> ProductRanges:
    """
    The entries of one affected product as ranges of versions.

    An entry that can't be read stays, as an opaque range: it may cover any version, so it has to be able to prevent an answer.
    That includes placeholder entries (`version: "n/a"` and the like, without an upper bound) unless their status is `unaffected`.
    "Affected at unspecified versions" next to real ranges must not let the default or a later entry say unaffected.

    Commit ranges are left out, they describe the same ranges in other coordinates.

    There is nothing to compare a version with, and `no_data` says so, for
    - a distribution's build,
    - a product with nothing but commit ranges,
    - a product with nothing but placeholders, whatever its `defaultStatus`: in practice these are Red Hat's statuses per release, which say nothing about upstream versions.
    """
    if product.distribution:
        return ProductRanges(
            (), product.default_status, product.key, NoData.DISTRIBUTION
        )
    commits = [e for e in product.entries if is_git_entry(e)]
    placeholders: list[VersionEntry] = []
    ranges: list[EntryRange] = []
    has_data = False
    for e in product.entries:
        if is_git_entry(e):
            continue
        r = interpret(e)
        if r is not None:
            ranges.append(EntryRange(e, r))
            has_data = True
            continue
        placeholders.append(e)
        if e.status != RecordStatus.UNAFFECTED:
            ranges.append(EntryRange(e, _opaque(e.version or "")))
    if has_data:
        return ProductRanges(ranges, product.default_status, product.key)
    if commits:
        return ProductRanges(
            (), product.default_status, product.key, NoData.COMMIT_RANGES, commits[0]
        )
    return ProductRanges(
        (),
        product.default_status,
        product.key,
        NoData.NO_VERSIONS,
        placeholders[0] if placeholders else None,
    )


def product_key(
    vendor: str | None, product: str | None, package_name: str | None
) -> str:
    return "\x1f".join(
        (x or "").strip().lower() for x in (vendor, product, package_name)
    )


def is_distribution_product(
    vendor: str | None, product: str | None, collection_url: str | None
) -> bool:
    """Red Hat's records describe its own builds, their `collectionURL` is its package browser."""
    try:
        host = urlsplit(collection_url or "").hostname
    except ValueError:
        host = None
    return host == "access.redhat.com" or (
        (vendor or "").lower() == "red hat"
        and (product or "").lower().startswith("red hat")
    )


def products_from_rows(
    affected_products: Iterable["AffectedProduct"],
) -> list[ProductRanges]:
    """
    The ranges of these affected products.
    Entries are in the order they were created, which is the order they have in the record.
    """
    return [
        extract_ranges(
            ProductVersions(
                entries=[
                    VersionEntry(
                        status=RecordStatus(v.status),
                        version=v.version,
                        less_than=v.less_than,
                        less_equal=v.less_equal,
                        version_type=v.version_type,
                    )
                    for v in sorted(ap.versions.all(), key=lambda v: v.pk)
                ],
                default_status=RecordStatus(ap.default_status)
                if ap.default_status
                else None,
                key=product_key(ap.vendor, ap.product, ap.package_name),
                distribution=is_distribution_product(
                    ap.vendor, ap.product, ap.collection_url
                ),
            )
        )
        for ap in affected_products
    ]
