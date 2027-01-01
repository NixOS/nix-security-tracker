"""
Bulk CVE ingestion.

The straightforward fetchers in :mod:`shared.fetchers` save every object the
moment it is built (``Model.objects.create`` + ``m2m.set(...)``). For the
~230k-record initial import that means tens of millions of individual
``INSERT``\\ s, each firing the per-row ``search_vector`` triggers. This module
provides the bulk alternative requested in issue #16:

1. ``prepare_cve`` walks the same CVE JSON as ``fetchers.make_cve`` but, instead
   of touching the database, appends *unsaved* model instances and
   relationship tuples to a :class:`CveBulkContext`.
2. ``flush`` writes everything in one transaction, in topological order, using
   ``bulk_create`` for rows and direct ``.through`` inserts for M2M links.

The design relies on PostgreSQL populating ``pk`` on the instances passed to
``bulk_create`` (via ``RETURNING``), so a parent's primary key is available by
the time its children and join rows are written.

Note on search vectors: the ``search_vector`` columns on Description,
AffectedProduct and Container are maintained by BEFORE INSERT/UPDATE triggers
that call PostgreSQL's built-in ``tsvector_update_trigger``. Those run inside
``bulk_create`` and populate the vectors inline, so no separate rebuild step is
needed. (They cannot be suppressed with ``pgtrigger.ignore`` because the
built-in trigger function carries no pgtrigger ignore-guard; disabling them
would require ``ALTER TABLE ... DISABLE TRIGGER`` or dropping the GIN indexes
for the load -- see the ingestion notes for that potential follow-up.)
"""

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field, fields
from typing import Any

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Model

from shared import models
from shared.fetchers import make_date

# Rows per INSERT statement, kept well under PostgreSQL's 65535 bind-parameter
# limit regardless of how wide a row or join table is. This is distinct from the
# command's --batch-size, which counts how many CVE *records* are buffered before
# each flush.
INSERT_BATCH_SIZE = 2000


