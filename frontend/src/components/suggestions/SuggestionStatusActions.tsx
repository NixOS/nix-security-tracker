import { LayersMinusIcon, LayersPlusIcon, PenToolIcon, SendIcon, Trash2Icon } from "lucide-preact";
import type { ComponentChild } from "preact";
import type { SuggestionStatusEnum, SuggestionStatusRejectionReason } from "@/api/generated/models";
import { InlineIcon } from "@/components/ui/InlineIcon";
import { Menu } from "@/components/ui/Menu";
import { useSuggestionBundleMutation } from "@/hooks/useSuggestionBundle";
import { useSuggestionPublishMutation } from "@/hooks/useSuggestionPublish";
import { useSuggestionStatusMutation } from "@/hooks/useSuggestionStatus";

/**
 * What can be done from a status, for one suggestion or for several sharing it.
 * Without a shared status, nothing can.
 */
export function statusTransitions(status: SuggestionStatusEnum | null) {
  return {
    canAccept: status === "pending" || status === "rejected",
    canDismiss: status === "pending" || status === "accepted",
    canBundle: status === "accepted",
  };
}

type Props = {
  suggestionId: number;
  status: SuggestionStatusEnum;
  comment?: string | null;
  inIssueDraft?: boolean;
  children?: ComponentChild; // Component to insert between the status change buttons: e.g. comment in compact mode
};

export function SuggestionStatusActions({
  suggestionId,
  status,
  comment,
  inIssueDraft = false,
  children,
}: Props) {
  const mutation = useSuggestionStatusMutation(suggestionId);
  const bundleMutation = useSuggestionBundleMutation(suggestionId);
  const publishMutation = useSuggestionPublishMutation(suggestionId);

  if (status === "published") {
    return null;
  }

  const { canAccept, canDismiss, canBundle } = statusTransitions(status);
  return (
    <StatusActionButtons
      onAccept={
        canAccept
          ? () => mutation.mutate({ id: suggestionId, data: { status: "accepted" } })
          : undefined
      }
      onDismiss={
        canDismiss
          ? (rejectionReason) =>
              mutation.mutate({
                id: suggestionId,
                data: { status: "rejected", rejection_reason: rejectionReason },
              })
          : undefined
      }
      statusPending={mutation.isPending}
      hasComment={Boolean(comment)}
      bundle={
        canBundle
          ? {
              inIssueDraft,
              onToggle: () =>
                bundleMutation.mutate({
                  id: suggestionId,
                  data: { in_issue_draft: !inIssueDraft },
                }),
              pending: bundleMutation.isPending,
            }
          : undefined
      }
      publish={{
        onPublish: () => publishMutation.mutate({ id: suggestionId }),
        pending: publishMutation.isPending,
      }}
      testId={`suggestion-${suggestionId}-status-actions`}
    >
      {children}
    </StatusActionButtons>
  );
}

type ButtonsProps = {
  /** Accepting is offered only when set. */
  onAccept?: () => void;
  /** Dismissing is offered only when set. */
  onDismiss?: (rejectionReason: SuggestionStatusRejectionReason) => void;
  /** Whether a status change is in flight. */
  statusPending: boolean;
  /** Dismissing with a comment requires one. */
  hasComment: boolean;
  /** Bundling into the issue draft is offered only when set. */
  bundle?: { inIssueDraft: boolean; onToggle: () => void; pending: boolean };
  /** Publishing is offered only when set, and only out of the issue draft. */
  publish?: { onPublish: () => void; pending: boolean };
  testId: string;
  /** Inserted between the dismiss and the other buttons. */
  children?: ComponentChild;
};

/**
 * The status change buttons of a suggestion, or of several at once.
 */
export function StatusActionButtons({
  onAccept,
  onDismiss,
  statusPending,
  hasComment,
  bundle,
  publish,
  testId,
  children,
}: ButtonsProps) {
  return (
    <div className="row gap-small centered spread" data-testid={testId}>
      {onDismiss && (
        <Menu
          trigger={
            <div className="btn btn-red">
              <InlineIcon icon={Trash2Icon} />
              Dismiss
            </div>
          }
          items={[
            {
              value: "with-comment",
              label: "With comment",
              onSelect: () => onDismiss(null),
              disabled: statusPending || !hasComment,
            },
            {
              value: "not-in-nixpkgs",
              label: "Not in nixpkgs",
              onSelect: () => onDismiss("not_in_nixpkgs"),
              disabled: statusPending,
            },
            {
              value: "fixed-in-nixpkgs",
              label: "Fixed in Nixpkgs",
              onSelect: () => onDismiss("fixed_in_nixpkgs"),
              disabled: statusPending,
            },
          ]}
        />
      )}
      {children ?? <div></div>}
      {onAccept && (
        <button type="button" className="btn btn-green" onClick={onAccept} disabled={statusPending}>
          <InlineIcon icon={PenToolIcon} pending={statusPending} />
          Accept
        </button>
      )}
      {bundle && (
        <div className="row gap-small centered">
          <button
            type="button"
            className="btn btn-gray"
            onClick={bundle.onToggle}
            disabled={bundle.pending}
          >
            <InlineIcon icon={bundle.inIssueDraft ? LayersMinusIcon : LayersPlusIcon} />
            {bundle.inIssueDraft ? "Unbundle" : "Bundle"}
          </button>
          {publish && !bundle.inIssueDraft && (
            <button
              type="button"
              className="btn btn-green"
              onClick={publish.onPublish}
              disabled={publish.pending}
            >
              <InlineIcon icon={SendIcon} pending={publish.pending} />
              Publish
            </button>
          )}
        </div>
      )}
    </div>
  );
}
