import { ChevronDownIcon, ChevronRightIcon } from "lucide-preact";
import type { ComponentChildren } from "preact";
import { useRef, useState } from "preact/hooks";
import type { GetSuggestionsSharedStateParams } from "@/api/generated/models";
import { Collapsible } from "@/components/ui/Collapsible";
import { InlineIcon } from "@/components/ui/InlineIcon";
import { useCanEditSuggestions } from "@/hooks/useAuth";
import { hasSelectionFilter } from "@/hooks/useSuggestionListFilters";
import styles from "./BulkOperations.module.css";
import { BulkOperationsPanel } from "./BulkOperationsPanel";

// FIXME(@florentc): Must match the bulk operation limit of the API (API_BULK_MAX_AFFECTED).
const BULK_MAX_AFFECTED = 1000;

type Props = {
  /** The suggestions the operations apply to. */
  selection: GetSuggestionsSharedStateParams;
  /** Number of suggestions in the selection, undefined while unknown. */
  count: number | undefined;
  /** Shown at the end of the header, e.g. how many suggestions match, also to users who may not edit. */
  summary?: ComponentChildren;
};

/**
 * The bulk operations on every suggestion of a selection, for users who may edit suggestions.
 * When they can be unfolded, the header looks like a button.
 * Unfolded, the operations and their toggle stand out in a framed zone.
 */
export function BulkOperations({ selection, count, summary }: Props) {
  const canEdit = useCanEditSuggestions();

  // The operations are open for one selection only, so that changing the filters closes them.
  const selectionKey = JSON.stringify(selection);
  const [openFor, setOpenFor] = useState<string | null>(null);
  const filtered = hasSelectionFilter(selection);
  // While the count is unknown (e.g. loading another page), the operations stay as they were.
  const allowed = filtered && (count === undefined || count <= BULK_MAX_AFFECTED);
  const open = allowed && openFor === selectionKey;
  const openable = allowed && (open || Boolean(count));

  // NOTE(@florentc): Closing on a change of filters, the operations stay mounted while they fold away.
  // They keep showing the selection they were opened for until then, rather than fetching the new one.
  const openedSelection = useRef(selection);
  if (open) openedSelection.current = selection;

  if (!canEdit) return <div className="row justify-right">{summary}</div>;

  return (
    <section
      className={styles.zone}
      aria-label="Bulk operations"
      data-openable={openable || undefined}
    >
      <header className={`row gap centered ${styles.header}`} data-testid="bulk-operations-bar">
        <BulkToggle
          filtered={filtered}
          count={count}
          open={open}
          disabled={!openable}
          onToggle={() => setOpenFor(open ? null : selectionKey)}
        />
        <div className={styles.summary}>{summary}</div>
      </header>
      <Collapsible open={open}>
        <div className={styles.operations} data-testid="bulk-operations-panel">
          <BulkOperationsPanel selection={openedSelection.current} />
        </div>
      </Collapsible>
    </section>
  );
}

type ToggleProps = {
  filtered: boolean;
  count: number | undefined;
  open: boolean;
  disabled: boolean;
  onToggle: () => void;
};

function BulkToggle({ filtered, count, open, disabled, onToggle }: ToggleProps) {
  if (!filtered) {
    return <span className="text-gray">Add a filter to enable bulk operations</span>;
  }
  if (count !== undefined && count > BULK_MAX_AFFECTED) {
    return (
      <span className="text-gray">
        Narrow down to {BULK_MAX_AFFECTED} or fewer for bulk operations
      </span>
    );
  }
  return (
    <button
      type="button"
      className={styles.toggle}
      onClick={onToggle}
      aria-expanded={open}
      disabled={disabled}
    >
      <InlineIcon icon={open ? ChevronDownIcon : ChevronRightIcon} />
      Bulk operations
    </button>
  );
}
