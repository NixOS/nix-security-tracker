import pytest

from shared.models.cve import AffectedProduct, Version
from shared.versions.classify import (
    Reason,
    Status,
    classify,
    classify_affected_products,
    classify_product,
)
from shared.versions.parsing import parse_package_version
from shared.versions.ranges import (
    Bound,
    NoData,
    ProductRanges,
    ProductVersions,
    RecordStatus,
    VersionEntry,
    VersionRange,
    extract_ranges,
    interpret,
    is_distribution_product,
    parse_textual_range,
)

A = Status.AFFECTED
U = Status.UNAFFECTED
OUT = Status.OUTSIDE_RANGE
K = Status.UNKNOWN


def entry(
    status: Status = A,
    version: str | None = None,
    lt: str | None = None,
    le: str | None = None,
    vt: str | None = None,
) -> VersionEntry:
    return VersionEntry(
        status=RecordStatus(status),
        version=version,
        less_than=lt,
        less_equal=le,
        version_type=vt,
    )


def product(
    *entries: VersionEntry, default: Status | None = None, key: str | None = None
) -> ProductRanges:
    return extract_ranges(
        ProductVersions(
            entries=list(entries),
            default_status=RecordStatus(default) if default else None,
            key=key,
        )
    )


TWO_RANGES = product(
    entry(A, "2.0", lt="2.0.5"), entry(A, "3.0", lt="3.0.2"), default=U
)

# Shape of a Linux kernel CNA record: one product with git ranges, one with semver ranges.
KERNEL_GIT = product(
    entry(A, "1da177e4c3f4", lt="6d4b0c2d3a6f", vt="git"),
    entry(A, "1da177e4c3f4", lt="9a8b7c6d5e4f", vt="git"),
    default=U,
    key="linux",
)
KERNEL_SEMVER = product(
    entry(A, "6.1"),
    entry(U, "0", lt="6.1", vt="semver"),
    entry(U, "6.1.50", le="6.1.*", vt="semver"),
    entry(U, "6.6", le="*", vt="original_commit_for_fix"),
    default=A,
    key="linux",
)

