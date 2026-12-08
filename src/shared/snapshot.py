"""
Keep `BranchAttribute` up to date: what each attribute currently is on each branch.

An evaluation has one derivation per attribute and system, and we keep derivations of many evaluations.
The snapshot folds the derivations of a branch's current evaluation into one row per attribute.
"""

import logging
from dataclasses import dataclass, field
from enum import StrEnum

from django.db import connection, transaction
from django.db.backends.utils import CursorWrapper

from shared.models.nix_evaluation import (
    NixDerivation,
    NixDerivationMeta,
    NixEvaluation,
    NixpkgsBranch,
)
from shared.models.snapshot import BranchAttribute, BranchAttributeChange

logger = logging.getLogger(__name__)

# The system whose derivation describes an attribute when systems disagree, most preferred first.
# Other systems come after these, alphabetically.
SYSTEM_PREFERENCE = [
    "x86_64-linux",
    "aarch64-linux",
    "x86_64-darwin",
    "aarch64-darwin",
]

# An evaluation that lost more than this share of a branch's attributes is broken, not a mass removal.
MAX_REMOVED_SHARE = 0.5


class Outcome(StrEnum):
    # The branch had no snapshot yet.
    INITIALISED = "initialised"
    ADVANCED = "advanced"
    ALREADY_CURRENT = "already_current"
    # The snapshot is of an evaluation created later, this one finished late.
    SKIPPED_OLDER = "skipped_older"
    SKIPPED_NOT_COMPLETED = "skipped_not_completed"
    # See `MAX_REMOVED_SHARE`
    SKIPPED_SHRUNK = "skipped_shrunk"
    # With an exception, which is logged.
    FAILED = "failed"


@dataclass
class BranchSnapshot:
    branch: str
    outcome: Outcome
    # Attributes in the evaluation
    attributes: int = 0
    # Attributes that were on the branch and aren't in the evaluation
    removed: int = 0
    # Number of `BranchAttributeChange` by kind
    changes: dict[str, int] = field(default_factory=dict)


def update_branch_snapshot(
    evaluation: NixEvaluation,
    branches: list[NixpkgsBranch] | None = None,
    allow_shrinking: bool = False,
) -> list[BranchSnapshot]:
    """
    Make `evaluation` the snapshot of each branch it is on, or of `branches`.

    Each branch is updated in its own transaction, together with its `current_evaluation`.
    One that fails doesn't keep the others from being updated.
    Doing it again changes nothing.
    """
    evaluation = NixEvaluation.objects.get(pk=evaluation.pk)
    if branches is None:
        branches = list(evaluation.on_branches.order_by("name"))
    results = []
    for branch in branches:
        if evaluation.state != NixEvaluation.EvaluationState.COMPLETED:
            result = BranchSnapshot(branch.pk, Outcome.SKIPPED_NOT_COMPLETED)
        else:
            try:
                result = _update_branch(evaluation, branch.pk, allow_shrinking)
            except Exception:
                logger.exception(
                    "Failed to take a snapshot of %s from evaluation %s",
                    branch.pk,
                    evaluation,
                )
                result = BranchSnapshot(branch.pk, Outcome.FAILED)
        logger.info(
            "Snapshot of %s from evaluation %s: %s, %d attributes, changes: %s",
            result.branch,
            evaluation,
            result.outcome,
            result.attributes,
            result.changes,
        )
        results.append(result)
    return results


def is_newer(evaluation: NixEvaluation, than: NixEvaluation) -> bool:
    """
    Evaluations are created in the order their branch advances, but don't necessarily finish in that order.
    """
    return (evaluation.created_at, evaluation.pk) > (than.created_at, than.pk)