@dataclass
class CveBulkContext:
    """In-memory buffer of everything one batch of CVEs will write."""

    # --- Deduplicated leaf entities (natural keys shared across all CVEs) ---
    # `*_required` collect the natural-key strings seen while preparing; `flush`
    # resolves each to a saved instance (get-or-create) into the matching dict.
    orgs: dict[str, models.Organization] = field(default_factory=dict)

    tags_required: set[str] = field(default_factory=set)
    platforms_required: set[str] = field(default_factory=set)
    cpes_required: set[str] = field(default_factory=set)
    modules_required: set[str] = field(default_factory=set)
    program_files_required: set[str] = field(default_factory=set)
    program_routines_required: set[str] = field(default_factory=set)

    tags: dict[str, models.Tag] = field(default_factory=dict)
    platforms: dict[str, models.Platform] = field(default_factory=dict)
    cpes: dict[str, models.Cpe] = field(default_factory=dict)
    modules: dict[str, models.Module] = field(default_factory=dict)
    program_files: dict[str, models.ProgramFile] = field(default_factory=dict)
    program_routines: dict[str, models.ProgramRoutine] = field(default_factory=dict)

    # Memo of CPE names already validated, so we only run the (expensive)
    # full_clean per unique name once; rejected names are dropped entirely.
    _cpes_rejected: set[str] = field(default_factory=set)

    # --- Owned rows, created fresh per occurrence, bulk_create'd in order ---
    cve_records: list[models.CveRecord] = field(default_factory=list)
    supporting_media: list[models.SupportingMedia] = field(default_factory=list)
    descriptions: list[models.Description] = field(default_factory=list)
    references: list[models.Reference] = field(default_factory=list)
    problem_types: list[models.ProblemType] = field(default_factory=list)
    metrics: list[models.Metric] = field(default_factory=list)
    events: list[models.Event] = field(default_factory=list)
    credits: list[models.Credit] = field(default_factory=list)
    versions: list[models.Version] = field(default_factory=list)
    affected_products: list[models.AffectedProduct] = field(default_factory=list)
    containers: list[models.Container] = field(default_factory=list)

    # --- M2M links as (source_instance, target) tuples ---
    # Targets are instances, except where they resolve through a leaf cache, in
    # which case the tuple holds the natural-key string.
    m2m_description_media: list[tuple[models.Description, models.SupportingMedia]] = (
        field(default_factory=list)
    )
    m2m_reference_tags: list[tuple[models.Reference, str]] = field(default_factory=list)
    m2m_problemtype_description: list[tuple[models.ProblemType, models.Description]] = (
        field(default_factory=list)
    )
    m2m_problemtype_references: list[tuple[models.ProblemType, models.Reference]] = (
        field(default_factory=list)
    )

    m2m_affected_platforms: list[tuple[models.AffectedProduct, str]] = field(
        default_factory=list
    )
    m2m_affected_versions: list[tuple[models.AffectedProduct, models.Version]] = field(
        default_factory=list
    )
    m2m_affected_cpes: list[tuple[models.AffectedProduct, str]] = field(
        default_factory=list
    )
    m2m_affected_modules: list[tuple[models.AffectedProduct, str]] = field(
        default_factory=list
    )
    m2m_affected_program_files: list[tuple[models.AffectedProduct, str]] = field(
        default_factory=list
    )
    m2m_affected_program_routines: list[tuple[models.AffectedProduct, str]] = field(
        default_factory=list
    )

    m2m_container_descriptions: list[tuple[models.Container, models.Description]] = (
        field(default_factory=list)
    )
    m2m_container_affected: list[tuple[models.Container, models.AffectedProduct]] = (
        field(default_factory=list)
    )
    m2m_container_problem_types: list[tuple[models.Container, models.ProblemType]] = (
        field(default_factory=list)
    )
    m2m_container_references: list[tuple[models.Container, models.Reference]] = field(
        default_factory=list
    )
    m2m_container_metrics: list[tuple[models.Container, models.Metric]] = field(
        default_factory=list
    )
    m2m_container_configurations: list[tuple[models.Container, models.Description]] = (
        field(default_factory=list)
    )
    m2m_container_workarounds: list[tuple[models.Container, models.Description]] = (
        field(default_factory=list)
    )
    m2m_container_solutions: list[tuple[models.Container, models.Description]] = field(
        default_factory=list
    )
    m2m_container_exploits: list[tuple[models.Container, models.Description]] = field(
        default_factory=list
    )
    m2m_container_timeline: list[tuple[models.Container, models.Event]] = field(
        default_factory=list
    )
    m2m_container_tags: list[tuple[models.Container, str]] = field(default_factory=list)
    m2m_container_credits: list[tuple[models.Container, models.Credit]] = field(
        default_factory=list
    )

    def extend(self, other: "CveBulkContext") -> None:
        """Fold another context's buffers into this one.

        Used to merge a per-record context into the batch only once that record
        has been prepared without error, so a record that raises part-way
        through leaves no half-built graph behind. Dedup is preserved: the
        natural-key ``*_required`` sets are unioned and organizations are kept
        one-per-uuid across the batch.
        """
        for f in fields(self):
            mine = getattr(self, f.name)
            theirs = getattr(other, f.name)
            if isinstance(mine, list):
                mine.extend(theirs)
            elif isinstance(mine, set):
                mine.update(theirs)
            elif isinstance(mine, dict):
                # Keep the first instance seen for a given key (orgs by uuid);
                # the resolved leaf caches are empty until flush, so this is a
                # no-op for them.
                for key, value in theirs.items():
                    mine.setdefault(key, value)


# ---------------------------------------------------------------------------
# prepare_*: build unsaved instances and record relationships (no DB access)
# ---------------------------------------------------------------------------


def prepare_organization(
    uuid: str | None, ctx: CveBulkContext, short_name: str | None = None
) -> models.Organization | None:
    if uuid is None:
        return None

    org = ctx.orgs.get(uuid)
    if org is None:
        org = models.Organization(uuid=uuid, short_name=short_name)
        ctx.orgs[uuid] = org
    elif org.short_name is None and short_name is not None:
        # Prefer a known short name if a later mention carries one.
        org.short_name = short_name
    return org


def prepare_media(data: dict[str, str], ctx: CveBulkContext) -> models.SupportingMedia:
    obj = models.SupportingMedia(
        _type=data["type"],
        base64=data.get("base64", False),  # type: ignore[arg-type]
        value=data["value"],
    )
    ctx.supporting_media.append(obj)
    return obj


def prepare_description(
    data: dict[str, Any], ctx: CveBulkContext
) -> models.Description:
    obj = models.Description(lang=data["lang"], value=data["value"])
    ctx.descriptions.append(obj)
    for m_data in data.get("supportingMedia", []):
        ctx.m2m_description_media.append((obj, prepare_media(m_data, ctx)))
    return obj