CASES: list[tuple[str, ProductRanges, str | None, Status, Reason]] = [
    # Plain ranges, lower bound honoured (the report's example).
    ("in first range", TWO_RANGES, "2.0.3", A, Reason.ENTRY),
    ("in second range", TWO_RANGES, "3.0.1", A, Reason.ENTRY),
    ("between ranges in the fixed series", TWO_RANGES, "2.0.7", U, Reason.DEFAULT),
    ("between ranges in another series", TWO_RANGES, "2.1.0", OUT, Reason.DEFAULT),
    ("past all ranges", TWO_RANGES, "3.1", U, Reason.DEFAULT),
    (
        "past all ranges and exact versions",
        product(entry(A, "1.0", lt="1.2"), entry(A, "1.2.1"), default=U),
        "1.3",
        U,
        Reason.DEFAULT,
    ),
    (
        "between a range and an exact version",
        product(entry(A, "1.0", lt="1.0.2"), entry(A, "2.0"), default=U),
        "1.5",
        OUT,
        Reason.DEFAULT,
    ),
    (
        "below an open range",
        product(entry(A, "1.0", lt="1.0.2"), entry(A, "2.0", lt="*"), default=U),
        "1.5",
        OUT,
        Reason.DEFAULT,
    ),
    (
        "between ranges in the series of a wildcard",
        product(entry(A, "6.1", le="6.1.*"), entry(A, "6.6", lt="6.6.3"), default=U),
        "6.2.4",
        OUT,
        Reason.DEFAULT,
    ),
    (
        "below an open range in the fixed series",
        product(entry(A, "1.0", lt="1.0.2"), entry(A, "2.0", lt="*"), default=U),
        "1.0.3",
        U,
        Reason.DEFAULT,
    ),
    (
        "between ranges, the fix drops trailing zeros",
        product(entry(A, "1.0", lt="2.0.0"), entry(A, "3.0", lt="3.1"), default=U),
        "2.0",
        U,
        Reason.DEFAULT,
    ),
    (
        "between ranges, single-number versions",
        product(entry(A, "0", lt="157"), entry(A, "170", lt="171"), default=U),
        "160",
        U,
        Reason.DEFAULT,
    ),
    ("below all ranges", TWO_RANGES, "1.9", OUT, Reason.DEFAULT),
    ("upper bound exclusive", TWO_RANGES, "2.0.5", U, Reason.DEFAULT),
    ("lower bound inclusive", TWO_RANGES, "2.0", A, Reason.ENTRY),
    (
        "lessThanOrEqual inclusive",
        product(entry(A, "1.0", le="1.4"), default=U),
        "1.4",
        A,
        Reason.ENTRY,
    ),
    (
        "missing defaultStatus outside affected ranges",
        product(entry(A, "0", lt="1.2")),
        "1.3",
        U,
        Reason.DEFAULT,
    ),
    # Lower bounds meaning "from the beginning".
    *[
        (
            f"lower bound {lower!r}",
            product(entry(A, lower, lt="1.2"), default=U),
            "0.5",
            A,
            Reason.ENTRY,
        )
        for lower in ["0", "0.0.0", "unspecified", "n/a", "*", ""]
    ],
    (
        "lessThan *",
        product(entry(U, "2.570", lt="*"), entry(A, "0", lt="2.570"), default=K),
        "2.600",
        U,
        Reason.ENTRY,
    ),
    # Exact versions, first match wins.
    (
        "exact version",
        product(entry(A, "1.2.3"), default=U),
        "1.2.3",
        A,
        Reason.ENTRY,
    ),
    (
        "exact version miss",
        product(entry(A, "1.2.3"), default=U),
        "1.2.4",
        OUT,
        Reason.DEFAULT,
    ),
    (
        "first entry wins",
        product(entry(U, "1.5"), entry(A, "1.0", lt="2.0"), default=U),
        "1.5",
        U,
        Reason.ENTRY,
    ),
    # Wildcard upper bounds.
    ("kernel stable fixed", KERNEL_SEMVER, "6.1.55", U, Reason.ENTRY),
    ("kernel stable vulnerable", KERNEL_SEMVER, "6.1.20", A, Reason.DEFAULT),
    ("kernel before introduction", KERNEL_SEMVER, "5.15.170", U, Reason.ENTRY),
    ("kernel mainline fixed", KERNEL_SEMVER, "6.12.3", U, Reason.ENTRY),
    ("kernel unfixed series", KERNEL_SEMVER, "6.2.1", A, Reason.DEFAULT),
    (
        "lessThan wildcard covers the series",
        product(entry(U, "2.568.3", lt="2.568.*"), default=A),
        "2.568.9",
        U,
        Reason.ENTRY,
    ),
    (
        "wildcard excludes next series pre-release",
        product(entry(U, "6.1.50", le="6.1.*"), default=A),
        "6.2rc1",
        A,
        Reason.DEFAULT,
    ),
    (
        "exact wildcard",
        product(entry(A, "4.2.*"), default=U),
        "4.2.7",
        A,
        Reason.ENTRY,
    ),
    # Git ranges are never a false "unaffected".
    ("git only", KERNEL_GIT, "6.1.20", K, Reason.UNDECIDABLE),
    (
        "unlabelled commit hash bound",
        product(
            entry(A, "0", lt="f72cf46f601efb2a0618c3814cc2f61380b38930"), default=U
        ),
        "1.0",
        K,
        Reason.UNDECIDABLE,
    ),
    (
        "versionType git with release numbers (Zabbix)",
        product(
            entry(A, "6.0.0", le="6.0.47", vt="git"),
            default=K,
        ),
        "6.0.46",
        A,
        Reason.ENTRY,
    ),
    (
        "Chromium empty range means below the bound",
        product(entry(A, "155.0.8059.39", lt="155.0.8059.39")),
        "155.0.8059.20",
        A,
        Reason.ENTRY,
    ),
    (
        "versionless product listed as unaffected",
        product(default=U),
        "1.0",
        K,
        Reason.NO_DATA,
    ),
    (
        "git entries ignored next to semver ones",
        product(
            entry(A, "abc1234def", lt="def5678abc", vt="git"),
            entry(A, "1.0", lt="1.4", vt="semver"),
            default=U,
        ),
        "1.5",
        U,
        Reason.DEFAULT,
    ),
    # Textual ranges in `version` (#1449).
    *[
        (
            f"textual {text!r} {pkg}",
            product(entry(A, text), default=U),
            pkg,
            status,
            reason,
        )
        for text, pkg, status, reason in [
            ("< 1.2.3", "1.2.2", A, Reason.ENTRY),
            ("< 1.2.3", "1.2.3", U, Reason.DEFAULT),
            ("<= 1.2", "1.2", A, Reason.ENTRY),
            ("before 1.2.3", "1.2.3", U, Reason.DEFAULT),
            ("before 1.2.3.", "1.2.3", U, Reason.DEFAULT),
            ("prior to 1.2.3", "1.1", A, Reason.ENTRY),
            ("1.0 through 1.4", "1.4", A, Reason.ENTRY),
            ("1.0 through 1.4", "0.9", OUT, Reason.DEFAULT),
            (">= 2.0, < 2.3", "2.2.9", A, Reason.ENTRY),
            (">= 2.0, < 2.3", "1.9", OUT, Reason.DEFAULT),
            (
                "All driver versions prior to 580.178.04",
                "580.95.05",
                A,
                Reason.ENTRY,
            ),
            ("Versions 1.2.3 and earlier", "1.2.4", U, Reason.DEFAULT),
            ("= 2.4.0", "2.4.0", A, Reason.ENTRY),
            ("= 2.4.0", "2.4.1", OUT, Reason.DEFAULT),
        ]
    ],
    # Unparseable data.
    (
        "product name as version",
        product(entry(A, "WSA8845H"), default=U),
        "1.0",
        K,
        Reason.UNDECIDABLE,
    ),
    (
        "unparseable entry with the default's status is harmless",
        product(entry(U, "WSA8845H"), entry(A, "0", lt="1.0"), default=U),
        "1.5",
        U,
        Reason.DEFAULT,
    ),
    (
        "unparseable package version",
        TWO_RANGES,
        "5aff249fdc119caa1464af9405259799b4f69d8b",
        K,
        Reason.UNDECIDABLE,
    ),
    ("empty package version", TWO_RANGES, "", K, Reason.UNDECIDABLE),
    ("missing package version", TWO_RANGES, None, K, Reason.UNDECIDABLE),
    (
        "unparseable package version, all versions affected",
        product(entry(A, "0", lt="*"), default=U),
        "not a version",
        A,
        Reason.ENTRY,
    ),
    (
        "missing package version, all versions affected",
        product(entry(A, "*"), default=U),
        None,
        A,
        Reason.ENTRY,
    ),
    (
        "unparseable package version, affected either way",
        product(entry(A, "1.0", lt="2.0"), default=A),
        "not a version",
        A,
        Reason.DEFAULT,
    ),
    (
        "unparseable bound",
        product(entry(A, "0", lt="not a version")),
        "1.0.0",
        K,
        Reason.UNDECIDABLE,
    ),
    # Nothing is listed as affected.
    (
        "only unaffected versions listed",
        product(entry(U, "1.0", lt="2.0"), default=U),
        "3.0",
        U,
        Reason.DEFAULT,
    ),
    # No usable version data.
    ("no entries", product(), "1.0", K, Reason.NO_DATA),
    ("placeholder only", product(entry(A, "n/a")), "1.0", K, Reason.NO_DATA),
    (
        "defaultStatus only",
        product(default=A),
        "1.0",
        K,
        Reason.NO_DATA,
    ),
    (
        "distribution build",
        extract_ranges(
            ProductVersions(
                [entry(U, "2.14.3-2.1.hum1", lt="*", vt="rpm")],
                default_status=RecordStatus.AFFECTED,
                distribution=True,
            )
        ),
        "2.14.3",
        K,
        Reason.NO_DATA,
    ),
    (
        "parenthesised comment in bounds",
        product(
            entry(
                A, "15.64.0 (Legacy Windows 7 & 8)", lt="15.64.8 (Legacy Windows 7 & 8)"
            ),
            default=U,
        ),
        "3.93.0",
        OUT,
        Reason.DEFAULT,
    ),
    (
        "all versions",
        product(entry(A, "*"), default=U),
        "1.0",
        A,
        Reason.ENTRY,
    ),
    # nixpkgs version shapes.
    (
        "unstable after the fix",
        product(entry(A, "2.0", lt="2.0.5"), default=U),
        "2.0.5-unstable-2026-01-02",
        U,
        Reason.DEFAULT,
    ),
    (
        "unstable below a later range is undecidable",
        TWO_RANGES,
        "2.0.5-unstable-2026-01-02",
        K,
        Reason.UNDECIDABLE,
    ),
    (
        "unstable inside a range is undecidable",
        TWO_RANGES,
        "2.0.4-unstable-2026-01-02",
        K,
        Reason.UNDECIDABLE,
    ),
    (
        "unstable from zero is undecidable",
        product(entry(A, "0", lt="1.2"), default=U),
        "0-unstable-2026-01-02",
        K,
        Reason.UNDECIDABLE,
    ),
    (
        "unstable from zero against an open range",
        product(entry(A, "0", lt="*"), default=U),
        "0-unstable-2026-01-02",
        A,
        Reason.ENTRY,
    ),
    (
        "unstable is past its base release",
        product(entry(A, "1.2.3"), default=U),
        "1.2.3-unstable-2026-01-02",
        OUT,
        Reason.DEFAULT,
    ),
    (
        "tree-sitter style snapshot",
        product(entry(A, "0", lt="0.3.0"), default=U),
        "0.3.0+unstable20260416",
        U,
        Reason.DEFAULT,
    ),
    (
        "nixpkgs suffix at the bound is undecidable",
        product(entry(A, "1.0", le="1.16.2"), default=U),
        "1.16.2-envoy",
        K,
        Reason.UNDECIDABLE,
    ),
    (
        "nixpkgs suffix away from the bound",
        product(entry(A, "1.0", le="1.16.3"), default=U),
        "1.16.2-envoy",
        A,
        Reason.ENTRY,
    ),
    (
        "numeric revision at the bound is undecidable",
        product(entry(A, "0", le="2.1.5"), default=U),
        "2.1.5-1",
        K,
        Reason.UNDECIDABLE,
    ),
    (
        "revisions on both sides compare",
        product(entry(A, "7.0.0-0", lt="7.1.2-32"), default=U),
        "7.1.2-34",
        U,
        Reason.DEFAULT,
    ),
    (
        "portable release at the bound is undecidable",
        product(entry(A, "0", le="9.8"), default=U),
        "9.8p1",
        K,
        Reason.UNDECIDABLE,
    ),
    (
        "post release far below the bound",
        product(entry(A, "0", lt="1.4.0"), default=U),
        "1.0.0.post0",
        A,
        Reason.ENTRY,
    ),
    (
        "OpenSSL double-letter bound",
        product(entry(A, "1.1.1", lt="1.1.1zj"), default=U),
        "1.1.1w",
        A,
        Reason.ENTRY,
    ),
    (
        "OpenSSL letter release",
        product(entry(A, "1.1.1", lt="1.1.1w"), default=U),
        "1.1.1w",
        U,
        Reason.DEFAULT,
    ),
    (
        "esr suffix",
        product(entry(A, "0", lt="140.17"), default=U),
        "140.17.0esr",
        U,
        Reason.DEFAULT,
    ),
    # Pre-releases: whether one of the fixed version has the fix can't be read from the record.
    (
        "pre-release of the fixed version",
        product(entry(A, "0", lt="2.3"), default=U),
        "2.3rc1",
        K,
        Reason.UNDECIDABLE,
    ),
    (
        "pre-release of an earlier version",
        product(entry(A, "0", lt="2.3"), default=U),
        "2.2rc1",
        A,
        Reason.ENTRY,
    ),
    (
        "pre-release of a later version",
        product(entry(A, "0", lt="2.3"), default=U),
        "2.4rc1",
        U,
        Reason.DEFAULT,
    ),
    (
        "pre-release of the last affected version",
        product(entry(A, "0", le="2.3"), default=U),
        "2.3rc1",
        A,
        Reason.ENTRY,
    ),
    (
        "pre-release of the first affected version",
        product(entry(A, "2.3", lt="2.5"), default=U),
        "2.3rc1",
        K,
        Reason.UNDECIDABLE,
    ),
    (
        "pre-release of an affected exact version",
        product(entry(A, "2.3"), default=U),
        "2.3rc1",
        K,
        Reason.UNDECIDABLE,
    ),
    (
        "pre-release against a pre-release bound",
        product(entry(A, "0", lt="2.3rc2"), default=U),
        "2.3rc1",
        A,
        Reason.ENTRY,
    ),
    (
        "release against a pre-release bound",
        product(entry(A, "0", lt="2.3rc2"), default=U),
        "2.3",
        U,
        Reason.DEFAULT,
    ),
    (
        "kernel release candidate of the fixed mainline version",
        KERNEL_SEMVER,
        "6.6-rc3",
        K,
        Reason.UNDECIDABLE,
    ),
]


