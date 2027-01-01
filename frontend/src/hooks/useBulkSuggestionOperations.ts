import { useQueryClient } from "@tanstack/react-query";
import {
  useBulkBundleSuggestions,
  useBulkChangeSuggestionStatus,
  useBulkUpdateSuggestionComment,
  useBulkUpdateSuggestionMaintainer,
  useBulkUpdateSuggestionPackage,
  useBulkUpdateSuggestionReference,
} from "@/api/generated/endpoints";
import type { BulkResult } from "@/api/generated/models";
import { getApiErrorMessage } from "@/utils/apiError";
import { invalidateAllCachedSuggestions } from "@/utils/suggestionCache";
import { toaster } from "@/utils/toaster";

/**
 * Callbacks for a bulk mutation on the suggestions matching the filters.
 * There is no optimistic update: the server decides which suggestions change, so everything is refetched afterwards, whether it succeeds or fails.
 */
function bulkHandlers(queryClient: ReturnType<typeof useQueryClient>) {
  return {
    onSuccess: (result: BulkResult) => {
      toaster.success({
        title:
          result.affected === 1 ? "Updated 1 suggestion" : `Updated ${result.affected} suggestions`,
      });
    },
    onError: (error: unknown) => {
      toaster.error({ title: "Bulk operation failed", description: getApiErrorMessage(error) });
    },
    onSettled: () => {
      // NOTE(@florentc): A bulk operation does not report which suggestions it changed, and they show up in suggestions, issues and notifications alike.
      // A refused one usually means the page is out of date, and a lost response may hide an applied one.
      invalidateAllCachedSuggestions(queryClient);
    },
  };
}

/** The bulk operations on the suggestions matching the filters, with their toasts and refetches. */
export function useBulkSuggestionOperations() {
  const handlers = bulkHandlers(useQueryClient());

  const status = useBulkChangeSuggestionStatus({ mutation: handlers });
  const bundle = useBulkBundleSuggestions({ mutation: handlers });
  const comment = useBulkUpdateSuggestionComment({ mutation: handlers });
  const packages = useBulkUpdateSuggestionPackage({ mutation: handlers });
  const maintainers = useBulkUpdateSuggestionMaintainer({ mutation: handlers });
  const references = useBulkUpdateSuggestionReference({ mutation: handlers });

  const all = [status, bundle, comment, packages, maintainers, references];
  return {
    status,
    bundle,
    comment,
    packages,
    maintainers,
    references,
    isPending: all.some((mutation) => mutation.isPending),
  };
}
