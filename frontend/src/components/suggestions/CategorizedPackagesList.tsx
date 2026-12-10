import type { PackageGroup, SuggestionPackages } from "@/api/generated/models";
import { Package } from "./Package";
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
  return (
    <SuggestionItemCollection
      rows={rows}
      label={<SuggestionSectionHeading section="packages" />}
      testId={`suggestion-${suggestionId}-packages`}
      dividers
      header={
        tooManyMatches && (
          <p>
            Too many packages matched this CVE to list them. Add the affected packages manually.
          </p>
        )
      }
      ignoredCount={ignoredRows(rows.flatMap((row) => row.item.attributes)).length}
      renderRow={({ item }, showIgnored) => (
        <Package
          slot={item}
          suggestionId={suggestionId}
          editable={editable}
          showIgnored={showIgnored}
        />
      )}
      footer={editable && <PackageAddForm suggestionId={suggestionId} />}
    />
  );
}