# One affected range in a record without `defaultStatus`.
SINGLE_RANGE_CASES: list[tuple[VersionEntry, str | None, Status]] = [
    (entry(A, le="1.5.0"), "1.4.0", A),
    (entry(A, le="1.5.0"), "1.5.0", A),
    (entry(A, le="1.5.0"), "1.6.0", U),
    (entry(A, lt="1.5.0"), "1.4.0", A),
    (entry(A, lt="1.5.0"), "1.5.0", U),
    # String comparison would order this wrong.
    (entry(A, lt="1.10"), "1.9", A),
    # OpenSSH and OpenSSL style suffixes are patch releases, not pre-releases.
    (entry(A, le="9.8"), "9.8p1", K),
    (entry(A, lt="1.1.1w"), "1.1.1", A),
    (entry(A, lt="1.1.1w"), "1.1.1w", U),
    # Chromium-family bounds are four-part and must compare in the last component.
    (entry(A, lt="152.0.7977.82"), "152.0.7977.60", A),
    (entry(A, lt="152.0.7977.82"), "152.0.7977.82", U),
    # Revisions compare as numbers.
    (entry(A, lt="3.0.2-r10"), "3.0.2-r2", A),
    (entry(A, lt="v19.24.9"), "1.2.0", A),
    (entry(A, lt="1.5.0"), "v1.4.0", A),
    (entry(A, lt="0.8.0.4"), "0.8.0_3", A),
    (entry(A, lt="0.8.0.3"), "0.8.0_3", U),
    (entry(A, lt="1.5.0"), "not a version", K),
    (entry(A, lt="1.5.0"), "unstable-2026-01-01", K),
    (entry(A, lt="not a version"), "1.0.0", K),
    (entry(A, "1.5.0"), "1.5.0", A),
    # A list of exact versions doesn't say anything about the others.
    (entry(A, "1.5.0"), "1.4.0", K),
    (entry(A, le="*"), "any-version", A),
    (entry(A, lt="*"), "any-version", A),
    (entry(A, "*"), "any-version", A),
    (entry(A, "1.0.0"), "", K),
    (entry(A, "1.0.0"), None, K),
]