def prepare_reference(data: dict[str, Any], ctx: CveBulkContext) -> models.Reference:
    obj = models.Reference(url=data["url"], name=data.get("name", ""))
    ctx.references.append(obj)
    for tag in data.get("tags", []):
        ctx.tags_required.add(tag)
        ctx.m2m_reference_tags.append((obj, tag))
    return obj


def prepare_problem_type(
    data: dict[str, Any], ctx: CveBulkContext
) -> models.ProblemType:
    obj = models.ProblemType(cwe_id=data.get("cweId"), _type=data.get("type"))
    ctx.problem_types.append(obj)

    desc = prepare_description(
        {"lang": data["lang"], "value": data["description"]}, ctx
    )
    ctx.m2m_problemtype_description.append((obj, desc))

    for ref_data in data.get("references", []):
        ctx.m2m_problemtype_references.append((obj, prepare_reference(ref_data, ctx)))
    return obj


def prepare_metric(data: dict[str, Any], ctx: CveBulkContext) -> models.Metric | None:
    # Same selection as fetchers.make_metric: take the first recognised format.
    for fmt in models.Metric.Format.values:
        if fmt in data:
            obj = models.Metric(
                format=fmt,
                vector_string=data[fmt].get("vectorString", ""),
            )
            ctx.metrics.append(obj)
            return obj
    return None


def prepare_event(data: dict[str, Any], ctx: CveBulkContext) -> models.Event:
    desc = prepare_description(data, ctx)
    obj = models.Event(time=make_date(data["time"]), description=desc)
    ctx.events.append(obj)
    return obj


def prepare_credit(data: dict[str, Any], ctx: CveBulkContext) -> models.Credit:
    user = prepare_organization(uuid=data.get("user"), ctx=ctx)
    desc = prepare_description(data, ctx)
    obj = models.Credit(_type=data.get("type", "finder"), user=user, description=desc)
    ctx.credits.append(obj)
    return obj


def prepare_version(data: dict[str, Any], ctx: CveBulkContext) -> models.Version:
    obj = models.Version(
        version=data.get("version"),
        status=data.get("status", models.Version.Status.UNKNOWN),
        version_type=data.get("versionType"),
        less_than=data.get("lessThan"),
        less_equal=data.get("lessThanOrEqual"),
    )
    ctx.versions.append(obj)
    return obj


def _accept_cpe(name: str, ctx: CveBulkContext) -> bool:
    """Validate a CPE name once, preserving fetchers.make_cpe's filtering."""
    if name in ctx.cpes_required:
        return True
    if name in ctx._cpes_rejected:
        return False
    try:
        models.Cpe(name=name).full_clean()
    except ValidationError:
        ctx._cpes_rejected.add(name)
        return False
    ctx.cpes_required.add(name)
    return True


def prepare_affected_product(
    data: dict[str, Any], ctx: CveBulkContext
) -> models.AffectedProduct:
    obj = models.AffectedProduct(
        vendor=data.get("vendor"),
        product=data.get("product"),
        collection_url=data.get("collectionURL"),
        package_name=data.get("packageName"),
        repo=data.get("repo"),
        default_status=data.get("defaultStatus"),
    )
    ctx.affected_products.append(obj)

    for platform in data.get("platforms", []):
        ctx.platforms_required.add(platform)
        ctx.m2m_affected_platforms.append((obj, platform))

    for v_data in data.get("versions", []):
        ctx.m2m_affected_versions.append((obj, prepare_version(v_data, ctx)))

    for cpe in data.get("cpes", []):
        if _accept_cpe(cpe, ctx):
            ctx.m2m_affected_cpes.append((obj, cpe))

    for module in data.get("modules", []):
        ctx.modules_required.add(module)
        ctx.m2m_affected_modules.append((obj, module))

    for pfile in data.get("programFiles", []):
        ctx.program_files_required.add(pfile)
        ctx.m2m_affected_program_files.append((obj, pfile))

    for prout in data.get("programRoutines", []):
        ctx.program_routines_required.add(prout)
        ctx.m2m_affected_program_routines.append((obj, prout))

    return obj