def _update_branch(
    evaluation: NixEvaluation, branch_name: str, allow_shrinking: bool
) -> BranchSnapshot:
    with transaction.atomic():
        # Serialise snapshots of a branch.
        # This lock doesn't block adding evaluations to the branch.
        branch = (
            NixpkgsBranch.objects.select_for_update(of=("self",), no_key=True)
            .select_related("current_evaluation")
            .get(pk=branch_name)
        )
        current = branch.current_evaluation
        if current == evaluation:
            return BranchSnapshot(branch_name, Outcome.ALREADY_CURRENT)
        if current is not None and not is_newer(evaluation, current):
            return BranchSnapshot(branch_name, Outcome.SKIPPED_OLDER)

        with connection.cursor() as cursor:
            attributes = _collect(cursor, evaluation)
            present = BranchAttribute.objects.filter(
                branch=branch_name, present=True
            ).count()
            removed = _count_removed(cursor, branch_name)
            if removed > MAX_REMOVED_SHARE * present and not allow_shrinking:
                logger.error(
                    "Evaluation %s lacks %d of the %d attributes of %s, not taking a snapshot of it",
                    evaluation,
                    removed,
                    present,
                    branch_name,
                )
                return BranchSnapshot(
                    branch_name, Outcome.SKIPPED_SHRUNK, attributes, removed
                )
            # There's nothing to compare the first snapshot with.
            changes = (
                _record_changes(cursor, branch_name, current, evaluation)
                if current is not None
                else {}
            )
            _upsert(cursor, branch_name, evaluation)
            _mark_removed(cursor, branch_name)

        NixpkgsBranch.objects.filter(pk=branch_name).update(
            current_evaluation=evaluation
        )
        return BranchSnapshot(
            branch_name,
            Outcome.INITIALISED if current is None else Outcome.ADVANCED,
            attributes,
            removed,
            changes,
        )


# As `parse_drv_name()`: the version starts after the first dash that isn't followed by a letter.
PNAME_SQL = r"regexp_replace(d.name, '(?<=.)-[^a-zA-Z].*$', '')"
# Positions are absolute paths into wherever the evaluation had its Nixpkgs,
# e.g. `/tmp/tmpfh7ff2xs/pkgs/by-name/he/hello/package.nix:47`
POSITION_SQL = r"regexp_replace(m.position, '^/(tmp|nix/store)/[^/]+/', '')"

# All but the key and the bookkeeping of `BranchAttribute`
COLUMNS = [
    "name",
    "pname",
    "version",
    "systems",
    "description",
    "homepage",
    "position",
    "cpe_vendor",
    "cpe_product",
    "known_vulnerabilities",
]


def _collect(cursor: CursorWrapper, evaluation: NixEvaluation) -> int:
    """
    Fold the evaluation's derivations into the temporary table `snapshot_new`, one row per attribute.

    Systems rarely disagree about an attribute.
    When they do, one derivation describes it: preferably one with metadata, then by `SYSTEM_PREFERENCE`.
    """
    derivations = NixDerivation._meta.db_table
    metadata = NixDerivationMeta._meta.db_table
    # A transaction can take snapshots of several branches, and `ON COMMIT DROP` only happens at its end.
    cursor.execute("DROP TABLE IF EXISTS snapshot_new")
    cursor.execute(
        f"""
        CREATE TEMPORARY TABLE snapshot_new ON COMMIT DROP AS
        WITH per_attribute AS (
            SELECT
                attribute AS attrpath,
                array_agg(DISTINCT system ORDER BY system) AS systems,
                (array_agg(id ORDER BY
                    metadata_id IS NULL,
                    array_position(%s::text[], system::text) NULLS LAST,
                    system,
                    derivation_path,
                    id
                ))[1] AS representative
            FROM {derivations}
            WHERE parent_evaluation_id = %s
            GROUP BY attribute
        ),
        named AS (
            SELECT
                p.attrpath,
                p.systems,
                d.name,
                {PNAME_SQL} AS pname,
                m.description,
                m.homepage,
                {POSITION_SQL} AS position,
                m.cpe_vendor,
                m.cpe_product,
                coalesce(m.known_vulnerabilities, '{{}}') AS known_vulnerabilities
            FROM per_attribute p
            JOIN {derivations} d ON d.id = p.representative
            LEFT JOIN {metadata} m ON m.id = d.metadata_id
        )
        SELECT *,
            CASE WHEN pname = name THEN '' ELSE substr(name, char_length(pname) + 2) END AS version
        FROM named
        """,
        [SYSTEM_PREFERENCE, evaluation.pk],
    )
    count = cursor.rowcount
    cursor.execute("ANALYZE snapshot_new")
    return count


# Attributes of the branch, as `o`, that aren't in `snapshot_new`
REMOVED_SQL = """
    o.branch_id = %s AND o.present
    AND NOT EXISTS (SELECT 1 FROM snapshot_new n WHERE n.attrpath = o.attrpath)
"""