@pytest.mark.parametrize("version_entry, version, status", SINGLE_RANGE_CASES)
def test_single_affected_range(
    version_entry: VersionEntry, version: str | None, status: Status
) -> None:
    result = classify_product(version, product(version_entry))
    assert result.status == status, result.detail


@pytest.mark.parametrize(
    "prod, version, status, reason",
    [c[1:] for c in CASES],
    ids=[c[0] for c in CASES],
)
def test_classify_product(
    prod: ProductRanges, version: str | None, status: Status, reason: Reason
) -> None:
    result = classify_product(version, prod)
    assert (result.status, result.reason) == (status, reason), result.detail


def test_extract_ranges() -> None:
    """The entries become ranges in the order of the record, and those that can't be read stay."""
    prod = product(
        entry(U, "1.5"),
        entry(A, "1.0", lt="2.0"),
        entry(A, "1da177e4c3f4", lt="6d4b0c2d3a6f", vt="git"),
        entry(A, "n/a"),
        entry(U, "n/a"),
        entry(A, "< 3.0"),
        entry(A, "the old firmware"),
        default=U,
    )
    assert [(str(r.range), r.status) for r in prod.ranges] == [
        ("=1.5", U),
        ("[1.0, 2.0)", A),
        ("?n/a", A),
        ("(*, 3.0)", A),
        ("?the old firmware", A),
    ]
    assert (prod.default_status, prod.no_data) == (U, None)


