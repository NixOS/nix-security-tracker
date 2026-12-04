import type { PackageGroup, SuggestionPackages } from "@/api/generated/models";
import {
  useDeletePackageMutation,
  usePackageMutation,
  usePendingPackageAttributes,
} from "@/hooks/usePackage";
import { Package, type PackageActions } from "./Package";
import { PackageAddForm } from "./PackageAddForm";
import { SuggestionItemCollection } from "./SuggestionItemCollection";
import { SuggestionSectionHeading } from "./SuggestionSectionHeadings";
import { ignoredRows, packageSlotRows } from "./suggestionItems";

type Props = {
  suggestionId: number;
  packages: SuggestionPackages;
  /** Packages added by hand that are in no tracked channel. */
  unavailable: readonly string[];
  groups: readonly PackageGroup[];
  /** The matcher found too many packages to list them. */
  tooManyMatches: boolean;
  editable: boolean;
};

export function CategorizedPackagesList({
  suggestionId,
  packages,
  unavailable,
  groups,
  tooManyMatches,
  editable,
}: Props) {
  const rows = packageSlotRows(packages, unavailable, groups);
  const ignoreRestore = usePackageMutation(suggestionId);
  const remove = useDeletePackageMutation(suggestionId);
  const pendingAttributes = usePendingPackageAttributes(suggestionId);
  const actions: PackageActions = {
    setIgnored: (attributes, ignored) =>
      ignoreRestore.mutate({
        id: suggestionId,
        data: { package_attributes: attributes, ignored },
      }),
    remove: (attributes) =>
      remove.mutate({ id: suggestionId, params: { package_attributes: attributes } }),
    isPending: (attributes) => attributes.some((attribute) => pendingAttributes.has(attribute)),
  };
  return (
    <SuggestionItemCollection
      rows={rows}
      label={<SuggestionSectionHeading section="packages" />}
      testId={`suggestion-${suggestionId}-packages`}
      dividers
      header={
        tooManyMatches && (
          <p>This CVE has too many automatic matches. Add the affected packages manually.</p>
        )
      }
      ignoredCount={ignoredRows(rows.flatMap((row) => row.item.attributes)).length}
      renderRow={({ item }, showIgnored) => (
        <Package slot={item} actions={editable ? actions : undefined} showIgnored={showIgnored} />
      )}
      footer={editable && <PackageAddForm suggestionId={suggestionId} />}
    />
  );
}