def _count_removed(cursor: CursorWrapper, branch: str) -> int:
    cursor.execute(
        f"SELECT count(*) FROM {BranchAttribute._meta.db_table} o WHERE {REMOVED_SQL}",
        [branch],
    )
    (count,) = cursor.fetchone() or (0,)
    return count


# What counts as a metadata change, as SQL expressions over a row `{}`.
# A package moving to another file does, to another line doesn't.
META_FIELDS = {
    "pname": "{}.pname",
    "homepage": "{}.homepage",
    "position": "regexp_replace({}.position, ':[0-9]+$', '')",
    "cpe_vendor": "{}.cpe_vendor",
    "cpe_product": "{}.cpe_product",
    "known_vulnerabilities": "{}.known_vulnerabilities",
}


Kind = BranchAttributeChange.Kind


def _record_changes(
    cursor: CursorWrapper,
    branch: str,
    old_evaluation: NixEvaluation,
    new_evaluation: NixEvaluation,
) -> dict[str, int]:
    """
    Compare `snapshot_new` with the rows of the branch, which must not be updated yet.
    """
    changed_fields = ", ".join(
        f"CASE WHEN {expression.format('n')} IS DISTINCT FROM {expression.format('o')} THEN '{name}' END"
        for name, expression in META_FIELDS.items()
    )
    cursor.execute(
        f"""
        WITH compared AS (
            SELECT
                coalesce(n.attrpath, o.attrpath) AS attrpath,
                n.attrpath IS NOT NULL AS in_new,
                coalesce(o.present, FALSE) AS in_old,
                o.version AS old_version,
                n.version AS new_version,
                array_remove(ARRAY[{changed_fields}]::varchar[], NULL) AS changed_fields
            FROM snapshot_new n
            FULL JOIN (
                SELECT * FROM {BranchAttribute._meta.db_table} WHERE branch_id = %(branch)s
            ) o ON o.attrpath = n.attrpath
        ),
        classified AS (
            SELECT *,
                CASE
                    WHEN in_new AND NOT in_old THEN '{Kind.ADDED}'
                    WHEN in_old AND NOT in_new THEN '{Kind.REMOVED}'
                    WHEN NOT in_new THEN NULL
                    WHEN new_version <> old_version THEN '{Kind.VERSION_CHANGED}'
                    WHEN cardinality(changed_fields) > 0 THEN '{Kind.META_CHANGED}'
                END AS kind
            FROM compared
        )
        INSERT INTO {BranchAttributeChange._meta.db_table}
            (branch_id, attrpath, kind, old_version, new_version, changed_fields,
             old_evaluation_id, new_evaluation_id, created_at)
        SELECT
            %(branch)s,
            attrpath,
            kind,
            old_version,
            new_version,
            CASE
                WHEN kind IN ('{Kind.VERSION_CHANGED}', '{Kind.META_CHANGED}') THEN changed_fields
                ELSE '{{}}'
            END,
            %(old)s,
            %(new)s,
            now()
        FROM classified
        WHERE kind IS NOT NULL
        RETURNING kind
        """,
        {"branch": branch, "old": old_evaluation.pk, "new": new_evaluation.pk},
    )
    counts: dict[str, int] = {}
    for (kind,) in cursor.fetchall():
        counts[kind] = counts.get(kind, 0) + 1
    return counts


def _upsert(cursor: CursorWrapper, branch: str, evaluation: NixEvaluation) -> None:
    columns = ", ".join(COLUMNS)
    cursor.execute(
        f"""
        INSERT INTO {BranchAttribute._meta.db_table}
            (branch_id, attrpath, evaluation_id, present, {columns})
        SELECT %s, attrpath, %s, TRUE, {columns}
        FROM snapshot_new
        ON CONFLICT (branch_id, attrpath) DO UPDATE SET
            evaluation_id = EXCLUDED.evaluation_id,
            present = TRUE,
            {", ".join(f"{c} = EXCLUDED.{c}" for c in COLUMNS)}
        """,
        [branch, evaluation.pk],
    )


def _mark_removed(cursor: CursorWrapper, branch: str) -> None:
    cursor.execute(
        f"UPDATE {BranchAttribute._meta.db_table} o SET present = FALSE WHERE {REMOVED_SQL}",
        [branch],
    )
