import {
  LinkIcon,
  type LucideIcon,
  SaveIcon,
  UnlinkIcon,
  UserMinusIcon,
  UserPlusIcon,
} from "lucide-preact";
import type { ComponentChildren } from "preact";
import { useState } from "preact/hooks";
import { useGetSuggestionsSharedState } from "@/api/generated/endpoints";
import type {
  GetSuggestionsSharedStateParams,
  SuggestionSharedState,
} from "@/api/generated/models";
import { InlineIcon } from "@/components/ui/InlineIcon";
import { Skeleton } from "@/components/ui/Skeleton";
import { useBulkSuggestionOperations } from "@/hooks/useBulkSuggestionOperations";
import { getApiErrorMessage } from "@/utils/apiError";
import { IgnoreRestoreButton } from "./IgnoreRestoreButton";
import { MaintainerIdentity } from "./Maintainer";
import { Package, type PackageActions } from "./Package";
import { ReferenceLabel } from "./Reference";
import { SuggestionItemCollection, SuggestionItemRow } from "./SuggestionItemCollection";
import { SuggestionSectionHeading } from "./SuggestionSectionHeadings";
import { SuggestionStatus } from "./SuggestionStatus";
import { StatusActionButtons, statusTransitions } from "./SuggestionStatusActions";
import {
  type ItemState,
  ignoredRows,
  maintainerRows,
  referenceRows,
  sharedPackageSlotRows,
} from "./suggestionItems";

type Props = {
  selection: GetSuggestionsSharedStateParams;
};

/**
 * The bulk operations on every suggestion of a selection, laid out like a suggestion.
 * Only the operations allowed by what the selected suggestions have in common are offered.
 */
export function BulkOperationsPanel({ selection }: Props) {
  const { data, isLoading, isError, error } = useGetSuggestionsSharedState(selection);

  if (isLoading) return <Skeleton width="100%" height="6em" />;
  if (isError || !data) {
    return (
      <p className="rounded box bg-faint-red">
        Failed to load bulk operations: {getApiErrorMessage(error)}
      </p>
    );
  }
  return <Operations state={data} selection={selection} />;
}

type OperationsProps = Props & { state: SuggestionSharedState };

