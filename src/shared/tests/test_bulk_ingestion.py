"""Tests for the bulk CVE ingestion path (shared.bulk_ingestion).

The central guarantee is that ``prepare_cve`` + ``flush`` persist the same
object graph as ``fetchers.make_cve``, only in bulk. We assert that by
ingesting the same document both ways and checking that per-CVE "owned" rows
double while deduplicated leaf rows stay shared.
"""

from typing import Any

from shared.bulk_ingestion import CveBulkContext, flush, prepare_cve, prepare_many
from shared.fetchers import make_cve
from shared.models import cve as cve_models


def build_document(cve_id: str = "CVE-2025-1234") -> dict[str, Any]:
    """A CVE 5.0 document exercising every relationship the fetchers read."""
    description = {
        "lang": "en",
        "value": "A serious vulnerability in foo.",
        "supportingMedia": [
            {"type": "text/html", "base64": False, "value": "<p>details</p>"}
        ],
    }
    # Two affected products deliberately share a platform and a CPE so we can
    # assert those leaves are deduplicated rather than duplicated.
    shared_cpe = "cpe:2.3:a:vendor:product:1.0:*:*:*:*:*:*:*"
    affected_a = {
        "vendor": "vendor",
        "product": "product",
        "packageName": "foo",
        "repo": "https://example.com/foo.git",
        "defaultStatus": "unknown",
        "platforms": ["linux"],
        "versions": [
            {"version": "1.0", "status": "affected", "lessThan": "1.2"},
            {"version": "2.0", "status": "unaffected"},
        ],
        "cpes": [shared_cpe],
        "modules": ["modfoo"],
        "programFiles": ["src/foo.c"],
        "programRoutines": ["do_foo"],
    }
    affected_b = {
        "product": "product-extra",
        "platforms": ["linux"],  # shared with affected_a
        "cpes": [shared_cpe],  # shared with affected_a
        "versions": [{"version": "3.0", "status": "affected"}],
    }
    reference = {
        "url": "https://example.com/advisory",
        "name": "Advisory",
        "tags": ["vendor-advisory", "patch"],
    }
    problem_types = [
        {
            "descriptions": [
                {
                    "lang": "en",
                    "description": "CWE-79 XSS",
                    "cweId": "CWE-79",
                    "type": "CWE",
                    "references": [{"url": "https://cwe.example/79", "name": "cwe"}],
                }
            ]
        }
    ]
    return {
        "cveMetadata": {
            "cveId": cve_id,
            "state": "PUBLISHED",
            "assignerOrgId": "11111111-1111-1111-1111-111111111111",
            "assignerShortName": "assigner",
            "requesterUserId": "22222222-2222-2222-2222-222222222222",
            "dateReserved": "2025-01-01T00:00:00Z",
            "datePublished": "2025-02-01T00:00:00Z",
            "dateUpdated": "2025-03-01T00:00:00Z",
            "serial": 1,
        },
        "containers": {
            "cna": {
                "providerMetadata": {
                    "orgId": "11111111-1111-1111-1111-111111111111",
                    "shortName": "assigner",
                },
                "title": "Foo is vulnerable",
                "datePublic": "2025-02-01T00:00:00Z",
                "dateAssigned": "2025-01-15T00:00:00Z",
                "source": {"discovery": "EXTERNAL"},
                "descriptions": [description],
                "affected": [affected_a, affected_b],
                "problemTypes": problem_types,
                "references": [reference],
                "metrics": [
                    {
                        "cvssV3_1": {
                            "vectorString": "CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:H/I:H/A:H",
                            "baseScore": 9.8,
                        }
                    }
                ],
                "configurations": [{"lang": "en", "value": "config note"}],
                "workarounds": [{"lang": "en", "value": "disable foo"}],
                "solutions": [{"lang": "en", "value": "upgrade to 1.2"}],
                "exploits": [{"lang": "en", "value": "PoC available"}],
                "timeline": [
                    {"time": "2025-01-20T00:00:00Z", "lang": "en", "value": "reported"}
                ],
                "tags": ["exclusively-hosted-service"],
                "credits": [
                    {
                        "type": "finder",
                        "user": "33333333-3333-3333-3333-333333333333",
                        "lang": "en",
                        "value": "Jane Finder",
                    }
                ],
            },
            "adp": [
                {
                    "providerMetadata": {
                        "orgId": "44444444-4444-4444-4444-444444444444",
                        "shortName": "adp",
                    },
                    "title": "ADP enrichment",
                    "descriptions": [{"lang": "en", "value": "ADP description"}],
                }
            ],
        },
    }


# Models whose rows are owned by a single CVE and should be created fresh each
# time a document is ingested.
OWNED_MODELS = [
    cve_models.CveRecord,
    cve_models.Container,
    cve_models.AffectedProduct,
    cve_models.Version,
    cve_models.Description,
    cve_models.Reference,
    cve_models.Metric,
    cve_models.Event,
    cve_models.Credit,
    cve_models.ProblemType,
    cve_models.SupportingMedia,
]

# Models keyed by a natural key and shared across CVEs: ingesting the same
# document twice must not create new rows.
LEAF_MODELS = [
    cve_models.Organization,
    cve_models.Tag,
    cve_models.Cpe,
    cve_models.Platform,
    cve_models.Module,
    cve_models.ProgramFile,
    cve_models.ProgramRoutine,
]


