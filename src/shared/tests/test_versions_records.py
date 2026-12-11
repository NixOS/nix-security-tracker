"""
The classifier on `affected` entries of real CVE records, cut down to what it reads.
"""

from typing import Any

import pytest

from shared.fetchers import make_affected_product
from shared.versions.classify import Status, classify, classify_affected_products
from shared.versions.ranges import (
    ProductRanges,
    ProductVersions,
    RecordStatus,
    VersionEntry,
    extract_ranges,
    is_distribution_product,
    product_key,
)

A = Status.AFFECTED
U = Status.UNAFFECTED
OUT = Status.OUTSIDE_RANGE
K = Status.UNKNOWN


def product(affected: dict[str, Any]) -> ProductRanges:
    """As ingestion and `products_from_rows` read an `affected` entry"""
    default_status = affected.get("defaultStatus")
    return extract_ranges(
        ProductVersions(
            entries=[
                VersionEntry(
                    status=RecordStatus(v.get("status", "unknown")),
                    version=v.get("version"),
                    less_than=v.get("lessThan"),
                    less_equal=v.get("lessThanOrEqual"),
                    version_type=v.get("versionType"),
                )
                for v in affected.get("versions", [])
            ],
            default_status=RecordStatus(default_status) if default_status else None,
            key=product_key(
                affected.get("vendor"),
                affected.get("product"),
                affected.get("packageName"),
            ),
            distribution=is_distribution_product(
                affected.get("vendor"),
                affected.get("product"),
                affected.get("collectionURL"),
            ),
        )
    )