def prepare_cve_record(
    data: dict[str, Any], ctx: CveBulkContext, triaged: bool = False
) -> models.CveRecord:
    cve = models.CveRecord()
    cve.cve_id = data["cveId"]
    cve.state = data["state"]
    cve.triaged = triaged

    org = prepare_organization(
        uuid=data["assignerOrgId"], ctx=ctx, short_name=data.get("assignerShortName")
    )
    assert org is not None, "Organisation cannot be empty"
    cve.assigner = org
    cve.requester = prepare_organization(uuid=data.get("requesterUserId"), ctx=ctx)

    cve.date_reserved = make_date(data.get("dateReserved"))
    cve.date_updated = make_date(data.get("dateUpdated"))
    cve.date_published = make_date(data.get("datePublished"))
    cve.serial = data.get("serial", 1)

    ctx.cve_records.append(cve)
    return cve


def prepare_container(
    data: dict[str, Any], _type: str, cve: models.CveRecord, ctx: CveBulkContext
) -> models.Container:
    provider = prepare_organization(
        uuid=data["providerMetadata"].get("orgId"),
        ctx=ctx,
        short_name=data["providerMetadata"].get("shortName"),
    )

    kwargs: dict[str, Any] = {
        "_type": _type,
        "cve": cve,
        "provider": provider,
        "title": data.get("title", ""),
        "date_public": make_date(data.get("datePublic")),
        "source": data.get("source", dict()),
    }
    if _type == models.Container.Type.CNA:
        kwargs["date_assigned"] = make_date(data.get("dateAssigned"))

    obj = models.Container(**kwargs)
    ctx.containers.append(obj)

    for d_data in data.get("descriptions", []):
        ctx.m2m_container_descriptions.append((obj, prepare_description(d_data, ctx)))

    for a_data in data.get("affected", []):
        ctx.m2m_container_affected.append((obj, prepare_affected_product(a_data, ctx)))

    # Flatten problemTypes[].descriptions[] exactly like fetchers.make_container.
    problems = [
        desc
        for problem in data.get("problemTypes", [])
        for desc in problem.get("descriptions", [])
    ]
    for p_data in problems:
        ctx.m2m_container_problem_types.append((obj, prepare_problem_type(p_data, ctx)))

    for r_data in data.get("references", []):
        ctx.m2m_container_references.append((obj, prepare_reference(r_data, ctx)))

    for m_data in data.get("metrics", []):
        metric = prepare_metric(m_data, ctx)
        if metric is not None:
            ctx.m2m_container_metrics.append((obj, metric))

    for c_data in data.get("configurations", []):
        ctx.m2m_container_configurations.append((obj, prepare_description(c_data, ctx)))

    for w_data in data.get("workarounds", []):
        ctx.m2m_container_workarounds.append((obj, prepare_description(w_data, ctx)))

    for s_data in data.get("solutions", []):
        ctx.m2m_container_solutions.append((obj, prepare_description(s_data, ctx)))

    for e_data in data.get("exploits", []):
        ctx.m2m_container_exploits.append((obj, prepare_description(e_data, ctx)))

    for t_data in data.get("timeline", []):
        ctx.m2m_container_timeline.append((obj, prepare_event(t_data, ctx)))

    for tag in data.get("tags", []):
        ctx.tags_required.add(tag)
        ctx.m2m_container_tags.append((obj, tag))

    for cr_data in data.get("credits", []):
        ctx.m2m_container_credits.append((obj, prepare_credit(cr_data, ctx)))

    return obj


def prepare_cve(
    data: dict[str, Any], ctx: CveBulkContext, triaged: bool = False
) -> models.CveRecord:
    """Buffer one CVE record and all its containers into ``ctx``."""
    cve = prepare_cve_record(data["cveMetadata"], ctx=ctx, triaged=triaged)

    prepare_container(
        data["containers"]["cna"], _type=models.Container.Type.CNA, cve=cve, ctx=ctx
    )
    for adp in data["containers"].get("adp", []):
        prepare_container(adp, _type=models.Container.Type.ADP, cve=cve, ctx=ctx)

    return cve


def prepare_many(
    documents: Iterable[dict[str, Any]], triaged: bool = False
) -> tuple[CveBulkContext, list[tuple[str, Exception]]]:
    """Prepare a batch of CVE documents into one context, skipping bad records.

    Each document is prepared into its own context first and only merged into
    the batch on success, so one malformed record (a missing required key, a
    missing CNA container, ...) is skipped without corrupting the batch or
    aborting the whole import. Returns the batch context and a list of
    ``(cve_id, exception)`` for the records that were skipped.
    """
    batch = CveBulkContext()
    errors: list[tuple[str, Exception]] = []
    for data in documents:
        record_ctx = CveBulkContext()
        try:
            prepare_cve(data, record_ctx, triaged=triaged)
        except Exception as exc:  # noqa: BLE001 - one bad record must not abort the run
            cve_id = data.get("cveMetadata", {}).get("cveId", "<unknown>")
            errors.append((cve_id, exc))
            continue
        batch.extend(record_ctx)
    return batch, errors