def test_extract_ranges_without_data() -> None:
    assert KERNEL_GIT.no_data == NoData.COMMIT_RANGES
    assert KERNEL_GIT.no_data_entry is not None
    assert KERNEL_GIT.ranges == ()
    placeholders = product(entry(A, "n/a"), entry(U, "unspecified"), default=A)
    assert (placeholders.no_data, placeholders.ranges) == (NoData.NO_VERSIONS, ())
    assert product(default=A).no_data == NoData.NO_VERSIONS
    build = extract_ranges(ProductVersions([entry(A, "1.0")], distribution=True))
    assert (build.no_data, build.ranges) == (NoData.DISTRIBUTION, ())


@pytest.mark.parametrize(
    "vendor, product_name, collection_url, expected",
    [
        (
            "Red Hat",
            "Red Hat Enterprise Linux 10",
            "https://access.redhat.com/downloads/content/package-browser/",
            True,
        ),
        ("Red Hat", "Red Hat Enterprise Linux 10", None, True),
        ("X.Org", "xorg-server", "https://access.redhat.com/downloads/", True),
        # The host decides, not the text of the URL.
        ("X.Org", "xorg-server", "https://example.org/access.redhat.com/", False),
        ("X.Org", "xorg-server", "https://access.redhat.com.example.org/", False),
        ("X.Org", "xorg-server", "http://[not a url", False),
        ("Red Hat", "Keycloak", "https://github.com/keycloak/keycloak", False),
    ],
)
def test_is_distribution_product(
    vendor: str, product_name: str, collection_url: str | None, expected: bool
) -> None:
    assert is_distribution_product(vendor, product_name, collection_url) is expected


def test_deciding_entry_is_reported() -> None:
    result = classify_product("2.0.3", TWO_RANGES)
    assert result.entry == TWO_RANGES.ranges[0].entry
    assert str(result.range) == "[2.0, 2.0.5)"
    result = classify_product("2.1.0", TWO_RANGES)
    assert result.entry is None
    assert result.detail == "2.1.0 outside [2.0, 2.0.5), [3.0, 3.0.2)"


def test_textual_range_is_marked_parsed() -> None:
    upper = Bound("1.2.3", inclusive=False)
    assert interpret(entry(A, "< 1.2.3")) == VersionRange(None, upper, "parsed")
    assert interpret(entry(A, "0", lt="1.2.3")) == VersionRange(None, upper)


@pytest.mark.parametrize(
    "text, expected",
    [
        ("< 1.2.3", "(*, 1.2.3)"),
        ("<= 1.2", "(*, 1.2]"),
        ("=< 1.2", "(*, 1.2]"),
        (">= 2.0", "[2.0, *)"),
        ("before 1.2.3", "(*, 1.2.3)"),
        ("before 1.2.3.", "(*, 1.2.3)"),
        ("1.0 through 1.4.", "[1.0, 1.4]"),
        ("prior to 1.2.3", "(*, 1.2.3)"),
        ("1.0 through 1.4", "[1.0, 1.4]"),
        (">= 2.0, < 2.3", "[2.0, 2.3)"),
        (">=2.0 <2.3", "[2.0, 2.3)"),
        ("= 2.4.0", "=2.4.0"),
        ("==2.4", "=2.4"),
        (">= 4.0.0-canary.0, < 4.0.0-canary.34", "[4.0.0-canary.0, 4.0.0-canary.34)"),
        (
            "All driver versions prior to 582.78 Only GPUs based on Maxwell",
            "(*, 582.78)",
        ),
        ("595.71.05(All versions prior to and including vGPU 20.1)", "(*, 595.71.05]"),
        ("1.2.3 and earlier", "(*, 1.2.3]"),
        ("1.2 or later", "[1.2, *)"),
        ("WSA8845H", None),
        ("Snapdragon 8 Elite", None),
        ("1.2.3", None),
    ],
)
def test_parse_textual_range(text: str, expected: str | None) -> None:
    parsed = parse_textual_range(text)
    assert (str(parsed) if parsed else None) == expected