def _counts(models: list[type]) -> dict[type, int]:
    return {m: m.objects.count() for m in models}


def test_bulk_ingest_matches_make_cve(db: None) -> None:
    doc = build_document()

    # Baseline: the straightforward fetcher.
    make_cve(doc, triaged=False)
    owned_after_make = _counts(OWNED_MODELS)
    leaf_after_make = _counts(LEAF_MODELS)

    # Same document through the bulk path.
    ctx = CveBulkContext()
    prepare_cve(doc, ctx, triaged=False)
    flush(ctx)

    owned_after_bulk = _counts(OWNED_MODELS)
    leaf_after_bulk = _counts(LEAF_MODELS)

    # Owned rows created again: exactly doubled.
    for model, base in owned_after_make.items():
        assert owned_after_bulk[model] == 2 * base, model.__name__

    # Leaf rows deduplicated: unchanged.
    for model, base in leaf_after_make.items():
        assert leaf_after_bulk[model] == base, model.__name__


def test_bulk_ingest_builds_expected_graph(db: None) -> None:
    ctx = CveBulkContext()
    prepare_cve(build_document(), ctx, triaged=False)
    flush(ctx)

    cve = cve_models.CveRecord.objects.get()
    assert cve.cve_id == "CVE-2025-1234"
    assert cve.assigner.short_name == "assigner"
    assert cve.requester is not None

    # CNA + ADP containers, both pointing back at the CVE (FK refresh worked).
    containers = cve_models.Container.objects.all()
    assert containers.count() == 2
    assert all(c.cve_id == cve.pk for c in containers)

    cna = cve_models.Container.objects.get(_type=cve_models.Container.Type.CNA)
    assert cna.affected.count() == 2
    assert cna.references.count() == 1
    assert cna.problem_types.count() == 1
    assert cna.metrics.count() == 1
    assert cna.credits.count() == 1
    assert cna.timeline.count() == 1
    assert cna.solutions.count() == 1

    # Event/Credit FKs to Description must be populated (the _sync_fk fix).
    assert cve_models.Event.objects.get().description is not None
    assert cve_models.Credit.objects.get().description is not None

    # Shared platform + CPE across the two affected products are deduplicated.
    assert cve_models.Platform.objects.count() == 1
    assert cve_models.Cpe.objects.count() == 1
    linux = cve_models.Platform.objects.get(name="linux")
    assert linux.affectedproduct_set.count() == 2


def test_bulk_ingest_populates_search_vectors(db: None) -> None:
    ctx = CveBulkContext()
    prepare_cve(build_document(), ctx, triaged=False)
    flush(ctx)

    # The BEFORE INSERT tsvector triggers run inside bulk_create and populate
    # the search vectors inline -- no separate rebuild step is needed.
    assert not cve_models.Description.objects.filter(
        search_vector__isnull=True
    ).exists()
    assert not cve_models.AffectedProduct.objects.filter(
        search_vector__isnull=True
    ).exists()
    assert not cve_models.Container.objects.filter(search_vector__isnull=True).exists()


def test_bulk_ingest_discards_malformed_cpe(db: None) -> None:
    doc = build_document()
    doc["containers"]["cna"]["affected"][0]["cpes"] = [
        "cpe:2.3:a:vendor:product:1.0:*:*:*:*:*:*:*",  # valid
        "not-a-cpe",  # malformed, must be dropped
    ]
    ctx = CveBulkContext()
    prepare_cve(doc, ctx, triaged=False)
    flush(ctx)

    assert cve_models.Cpe.objects.count() == 1
    assert not cve_models.Cpe.objects.filter(name="not-a-cpe").exists()


def test_bulk_ingest_dedup_across_batches(db: None) -> None:
    # First batch.
    ctx1, errors1 = prepare_many([build_document("CVE-2025-1111")])
    assert errors1 == []
    flush(ctx1)
    leaves_after_first = _counts(LEAF_MODELS)

    # Second batch, different CVE but the same shared orgs/tags/cpe/platform.
    ctx2, errors2 = prepare_many([build_document("CVE-2025-2222")])
    assert errors2 == []
    flush(ctx2)

    assert cve_models.CveRecord.objects.count() == 2
    # Leaf rows are reused across batches, not recreated.
    assert _counts(LEAF_MODELS) == leaves_after_first


def test_prepare_many_skips_malformed_records(db: None) -> None:
    good = build_document("CVE-2025-0001")
    missing_cna = build_document("CVE-2025-0002")
    del missing_cna["containers"]["cna"]  # required container is gone
    missing_meta = {"containers": {"cna": {}}}  # no cveMetadata at all

    ctx, errors = prepare_many([good, missing_cna, missing_meta])

    # The two malformed records are reported, not raised.
    skipped_ids = {cve_id for cve_id, _exc in errors}
    assert skipped_ids == {"CVE-2025-0002", "<unknown>"}

    # The good record still persists cleanly and in full.
    flush(ctx)
    assert cve_models.CveRecord.objects.count() == 1
    assert cve_models.CveRecord.objects.get().cve_id == "CVE-2025-0001"
    assert cve_models.Container.objects.count() == 2  # CNA + ADP of the good one