# ---------------------------------------------------------------------------
# flush: write the buffered graph in topological order
# ---------------------------------------------------------------------------


def _get_or_create_cache(
    model_class: type[Model], field_name: str, values: set[str]
) -> dict[str, Model]:
    """Resolve a set of natural keys to saved instances, creating the missing.

    Deduplication relies on the SELECT-first lookup below, not on a database
    constraint: the leaf models (Tag, Platform, Cpe, ...) have no unique index
    on their natural key, so ``ignore_conflicts`` is only a guard against a
    concurrent writer racing us between the SELECT and the INSERT -- it does not
    make the natural key unique. This matches fetchers' ``get_or_create`` and is
    safe for single-threaded ingestion.
    """
    if not values:
        return {}

    cache = {
        getattr(obj, field_name): obj
        for obj in model_class.objects.filter(**{f"{field_name}__in": values})
    }
    missing = values - set(cache)
    if missing:
        model_class.objects.bulk_create(
            [model_class(**{field_name: v}) for v in missing],
            batch_size=INSERT_BATCH_SIZE,
            ignore_conflicts=True,
        )
        for obj in model_class.objects.filter(**{f"{field_name}__in": missing}):
            cache[getattr(obj, field_name)] = obj
    return cache


def _bulk_through(
    through: type[Model],
    pairs: Sequence[tuple[Model, Any]],
    source_field: str,
    target_field: str,
    resolver: Callable[[Any], Model | None] | None = None,
) -> None:
    """Insert M2M join rows directly into the auto-generated through table."""
    rows: list[Model] = []
    for source, target in pairs:
        obj = resolver(target) if resolver is not None else target
        if obj is None:
            continue
        rows.append(
            through(**{f"{source_field}_id": source.pk, f"{target_field}_id": obj.pk})
        )
    if rows:
        through.objects.bulk_create(
            rows, batch_size=INSERT_BATCH_SIZE, ignore_conflicts=True
        )


def _sync_fk(instances: Iterable[Model], *fk_names: str) -> None:
    """Re-read FK ids from the related objects now that they have primary keys.

    Assigning ``child.parent = parent`` while ``parent.pk is None`` freezes
    ``child.parent_id`` to ``None``; Django does not update it when the parent
    later gets a pk. We fix that here, after the parents are bulk-created and
    before the children are.
    """
    for obj in instances:
        for fk in fk_names:
            related = getattr(obj, fk)
            if related is not None:
                setattr(obj, f"{fk}_id", related.pk)