@pytest.mark.parametrize(
    "version, base, kind, snapshot",
    [
        ("1.2.3", "1.2.3", "", False),
        ("0-unstable-2026-01-02", "0", "", True),
        ("1.2.3-unstable-2026-01-02", "1.2.3", "", True),
        ("0+unstable20250423", "0", "", True),
        ("0.0.0+rev=68fd0d8", "0", "", True),
        ("1.16.2-envoy", "1.16.2-envoy", "other", False),
        ("1.2.3+matrix.1", "1.2.3", "", False),
        ("140.17.0esr", "140.17", "", False),
        ("v2.0", "2", "", False),
        ("2.3rc1", "2.3~rc.1", "pre", False),
        ("1.0.0-beta-2", "1~beta.2", "pre", False),
        ("1.0.0-RC1", "1~rc.1", "pre", False),
        ("1.0.0b1", "1~b.1", "pre", False),
        ("2.1.5-1", "2.1.5-1", "rev", False),
        ("6.30.223.271-59-5.10.270", "6.30.223.271-59-5.10.270", "rev", False),
    ],
)
def test_parse_package_version(
    version: str, base: str, kind: str, snapshot: bool
) -> None:
    parsed = parse_package_version(version)
    assert parsed is not None
    assert (parsed.base.text, parsed.base.kind, parsed.snapshot) == (
        base,
        kind,
        snapshot,
    )


@pytest.mark.parametrize(
    "version", ["", "5aff249fdc119caa1464af9405259799b4f69d8b", "unknown"]
)
def test_parse_package_version_rejects(version: str) -> None:
    assert parse_package_version(version) is None


def test_ranges_of_other_products_do_not_leak() -> None:
    # It is not known which of the products the package is.
    foo = product(entry(A, "0", lt="1.0"), default=U, key="foo")
    server = product(entry(A, "0", lt="3.0"), default=U, key="foo-server")
    assert classify("2.0", [foo]).status == U
    assert classify("2.0", [foo, server]).status == A


@pytest.mark.parametrize(
    "statuses, expected",
    [
        ([U, U], U),
        ([U, A], A),
        ([U, K], K),
        ([K, A], A),
        ([U, OUT], OUT),
        ([OUT, K], K),
        ([OUT, A], A),
    ],
)
def test_combination_across_products(statuses: list[Status], expected: Status) -> None:
    by_status = {
        A: product(entry(A, "1.0"), default=U),
        U: product(entry(U, "1.0"), default=A),
        K: product(entry(K, "1.0"), default=U),
        OUT: product(entry(A, "2.0"), default=U),
    }
    products = [by_status[s] for s in statuses]
    assert classify("1.0", products).status == expected
    assert classify("1.0", products[::-1]).status == expected


def test_abstention_of_other_product_is_unknown() -> None:
    known = product(entry(A, "0", lt="1.0"), default=U, key="a")
    no_data = product(entry(A, "n/a"), key="b")
    result = classify("2.0", [known, no_data])
    assert (result.status, result.reason) == (K, Reason.NO_DATA)


def test_same_product_git_and_semver() -> None:
    result = classify("6.1.55", [KERNEL_GIT, KERNEL_SEMVER])
    assert (result.status, result.reason) == (U, Reason.ENTRY)
    result = classify("6.1.20", [KERNEL_GIT, KERNEL_SEMVER])
    assert (result.status, result.reason) == (A, Reason.DEFAULT)


def test_same_key_does_not_hide_undecidable_ranges() -> None:
    # Two version lines under one product name.
    # A snapshot that may be inside one of them stays unknown, though the other line says unaffected.
    line_a = product(entry(A, "0", lt="11.00.00"), default=U, key="eld")
    line_b = product(entry(A, "0", lt="1.1.54"), default=U, key="eld")
    result = classify("2.0-unstable-2025-04-16", [line_a, line_b])
    assert (result.status, result.reason) == (K, Reason.UNDECIDABLE)


def test_no_products() -> None:
    assert classify("1.0", []).reason == Reason.NO_DATA


def test_absent_default_is_inferred_from_affected_ranges() -> None:
    prod = product(entry(A, "1.0", lt="1.2"))
    past = classify_product("1.3", prod)
    assert (past.status, past.reason, past.inferred) == (U, Reason.DEFAULT, True)
    before = classify_product("0.9", prod)
    assert (before.status, before.reason, before.inferred) == (
        OUT,
        Reason.DEFAULT,
        True,
    )


