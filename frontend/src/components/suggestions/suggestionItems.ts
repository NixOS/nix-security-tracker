import type {
  Maintainer,
  PackageGroup,
  SharedPackage,
  SuggestionMaintainers,
  SuggestionPackage,
  SuggestionPackageBranches,
  SuggestionPackages,
  SuggestionUrlReference,
  SuggestionUrlReferences,
} from "@/api/generated/models";

/** How an item relates to its suggestion, which decides its display and available action. */
export type ItemState = "active" | "ignored" | "added";

export type ItemRow<T> = { key: string; item: T; state: ItemState };

export function ignoredRows<T>(rows: readonly ItemRow<T>[]): ItemRow<T>[] {
  return rows.filter((row) => row.state === "ignored");
}

export function allIgnored<T>(rows: readonly ItemRow<T>[]): boolean {
  return rows.every((row) => row.state === "ignored");
}

/** Rows to display, ignored ones only when asked for. */
export function shownRows<T>(rows: readonly ItemRow<T>[], showIgnored: boolean): ItemRow<T>[] {
  return showIgnored ? [...rows] : rows.filter((row) => row.state !== "ignored");
}

/**
 * Rows of a status record, sorted by `sortKey`.
 * Cached suggestions don't preserve the original order of items, so the order is made deterministic here.
 */
function sortedRows<T>(rows: ItemRow<T>[], sortKey: (row: ItemRow<T>) => string): ItemRow<T>[] {
  return rows.sort((a, b) => sortKey(a).localeCompare(sortKey(b)));
}

export function referenceRows(
  references: SuggestionUrlReferences,
): ItemRow<SuggestionUrlReference>[] {
  return sortedRows(
    Object.entries(references).map(([url, { reference, status }]) => ({
      key: url,
      item: reference,
      state: status,
    })),
    (row) => row.key,
  );
}

/** What the packages list shows of a package. */
export type PackageEntry = {
  attribute: string;
  pkg: Pick<SuggestionPackage, "description" | "branches">;
};

/**
 * Packages added by hand can be deleted rather than ignored, even if the matcher found them too.
 * Those in no tracked channel have no package data, but are listed like the others.
 */
export function packageRows(
  packages: SuggestionPackages,
  unavailable: readonly string[],
): ItemRow<PackageEntry>[] {
  const empty: SuggestionPackage = {
    branches: {},
    derivation_ids: [],
    maintainer_ids: [],
    description: null,
  };
  return sortedRows(
    [
      ...Object.entries(packages).map(([attribute, { package: pkg, status, added }]) => ({
        key: attribute,
        item: { attribute, pkg },
        state: added && status === "active" ? ("added" as const) : status,
      })),
      ...unavailable.map((attribute) => ({
        key: attribute,
        item: { attribute, pkg: empty },
        state: "added" as const,
      })),
    ],
    (row) => row.key,
  );
}

/**
 * Versions on the evaluated branches shared by all attributes of a package, if they agree.
 * Attributes agree when they have the same version and source on the same branches.
 */
export function sharedBranches(
  rows: readonly ItemRow<PackageEntry>[],
): SuggestionPackageBranches | undefined {
  const [first, ...others] = rows.map((row) => row.item.pkg.branches);
  if (!first) return undefined;
  const names = Object.keys(first);
  const agrees = (branches: SuggestionPackageBranches) =>
    Object.keys(branches).length === names.length &&
    names.every(
      (name) =>
        branches[name] !== undefined &&
        branches[name].version === first[name].version &&
        branches[name].src_position === first[name].src_position,
    );
  return others.every(agrees) ? first : undefined;
}

/** Attributes in one row of the packages list, several when they belong to the same package. */
export type PackageSlot = { group?: PackageGroup; attributes: ItemRow<PackageEntry>[] };

/**
 * Rows of the packages list, where attributes of the same package share one slot.
 * A slot is at the position of its first attribute, and is ignored only when all its attributes are.
 */
export function packageSlotRows(
  packages: SuggestionPackages,
  unavailable: readonly string[],
  groups: readonly PackageGroup[],
): ItemRow<PackageSlot>[] {
  return slotRows(packageRows(packages, unavailable), groups);
}

/**
 * Rows of the packages every suggestion of a selection holds, laid out like a suggestion's.
 * Versions are left out, since they may differ from one suggestion to the next.
 */
export function sharedPackageSlotRows(
  packages: Record<string, SharedPackage>,
  groups: readonly PackageGroup[],
): ItemRow<PackageSlot>[] {
  const rows = Object.entries(packages).map(([attribute, { status, description }]) => ({
    key: attribute,
    item: { attribute, pkg: { description, branches: {} } },
    state: status,
  }));
  return slotRows(
    sortedRows(rows, (row) => row.key),
    groups,
  );
}

function slotRows(
  rows: readonly ItemRow<PackageEntry>[],
  groups: readonly PackageGroup[],
): ItemRow<PackageSlot>[] {
  const groupOf = new Map(
    groups.flatMap((group) => group.attributes.map((a) => [a, group] as const)),
  );
  const slots = new Map<string, PackageSlot>();
  for (const row of rows) {
    const group = groupOf.get(row.item.attribute);
    const key = group ? `package-${group.package_id}` : row.key;
    const slot = slots.get(key) ?? { group, attributes: [] };
    slot.attributes.push(row);
    slots.set(key, slot);
  }
  return [...slots].map(([key, item]) => ({
    key,
    item,
    state: allIgnored(item.attributes) ? "ignored" : "active",
  }));
}

/**
 * Orphan maintainers (no longer associated with any active package) are left out, whether active or ignored.
 * Maintainers added by hand are never orphans, and come last.
 * Also lists what the maintainers of a selection have in common.
 */
export function maintainerRows(
  maintainers: Record<string, { maintainer: Maintainer; status: ItemState; orphan: boolean }>,
): ItemRow<Maintainer>[] {
  const rows = Object.entries(maintainers)
    .filter(([, { orphan }]) => !orphan)
    .map(([githubId, { maintainer, status }]) => ({
      key: githubId,
      item: maintainer,
      state: status,
    }));
  const byHandle = (row: ItemRow<Maintainer>) => row.item.github.toLowerCase();
  return [
    ...sortedRows(
      rows.filter((row) => row.state !== "added"),
      byHandle,
    ),
    ...sortedRows(
      rows.filter((row) => row.state === "added"),
      byHandle,
    ),
  ];
}

/** Whether the suggestion came with any maintainer, i.e. not only maintainers added by hand. */
export function hasOriginalMaintainers(maintainers: SuggestionMaintainers): boolean {
  return Object.values(maintainers).some(({ status }) => status !== "added");
}