def flush(ctx: CveBulkContext) -> None:
    """Persist everything buffered in ``ctx`` within a single transaction."""
    with transaction.atomic():
        # 1. Deduplicated leaves. Organizations carry their own (uuid) pk, so a
        # plain conflict-ignoring insert is enough; the rest get resolved to
        # instances we can reference by pk.
        if ctx.orgs:
            models.Organization.objects.bulk_create(
                ctx.orgs.values(), batch_size=INSERT_BATCH_SIZE, ignore_conflicts=True
            )
        ctx.tags = _get_or_create_cache(models.Tag, "value", ctx.tags_required)
        ctx.platforms = _get_or_create_cache(
            models.Platform, "name", ctx.platforms_required
        )
        ctx.cpes = _get_or_create_cache(models.Cpe, "name", ctx.cpes_required)
        ctx.modules = _get_or_create_cache(models.Module, "name", ctx.modules_required)
        ctx.program_files = _get_or_create_cache(
            models.ProgramFile, "name", ctx.program_files_required
        )
        ctx.program_routines = _get_or_create_cache(
            models.ProgramRoutine, "name", ctx.program_routines_required
        )

        # 2. Base rows (no FK to other owned rows, or FK only to orgs/leaves).
        models.CveRecord.objects.bulk_create(
            ctx.cve_records, batch_size=INSERT_BATCH_SIZE
        )
        models.SupportingMedia.objects.bulk_create(
            ctx.supporting_media, batch_size=INSERT_BATCH_SIZE
        )
        models.Description.objects.bulk_create(
            ctx.descriptions, batch_size=INSERT_BATCH_SIZE
        )
        models.Reference.objects.bulk_create(
            ctx.references, batch_size=INSERT_BATCH_SIZE
        )
        models.ProblemType.objects.bulk_create(
            ctx.problem_types, batch_size=INSERT_BATCH_SIZE
        )
        models.Metric.objects.bulk_create(ctx.metrics, batch_size=INSERT_BATCH_SIZE)
        models.Version.objects.bulk_create(ctx.versions, batch_size=INSERT_BATCH_SIZE)
        models.AffectedProduct.objects.bulk_create(
            ctx.affected_products, batch_size=INSERT_BATCH_SIZE
        )

        # 3. Rows with FKs to owned rows: refresh the FK ids first (see _sync_fk).
        _sync_fk(ctx.events, "description")
        models.Event.objects.bulk_create(ctx.events, batch_size=INSERT_BATCH_SIZE)

        _sync_fk(ctx.credits, "description")
        models.Credit.objects.bulk_create(ctx.credits, batch_size=INSERT_BATCH_SIZE)

        _sync_fk(ctx.containers, "cve")
        models.Container.objects.bulk_create(
            ctx.containers, batch_size=INSERT_BATCH_SIZE
        )

        # 4. M2M join rows (both endpoints now have primary keys).
        _bulk_through(
            models.Description.media.through,
            ctx.m2m_description_media,
            "description",
            "supportingmedia",
        )
        _bulk_through(
            models.Reference.tags.through,
            ctx.m2m_reference_tags,
            "reference",
            "tag",
            resolver=ctx.tags.get,
        )
        _bulk_through(
            models.ProblemType.description.through,
            ctx.m2m_problemtype_description,
            "problemtype",
            "description",
        )
        _bulk_through(
            models.ProblemType.references.through,
            ctx.m2m_problemtype_references,
            "problemtype",
            "reference",
        )
        _bulk_through(
            models.AffectedProduct.platforms.through,
            ctx.m2m_affected_platforms,
            "affectedproduct",
            "platform",
            resolver=ctx.platforms.get,
        )
        _bulk_through(
            models.AffectedProduct.versions.through,
            ctx.m2m_affected_versions,
            "affectedproduct",
            "version",
        )
        _bulk_through(
            models.AffectedProduct.cpes.through,
            ctx.m2m_affected_cpes,
            "affectedproduct",
            "cpe",
            resolver=ctx.cpes.get,
        )
        _bulk_through(
            models.AffectedProduct.modules.through,
            ctx.m2m_affected_modules,
            "affectedproduct",
            "module",
            resolver=ctx.modules.get,
        )
        _bulk_through(
            models.AffectedProduct.program_files.through,
            ctx.m2m_affected_program_files,
            "affectedproduct",
            "programfile",
            resolver=ctx.program_files.get,
        )
        _bulk_through(
            models.AffectedProduct.program_routines.through,
            ctx.m2m_affected_program_routines,
            "affectedproduct",
            "programroutine",
            resolver=ctx.program_routines.get,
        )
        _bulk_through(
            models.Container.descriptions.through,
            ctx.m2m_container_descriptions,
            "container",
            "description",
        )
        _bulk_through(
            models.Container.affected.through,
            ctx.m2m_container_affected,
            "container",
            "affectedproduct",
        )
        _bulk_through(
            models.Container.problem_types.through,
            ctx.m2m_container_problem_types,
            "container",
            "problemtype",
        )
        _bulk_through(
            models.Container.references.through,
            ctx.m2m_container_references,
            "container",
            "reference",
        )
        _bulk_through(
            models.Container.metrics.through,
            ctx.m2m_container_metrics,
            "container",
            "metric",
        )
        _bulk_through(
            models.Container.configurations.through,
            ctx.m2m_container_configurations,
            "container",
            "description",
        )
        _bulk_through(
            models.Container.workarounds.through,
            ctx.m2m_container_workarounds,
            "container",
            "description",
        )
        _bulk_through(
            models.Container.solutions.through,
            ctx.m2m_container_solutions,
            "container",
            "description",
        )
        _bulk_through(
            models.Container.exploits.through,
            ctx.m2m_container_exploits,
            "container",
            "description",
        )
        _bulk_through(
            models.Container.timeline.through,
            ctx.m2m_container_timeline,
            "container",
            "event",
        )
        _bulk_through(
            models.Container.tags.through,
            ctx.m2m_container_tags,
            "container",
            "tag",
            resolver=ctx.tags.get,
        )
        _bulk_through(
            models.Container.credits.through,
            ctx.m2m_container_credits,
            "container",
            "credit",
        )