@pytest.mark.parametrize(
    "prod",
    [
        # An explicit defaultStatus is never overridden.
        product(entry(A, "0", lt="1.2"), default=K),
        # Lists of exact versions name tested versions, not the whole affected set.
        product(entry(A, "1.0"), entry(A, "1.1")),
        # An unaffected or unknown entry means the record is not a list of affected ranges.
        product(entry(A, "0", lt="1.2"), entry(K, "2.0", lt="3.0")),
    ],
)
def test_absent_default_not_inferred(prod: ProductRanges) -> None:
    result = classify_product("1.5", prod)
    assert (result.status, result.inferred) == (K, False)


def test_inference_does_not_hide_undecidable_entries() -> None:
    prod = product(entry(A, "2.0", lt="2.0.5"), entry(A, "3.0", lt="3.0.2"))
    result = classify_product("2.0.5-unstable-2026-01-02", prod)
    assert (result.status, result.reason) == (K, Reason.UNDECIDABLE)


@pytest.mark.django_db
def test_classify_affected_product_rows() -> None:
    def make(product: str, default_status: str, **fields: str) -> AffectedProduct:
        ap = AffectedProduct.objects.create(
            vendor="acme", product=product, default_status=default_status
        )
        ap.versions.add(Version.objects.create(status="affected", **fields))
        return ap

    a = make("a", "unaffected", version="2.0", less_than="2.0.5")
    b = make("b", "unaffected", version="3.0", less_than="3.0.2")
    result = classify_affected_products("2.0.6", [a])
    assert (result.status, result.reason) == (U, Reason.DEFAULT)
    assert classify_affected_products("1.0", [a]).status == OUT
    assert classify_affected_products("3.0.1", [a, b]).status == A
    assert classify_affected_products("3.0.2", [a, b]).status == U
    c = make("c", "unknown", version="2.0", less_than="2.0.5")
    assert classify_affected_products("2.0.6", [c]).status == K


@pytest.mark.django_db
def test_rows_without_default_status() -> None:
    ap = AffectedProduct.objects.create(product="a", default_status=None)
    ap.versions.add(
        Version.objects.create(status="affected", version="2.0", less_than="2.0.5")
    )
    result = classify_affected_products("2.0.6", [ap])
    assert (result.status, result.inferred) == (U, True)
    assert classify_affected_products("1.0", [ap]).status == OUT


@pytest.mark.django_db
def test_rows_are_read_in_record_order() -> None:
    ap = AffectedProduct.objects.create(product="a", default_status="unknown")
    first = Version.objects.create(status="unaffected", version="1.5")
    second = Version.objects.create(status="affected", version="1.0", less_than="2.0")
    ap.versions.add(second, first)
    assert classify_affected_products("1.5", [ap]).status == U


# Answers that must never be "unaffected"


@pytest.mark.parametrize(
    "text, expected",
    [
        ("1.50.5 or earlier", "(*, 1.50.5]"),
        ("1.2.3 and earlier", "(*, 1.2.3]"),
        ("12.0.33 and older", "(*, 12.0.33]"),
        ("1.2.4 and below", "(*, 1.2.4]"),
        ("1.2 or later", "[1.2, *)"),
        ("595.71.05(All versions prior to and including vGPU 20.1)", "(*, 595.71.05]"),
        ("6.0.0-6.1.3", "[6.0.0, 6.1.3]"),
        ("1.0-1.4", "[1.0, 1.4]"),
    ],
)
def test_interpret_textual_version(text: str, expected: str) -> None:
    """Through `interpret`, which is what the classifier uses, not the parser alone."""
    assert str(interpret(entry(A, text))) == expected


@pytest.mark.parametrize(
    "text, version",
    [
        ("1.50.5 or earlier", "1.50.4"),
        ("595.71.05(All versions prior to and including vGPU 20.1)", "595.58.03"),
        ("1.2 or later", "1.3"),
        ("1.2.4 and below", "1.2.3"),
        ("6.0.0-6.1.3", "6.1.0"),
        ("1.0-1.4", "1.2"),
    ],
)
def test_textual_affected_with_default_unaffected(text: str, version: str) -> None:
    c = classify_product(version, product(entry(A, text), default=U))
    assert c.status == A, c


@pytest.mark.parametrize(
    "version, fix",
    [
        ("1.0.0-beta-2", "1.0.0"),
        ("1.0.0-rc-1", "1.0.0"),
        ("1.0.0-RC1", "1.0.0"),
        ("1.0.0-Beta1", "1.0.0"),
        ("7.5.0-preview.2", "7.5.0"),
        ("1.0.0b1", "1.0.0"),
        ("1.0.0a3", "1.0.0"),
        ("1.0.0.beta.2", "1.0.0"),
        ("1.0.0-alpha", "1.0.0"),
        ("2.0.0-M3", "2.0.0"),
        ("1.50.0-next.2", "1.50.0"),
        ("1.0-SNAPSHOT", "1.0"),
    ],
)
def test_prerelease_of_fixed_version_is_recognised(version: str, fix: str) -> None:
    """Read as the release it would be unaffected."""
    c = classify_product(version, product(entry(A, "0", lt=fix), default=U))
    assert c.status == K, c
    c = classify_product(version, product(entry(A, "0", le=fix), default=U))
    assert c.status == A, c