# CVE, its affected products, and what they say about some versions
RECORDS: list[tuple[str, list[dict[str, Any]], list[tuple[str, Status]]]] = [
    # GitLab: one range per supported series
    (
        "CVE-2026-84739",
        [
            {
                "vendor": "GitLab",
                "product": "GitLab",
                "defaultStatus": "unaffected",
                "versions": [
                    {"version": "13.11", "lessThan": "19.2.7", "status": "affected"},
                    {"version": "19.3", "lessThan": "19.3.3", "status": "affected"},
                    {"version": "19.4", "lessThan": "19.4.1", "status": "affected"},
                ],
            }
        ],
        [
            ("19.3.2", A),
            ("19.3.3", U),
            ("19.2.7", U),
            ("19.4.0", A),
            ("19.5.0", U),
            ("13.10.0", OUT),
        ],
    ),
    # Mattermost: inclusive ranges, and the first fixed version of each series as an exact entry
    (
        "CVE-2026-8821",
        [
            {
                "vendor": "Mattermost",
                "product": "Mattermost",
                "defaultStatus": "unaffected",
                "versions": [
                    {
                        "version": "11.9.0",
                        "lessThanOrEqual": "11.9.0",
                        "status": "affected",
                    },
                    {
                        "version": "11.8.0",
                        "lessThanOrEqual": "11.8.4",
                        "status": "affected",
                    },
                    {
                        "version": "11.7.0",
                        "lessThanOrEqual": "11.7.7",
                        "status": "affected",
                    },
                    {
                        "version": "10.11.0",
                        "lessThanOrEqual": "10.11.22",
                        "status": "affected",
                    },
                    {"version": "11.10.0", "status": "unaffected"},
                    {"version": "11.9.1", "status": "unaffected"},
                    {"version": "11.8.5", "status": "unaffected"},
                    {"version": "11.7.8", "status": "unaffected"},
                    {"version": "10.11.23", "status": "unaffected"},
                ],
            }
        ],
        [
            ("11.7.7", A),
            ("11.7.8", U),
            ("11.7.14", U),
            ("11.9.0", A),
            ("12.0.1", U),
            ("10.10.5", OUT),
        ],
    ),
    # OpenSSL: 3.2 is past its end of life and in no range
    (
        "CVE-2026-75805",
        [
            {
                "vendor": "OpenSSL",
                "product": "OpenSSL",
                "defaultStatus": "unaffected",
                "versions": [
                    {"version": "4.0.0", "lessThan": "4.0.3", "status": "affected"},
                    {"version": "3.6.0", "lessThan": "3.6.5", "status": "affected"},
                    {"version": "3.5.0", "lessThan": "3.5.9", "status": "affected"},
                    {"version": "3.4.0", "lessThan": "3.4.8", "status": "affected"},
                    {"version": "3.0.0", "lessThan": "3.0.23", "status": "affected"},
                ],
            }
        ],
        [
            ("3.5.8", A),
            ("3.5.9", U),
            ("3.6.5", U),
            ("4.0.3", U),
            ("3.2.0", OUT),
            ("1.1.1w", OUT),
        ],
    ),
    # Chromium: `version` equal to `lessThan` means everything before it, and there is no `defaultStatus`
    (
        "CVE-2026-106258",
        [
            {
                "vendor": "Google",
                "product": "Chrome",
                "versions": [
                    {
                        "version": "155.0.8059.39",
                        "lessThan": "155.0.8059.39",
                        "status": "affected",
                    }
                ],
            }
        ],
        [("155.0.8059.20", A), ("155.0.8059.39", U), ("156.0.8078.79", U)],
    ),
    # GitHub advisory: ranges spelled out in `version`, no `defaultStatus`
    (
        "CVE-2026-88007",
        [
            {
                "vendor": "traefik",
                "product": "traefik",
                "versions": [
                    {"version": ">= 2.11.0, < 2.11.57", "status": "affected"},
                    {"version": ">= 3.0.0, < 3.7.13", "status": "affected"},
                ],
            }
        ],
        [("3.7.10", A), ("3.7.13", U), ("2.11.57", U), ("2.11.60", U), ("2.10.0", OUT)],
    ),
    # The suggestion was published for 4.4.2: lower bounds are not always right
    (
        "CVE-2026-52769",
        [
            {
                "vendor": "YesWiki",
                "product": "yeswiki",
                "versions": [{"version": ">= 4.6.2, < 4.6.6", "status": "affected"}],
            }
        ],
        [("4.6.3", A), ("4.6.6", U), ("4.4.2", OUT)],
    ),
    # LimeSurvey: only the tested version is listed, the suggestion was published for 6.15.14
    (
        "CVE-2026-92730",
        [
            {
                "vendor": "LimeSurvey",
                "product": "LimeSurvey",
                "defaultStatus": "unaffected",
                "versions": [{"version": "7.0.14", "status": "affected"}],
            }
        ],
        [("7.0.14", A), ("6.15.14+250924", OUT), ("7.0.15", OUT)],
    ),
    # The fixed version as an exact unaffected entry
    (
        "CVE-2026-84804",
        [
            {
                "vendor": "kimai",
                "product": "kimai",
                "defaultStatus": "unaffected",
                "versions": [
                    {"version": "0", "lessThan": "2.65.0", "status": "affected"},
                    {"version": "2.65.0", "status": "unaffected"},
                ],
            }
        ],
        [("2.59.0", A), ("2.65.0", U), ("2.66.0", U)],
    ),
    # ImageMagick: two version lines as two products of the same name, so 6.9.13-55 counts as affected by the other line
    (
        "CVE-2026-86420",
        [
            {
                "vendor": "ImageMagick",
                "product": "ImageMagick",
                "defaultStatus": "unaffected",
                "versions": [
                    {"version": "0", "lessThan": "7.1.2-30", "status": "affected"},
                    {"version": "7.1.2-30", "status": "unaffected"},
                ],
            },
            {
                "vendor": "ImageMagick",
                "product": "ImageMagick",
                "defaultStatus": "unaffected",
                "versions": [
                    {"version": "0", "lessThan": "6.9.13-55", "status": "affected"},
                    {"version": "6.9.13-55", "status": "unaffected"},
                ],
            },
        ],
        [("7.1.2-29", A), ("7.1.2-30", U), ("7.1.2-31", U), ("6.9.13-55", A)],
    ),
    # Jenkins: affected by default, with wildcard series that are not
    (
        "CVE-2026-84645",
        [
            {
                "vendor": "Jenkins Project",
                "product": "Jenkins",
                "defaultStatus": "affected",
                "versions": [
                    {"version": "2.580", "lessThan": "*", "status": "unaffected"},
                    {
                        "version": "2.568.3",
                        "lessThan": "2.568.*",
                        "status": "unaffected",
                    },
                ],
            }
        ],
        [("2.568.2", A), ("2.568.3", U), ("2.568.9", U), ("2.570", A), ("2.581", U)],
    ),
    # Linux: commit ranges and version ranges as two products, a pre-release of the fixed mainline version
    (
        "CVE-2026-64070",
        [
            {
                "vendor": "Linux",
                "product": "Linux",
                "defaultStatus": "unaffected",
                "versions": [
                    {
                        "version": "71f1c39647d8c9d4d54a861ec81f1ff17544bcb6",
                        "lessThan": "b300312562fd6e4729697adb9f777f00ca0429f3",
                        "status": "affected",
                        "versionType": "git",
                    },
                    {
                        "version": "71f1c39647d8c9d4d54a861ec81f1ff17544bcb6",
                        "lessThan": "45afabe7f99c5d8746434ee41c86584c01d70147",
                        "status": "affected",
                        "versionType": "git",
                    },
                ],
            },
            {
                "vendor": "Linux",
                "product": "Linux",
                "defaultStatus": "affected",
                "versions": [
                    {"version": "6.6", "status": "affected"},
                    {"version": "0", "lessThan": "6.6", "status": "unaffected"},
                    {
                        "version": "6.6.156",
                        "lessThanOrEqual": "6.6.*",
                        "status": "unaffected",
                    },
                    {
                        "version": "6.12.108",
                        "lessThanOrEqual": "6.12.*",
                        "status": "unaffected",
                    },
                    {
                        "version": "6.18.49",
                        "lessThanOrEqual": "6.18.*",
                        "status": "unaffected",
                    },
                    {
                        "version": "7.0.11",
                        "lessThanOrEqual": "7.0.*",
                        "status": "unaffected",
                    },
                    {"version": "7.1", "lessThanOrEqual": "*", "status": "unaffected"},
                ],
            },
        ],
        [
            ("6.6", A),
            ("6.6.150", A),
            ("6.6.160", U),
            ("6.1.170", U),
            ("6.9.5", A),
            ("7.2", U),
            ("7.1-rc3", K),
        ],
    ),
    # Mozilla: only unaffected series are listed, and Thunderbird has no 153 series
    (
        "CVE-2026-92017",
        [
            {
                "vendor": "Mozilla",
                "product": "Firefox",
                "versions": [
                    {
                        "version": "115.41",
                        "lessThanOrEqual": "115.*",
                        "status": "unaffected",
                    },
                    {
                        "version": "140.16",
                        "lessThanOrEqual": "140.*",
                        "status": "unaffected",
                    },
                    {
                        "version": "153.3",
                        "lessThanOrEqual": "153.*",
                        "status": "unaffected",
                    },
                    {"version": "156", "lessThanOrEqual": "*", "status": "unaffected"},
                ],
            },
            {
                "vendor": "Mozilla",
                "product": "Thunderbird",
                "versions": [
                    {
                        "version": "140.16",
                        "lessThanOrEqual": "140.*",
                        "status": "unaffected",
                    },
                    {"version": "156", "lessThanOrEqual": "*", "status": "unaffected"},
                ],
            },
        ],
        [("159.0", U), ("153.5.1esr", K), ("140.15.0esr", K)],
    ),
    # Zabbix: version ranges labelled as git, `unknown` by default, the fix as a change after the end of the range
    (
        "CVE-2026-59782",
        [
            {
                "vendor": "Zabbix",
                "product": "Zabbix",
                "defaultStatus": "unknown",
                "versions": [
                    {
                        "version": "6.0.0",
                        "lessThanOrEqual": "6.0.47",
                        "status": "affected",
                        "versionType": "git",
                    },
                    {
                        "version": "7.0.0",
                        "lessThanOrEqual": "7.0.28",
                        "status": "affected",
                        "versionType": "git",
                    },
                    {
                        "version": "7.4.0",
                        "lessThanOrEqual": "7.4.12",
                        "status": "affected",
                        "versionType": "git",
                    },
                ],
            }
        ],
        [("7.0.20", A), ("7.0.31", K), ("1.1.7", K)],
    ),
    # A snapshot of an affected release may or may not have the fix
    (
        "CVE-2026-55073",
        [
            {
                "vendor": "Kozea",
                "product": "WeasyPrint",
                "versions": [{"version": "< 70.0", "status": "affected"}],
            }
        ],
        [
            ("69.0", A),
            ("68.1-unstable-2026-05-18", K),
            ("70.0", U),
            ("70.0-unstable-2026-10-01", U),
        ],
    ),
    # Maven milestones
    (
        "CVE-2026-73494",
        [
            {
                "vendor": "http4s",
                "product": "blaze",
                "versions": [
                    {"version": "< 0.23.18", "status": "affected"},
                    {"version": ">= 1.0.0-M1, < 1.0.0-M42", "status": "affected"},
                ],
            }
        ],
        [
            ("0.23.17", A),
            ("0.23.18", U),
            ("1.0.0-M41", A),
            ("1.0.0-M42", U),
            ("1.0.0", U),
        ],
    ),
    # IBM MQ: bounds with a release train name
    (
        "CVE-2026-13275",
        [
            {
                "vendor": "IBM",
                "product": "MQ",
                "versions": [
                    {
                        "version": "9.1.0.0",
                        "lessThanOrEqual": "9.1.0.37 LTS",
                        "status": "affected",
                    },
                    {
                        "version": "9.2.0.0",
                        "lessThanOrEqual": "9.2.0.43 LTS",
                        "status": "affected",
                    },
                    {
                        "version": "9.3.0.0",
                        "lessThanOrEqual": "9.3.0.41 LTS",
                        "status": "affected",
                    },
                    {
                        "version": "9.3.0.0",
                        "lessThanOrEqual": "9.3.5.1 CD",
                        "status": "affected",
                    },
                    {
                        "version": "9.4.0.0",
                        "lessThanOrEqual": "9.4.0.25 LTS",
                        "status": "affected",
                    },
                    {
                        "version": "9.4.0.0",
                        "lessThanOrEqual": "9.4.5.1 CD",
                        "status": "affected",
                    },
                    {"version": "10.0.0.0", "status": "affected"},
                ],
            }
        ],
        [("9.1.0.37", A), ("9.1.0.38", U), ("9.4.3.0", A), ("9.0.5", OUT)],
    ),
    # A dash between two versions
    (
        "CVE-2026-78069",
        [
            {
                "vendor": "j2commerce.com",
                "product": "J2Store extension for Joomla",
                "defaultStatus": "unaffected",
                "versions": [
                    {"version": "1.0.0-3.3.21", "status": "affected"},
                    {"version": "4.0.0-4.0.21", "status": "affected"},
                    {"version": "4.1.0-4.1.6", "status": "affected"},
                ],
            }
        ],
        [("3.3.21", A), ("3.3.22", U), ("4.0.5", A)],
    ),
    # NVIDIA: prose, and one product per driver branch under the same name, so the fixed 610.57.04 counts as affected by the newest branch
    (
        "CVE-2026-47504",
        [
            {
                "vendor": "NVIDIA",
                "product": "GeForce",
                "defaultStatus": "unaffected",
                "versions": [
                    {
                        "version": "All driver versions prior to 615.71.09",
                        "status": "affected",
                    }
                ],
            },
            {
                "vendor": "NVIDIA",
                "product": "GeForce",
                "defaultStatus": "unaffected",
                "versions": [
                    {
                        "version": "All driver versions prior to 610.57.04",
                        "status": "affected",
                    }
                ],
            },
        ],
        [("600.1", A), ("615.71.09", U), ("610.57.04", A)],
    ),
    # Prose
    (
        "CVE-2026-6071",
        [
            {
                "vendor": "Rockwell Automation",
                "product": "Arena",
                "defaultStatus": "unaffected",
                "versions": [
                    {"version": "All versions 16.20.08 and prior", "status": "affected"}
                ],
            }
        ],
        [("16.20.08", A), ("16.20.09", U)],
    ),
    # Poppler: one exact version and no `defaultStatus`
    (
        "CVE-2026-93313",
        [
            {
                "vendor": "Freedesktop",
                "product": "Poppler",
                "versions": [{"version": "26.07.0", "status": "affected"}],
            }
        ],
        [("26.07.0", A), ("26.06.0", K)],
    ),
    # Several versions in one bound
    (
        "CVE-2026-86479",
        [
            {
                "vendor": "JetBrains",
                "product": "YouTrack",
                "defaultStatus": "unaffected",
                "versions": [
                    {
                        "version": "0",
                        "lessThan": "2026.2.18788, \n2026.1.14055, \n2025.3.161254",
                        "status": "affected",
                    }
                ],
            }
        ],
        [("2026.2.17765", K)],
    ),
    # No versions at all
    (
        "CVE-2026-101045",
        [
            {
                "vendor": "fleetdm",
                "product": "fleet",
                "defaultStatus": "unaffected",
                "versions": [],
            }
        ],
        [("4.90.1", K)],
    ),
    # Red Hat: status per release of the distribution
    (
        "CVE-2026-96276",
        [
            {
                "vendor": "Red Hat",
                "product": "Red Hat Enterprise Linux 10",
                "packageName": "flatpak",
                "collectionURL": "https://access.redhat.com/downloads/content/package-browser/",
                "defaultStatus": "unknown",
                "versions": [],
            },
            {
                "vendor": "Red Hat",
                "product": "Red Hat Enterprise Linux 7",
                "packageName": "flatpak",
                "collectionURL": "https://access.redhat.com/downloads/content/package-browser/",
                "defaultStatus": "unknown",
                "versions": [],
            },
        ],
        [("1.16.6", K)],
    ),
    # Red Hat: versions of its own builds
    (
        "CVE-2026-86404",
        [
            {
                "vendor": "Red Hat",
                "product": "Red Hat JBoss Enterprise Application Platform 7.4 ELS on RHEL 7",
                "packageName": "eap7-activemq-artemis",
                "collectionURL": "https://access.redhat.com/downloads/content/package-browser/",
                "defaultStatus": "affected",
                "versions": [
                    {
                        "version": "0:2.16.0-22.redhat_00057.1.el7eap",
                        "lessThan": "*",
                        "status": "unaffected",
                    }
                ],
            }
        ],
        [("2.16.0", K), ("2.40.0", K)],
    ),
]


@pytest.mark.parametrize(
    "affected, version, status",
    [
        pytest.param(affected, version, status, id=f"{cve} {version}")
        for cve, affected, cases in RECORDS
        for version, status in cases
    ],
)
def test_real_records(
    affected: list[dict[str, Any]], version: str, status: Status
) -> None:
    result = classify(version, [product(a) for a in affected])
    assert result.status == status, result.detail


@pytest.mark.django_db
@pytest.mark.parametrize(
    "affected, cases",
    [pytest.param(affected, cases, id=cve) for cve, affected, cases in RECORDS],
)
def test_real_records_as_ingested(
    affected: list[dict[str, Any]], cases: list[tuple[str, Status]]
) -> None:
    rows = [make_affected_product(a) for a in affected]
    for version, status in cases:
        result = classify_affected_products(version, rows)
        assert result.status == status, (version, result.detail)