function Operations({ state, selection: params }: OperationsProps) {
  const operations = useBulkSuggestionOperations();
  const disabled = operations.isPending;

  const { status } = state;
  const { canAccept, canDismiss, canBundle } = statusTransitions(status);
  const inIssueDraft = state.in_issue_draft;

  // Dismissed and published suggestions no longer accept changes to their references, packages and maintainers.
  const references = state.editable ? referenceRows(state.url_references) : [];
  const packages = state.editable
    ? sharedPackageSlotRows(state.packages, state.package_groups)
    : [];
  const maintainers = state.editable ? maintainerRows(state.maintainers) : [];
  const packageActions: PackageActions = {
    setIgnored: (attributes, ignored) =>
      operations.packages.mutate({ params, data: { package_attributes: attributes, ignored } }),
    isPending: () => disabled,
  };

  const hasAnyOperation =
    canAccept ||
    canDismiss ||
    canBundle ||
    state.comment !== null ||
    references.length + packages.length + maintainers.length > 0;

  if (!hasAnyOperation) {
    return <p className="text-gray">The selected suggestions have nothing in common to edit.</p>;
  }

  return (
    <div className="column gap-big">
      {/* Header */}
      {status ? (
        <SuggestionStatus status={status} />
      ) : (
        <p className="text-gray">The selected suggestions have different statuses.</p>
      )}

      {!state.editable && (
        <p className="text-gray">
          Some selected suggestions are dismissed or published: their references, packages and
          maintainers cannot be edited.
        </p>
      )}

      <div className="column gap">
        {references.length > 0 && (
          <SuggestionItemCollection
            rows={references}
            label={<SuggestionSectionHeading section="references" />}
            testId="bulk-references"
            renderRow={({ item, state: itemState }) => (
              <BulkItemRow
                state={itemState}
                icons={[UnlinkIcon, LinkIcon]}
                disabled={disabled}
                onToggle={(ignored) =>
                  operations.references.mutate({
                    params,
                    data: { reference_url: item.url, ignored },
                  })
                }
              >
                <ReferenceLabel reference={item} />
              </BulkItemRow>
            )}
          />
        )}

        {packages.length > 0 && (
          <SuggestionItemCollection
            rows={packages}
            label={<SuggestionSectionHeading section="packages" />}
            testId="bulk-packages"
            dividers
            ignoredCount={ignoredRows(packages.flatMap((row) => row.item.attributes)).length}
            renderRow={({ item }, showIgnored) => (
              <Package slot={item} actions={packageActions} showIgnored={showIgnored} />
            )}
          />
        )}

        {maintainers.length > 0 && (
          <SuggestionItemCollection
            rows={maintainers}
            label={<SuggestionSectionHeading section="maintainers" />}
            testId="bulk-maintainers"
            renderRow={({ item, state: itemState }) => (
              <BulkItemRow
                state={itemState}
                icons={[UserMinusIcon, UserPlusIcon]}
                disabled={disabled}
                onToggle={(ignored) =>
                  operations.maintainers.mutate({
                    params,
                    data: { github_id: item.github_id, ignored },
                  })
                }
              >
                <MaintainerIdentity maintainer={item} />
              </BulkItemRow>
            )}
          />
        )}
      </div>

      {/* Footer */}
      <div data-testid="bulk-comment">
        {state.comment === null ? (
          <p className="text-gray">The selected suggestions hold different comments.</p>
        ) : (
          // Keyed by the shared comment, so that a refetched comment replaces the edited one.
          <CommentEditor
            key={state.comment}
            comment={state.comment}
            disabled={disabled}
            pending={operations.comment.isPending}
            onSave={(comment) => operations.comment.mutate({ params, data: { comment } })}
          />
        )}
      </div>

      {(canAccept || canDismiss || canBundle) && (
        <StatusActionButtons
          onAccept={
            canAccept
              ? () => operations.status.mutate({ params, data: { status: "accepted" } })
              : undefined
          }
          onDismiss={
            canDismiss
              ? (rejectionReason) =>
                  operations.status.mutate({
                    params,
                    data: { status: "rejected", rejection_reason: rejectionReason },
                  })
              : undefined
          }
          statusPending={operations.status.isPending}
          hasComment={Boolean(state.comment)}
          bundle={
            // Bundling a selection partly in the issue draft would be ambiguous.
            canBundle && inIssueDraft !== null
              ? {
                  inIssueDraft,
                  onToggle: () =>
                    operations.bundle.mutate({ params, data: { in_issue_draft: !inIssueDraft } }),
                  pending: operations.bundle.isPending,
                }
              : undefined
          }
          testId="bulk-status"
        />
      )}
    </div>
  );
}

/**
 * Rows of the shared maintainers, sorted by handle.
 */
type BulkItemRowProps = {
  state: ItemState;
  /** The icons of the ignore and the restore buttons. */
  icons: [LucideIcon, LucideIcon];
  disabled: boolean;
  /** Called with whether the item gets ignored. */
  onToggle: (ignored: boolean) => void;
  children: ComponentChildren;
};

function BulkItemRow({ state, icons, disabled, onToggle, children }: BulkItemRowProps) {
  const ignored = state === "ignored";
  return (
    <SuggestionItemRow
      ignored={ignored}
      action={
        <IgnoreRestoreButton
          action={ignored ? "restore" : "ignore"}
          icon={ignored ? icons[1] : icons[0]}
          onClick={() => onToggle(!ignored)}
          disabled={disabled}
        />
      }
    >
      <div>{children}</div>
    </SuggestionItemRow>
  );
}

type CommentEditorProps = {
  comment: string;
  disabled: boolean;
  pending: boolean;
  onSave: (comment: string) => void;
};

// NOTE(@florentc): Unlike a suggestion's comment, saving is explicit, since it overwrites the comment of every selected suggestion.
function CommentEditor({ comment, disabled, pending, onSave }: CommentEditorProps) {
  const [value, setValue] = useState(comment);
  return (
    <div className="column gap-small">
      <textarea
        className="box rounded border monospace full-width"
        value={value}
        onInput={(e) => setValue(e.currentTarget.value)}
        placeholder="Comment shared by every selected suggestion"
        aria-label="Shared comment"
        maxLength={1000}
        rows={3}
      />
      <div className="row justify-right">
        <button
          type="button"
          className="btn btn-green"
          onClick={() => onSave(value)}
          disabled={disabled || value === comment}
        >
          <InlineIcon icon={SaveIcon} pending={pending} />
          Save comment
        </button>
      </div>
    </div>
  );
}