@pytest.mark.parametrize(
    "lower, version",
    [
        # A pre-release lower bound must not exclude the release it precedes.
        ("5.0.0-RC1", "5.0.0"),
        ("1.50.0-next.0", "1.50.0"),
        ("2026.7.0-latest", "2026.7.0"),
    ],
)
def test_decorated_lower_bound_not_excluding(lower: str, version: str) -> None:
    c = classify_product(version, product(entry(A, lower, lt="9999"), default=U))
    assert c.status not in (U, OUT), c


@pytest.mark.parametrize(
    "prod, version, status",
    [
        (product(entry(A, "0", le="5.4"), default=U), "5.4.0", A),
        (product(entry(A, "2.0"), default=U), "2.0.0", A),
        (product(entry(A, "3.1.0"), default=U), "3.1", A),
        # The safe direction: 1.2 is the fix.
        (product(entry(A, "0", lt="1.2.0"), default=U), "1.2", U),
        (product(entry(A, "0", lt="1.2"), default=U), "1.2.0", U),
    ],
)
def test_trailing_zero(prod: ProductRanges, version: str, status: Status) -> None:
    assert classify_product(version, prod).status == status


# Real strings from the corpus records that are not plain versions and have no known range shape.
OPAQUE_STRINGS = [
    "1.18 RTM2",
    "3.3 Patch 2",
    "3.1.0 p1",
    "11.5(1)",
    "12.1(1)SR1",
    "10.3(4a)",
    "1.46.1, 1.45.5, 1.43.10",
    "11.1 build 1012",
    "26.0.0 Interim Fix 001",
    "13.1.37.279 FIPS and NDcPP",
    "Patch version 10.2.4 and later",
    "SMR Sep-2026 Release in Android 14, 15, 16, 17",
    "Snapdragon 8 Elite Gen 5",
    "WSA8845H",
    "SAPSCORE 136",
    'Abril patch "20260402"',
    "Zurich Patch 10 Hot Fix 3b",
    "12.1.3 FP1",
    "2026/9/20",
    "< 26.2.5 (Windows)",
]
# Range words inside a bound field have no defined meaning there.
OPAQUE_BOUNDS = [
    "5.36.00.00 or later",
    "26.07.03 or later",
    "1.50.5 or earlier",
    "< 1.2",
]
VERSIONS = [
    "0.1",
    "1.0",
    "1.18",
    "3.3",
    "5.36",
    "10.2.4",
    "11.5",
    "12.1.3",
    "26.07.03",
    "99",
]


def _opaque_entry(status: Status, text: str, field: str) -> VersionEntry:
    if field == "version":
        return entry(status, text)
    if field == "lt":
        return entry(status, "0", lt=text)
    return entry(status, "0", le=text)


@pytest.mark.parametrize(
    "text, field",
    [(t, f) for t in OPAQUE_STRINGS for f in ("version", "lt", "le")]
    + [(t, f) for t in OPAQUE_BOUNDS for f in ("lt", "le")],
)
def test_opaque_entries_never_give_unaffected(text: str, field: str) -> None:
    """An entry the classifier does not understand never makes a version unaffected or outside the range."""
    affected = _opaque_entry(A, text, field)
    products = [
        # Not covered by the default.
        product(affected, default=U),
        # Not covered by the inference from affected ranges.
        product(affected, entry(A, "0", lt="0.5")),
        # Not covered by a later unaffected entry.
        product(affected, entry(U, "0", lt="*"), default=A),
    ]
    for prod in products:
        for version in VERSIONS:
            assert classify_product(version, prod).status not in (U, OUT), (
                prod,
                version,
            )
    # An opaque unaffected entry gives nothing either.
    unaffected = product(_opaque_entry(U, text, field), default=A)
    for version in VERSIONS:
        assert classify_product(version, unaffected).status not in (U, OUT), version


@pytest.mark.parametrize("placeholder", ["n/a", "unspecified", "0", "-"])
def test_affected_placeholder_blocks_unaffected(placeholder: str) -> None:
    prod = product(entry(A, placeholder), entry(A, "1.0", lt="2.0"), default=U)
    assert classify_product("3.0", prod).status == K
    assert classify_product("0.5", prod).status == K
    assert classify_product("1.5", prod).status == A


def test_chromium_empty_range_only_for_affected() -> None:
    prod = product(entry(U, "155.0.8059.39", lt="155.0.8059.39"), default=A)
    assert classify_product("150.0", prod).status == A


@pytest.mark.parametrize(
    "text",
    [
        "9.1.0.37 LTS",
        "9.3.5.1 CD",
        "14.7.48855 (Windows)",
        "15.64.0 (Legacy Windows 7 & 8)",
        "v1.36.0",
        "4.1.133.Final",
    ],
)
def test_plain_versions_with_benign_decoration(text: str) -> None:
    r = interpret(entry(A, text))
    assert r is not None and r.is_exact and not r.opaque, r
