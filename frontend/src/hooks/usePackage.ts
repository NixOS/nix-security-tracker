import { useMutationState, useQueryClient } from "@tanstack/react-query";
import {
  getListSuggestionsQueryKey,
  useAddSuggestionPackage,
  useDeleteSuggestionPackage,
  useUpdateSuggestionPackage,
} from "@/api/generated/endpoints";
import type {
  DeleteSuggestionPackageParams,
  PatchedSuggestionPackageUpdate,
  SuggestionMaintainers,
  SuggestionPackages,
} from "@/api/generated/models";
import { optimisticSuggestionHandlers, withStatus } from "@/hooks/optimisticSuggestion";
import {
  invalidateActivityLog,
  invalidateCachedSuggestion,
  invalidateSharedState,
  staleQuietly,
} from "@/utils/suggestionCache";

type MutationVars = { id: number; data: PatchedSuggestionPackageUpdate };

/** Shared by the mutations that ignore, restore or delete packages of a suggestion, to tell which packages are pending. */
function packageMutationKey(suggestionId: number) {
  return ["suggestionPackages", suggestionId];
}

/** The packages of a suggestion that are being ignored, restored or deleted. */
export function usePendingPackageAttributes(suggestionId: number): Set<string> {
  const pending = useMutationState({
    filters: { mutationKey: packageMutationKey(suggestionId), status: "pending" },
    select: (mutation) => {
      const vars = mutation.state.variables as MutationVars | DeleteMutationVars | undefined;
      if (!vars) return [];
      return "data" in vars ? (vars.data.package_attributes ?? []) : vars.params.package_attributes;
    },
  });
  return new Set(pending.flat());
}

export function usePackageMutation(suggestionId: number) {
  const queryClient = useQueryClient();

  return useUpdateSuggestionPackage({
    mutation: {
      mutationKey: packageMutationKey(suggestionId),
      ...optimisticSuggestionHandlers(queryClient, suggestionId, {
        patch: (prev, { data: { package_attributes, ignored } }: MutationVars) => {
          if (!package_attributes?.length) return prev;

          let packages = prev.packages;
          for (const attr of package_attributes) {
            packages = withStatus(packages, attr, ignored ? "ignored" : "active");
          }

          // Packages becoming active or ignored change which maintainers are orphans.
          // The alternative is to invalidate the whole suggestion to fetch it back from the server.
          // Doing it quickly here in the frontend makes it possible to have instant optimistic update.
          const maintainers = recomputeOrphans(packages, prev.maintainers);

          return { ...prev, packages, maintainers };
        },
        errorTitle: ({ data }) =>
          `Failed to ${data.ignored ? "ignore" : "restore"} ${(data.package_attributes?.length ?? 0) > 1 ? "packages" : "package"}`,
        conflictTitle: ({ data }) =>
          `${(data.package_attributes?.length ?? 0) > 1 ? "Packages" : "Package"} already ${data.ignored ? "ignored" : "restored"}`,
        onSuccess: () => {
          // A new activity log entry is created server-side.
          // The suggestion cache is correct via the optimistic update.
          invalidateActivityLog(queryClient, suggestionId);
          // A package moving in/out of `active` can affect the "with package" list filter.
          staleQuietly(queryClient, getListSuggestionsQueryKey());
        },
      }),
    },
  });
}

export function useAddPackageMutation(suggestionId: number) {
  // No optimistic update: the server checks the attribute exists and computes the package's data.
  const queryClient = useQueryClient();

  return useAddSuggestionPackage({
    mutation: {
      onSuccess: () => {
        invalidateCachedSuggestion(queryClient, suggestionId);
        invalidateActivityLog(queryClient, suggestionId);
        staleQuietly(queryClient, getListSuggestionsQueryKey());
      },
      onSettled: () => invalidateSharedState(queryClient),
    },
  });
}

type DeleteMutationVars = { id: number; params: DeleteSuggestionPackageParams };

export function useDeletePackageMutation(suggestionId: number) {
  const queryClient = useQueryClient();

  return useDeleteSuggestionPackage({
    mutation: {
      mutationKey: packageMutationKey(suggestionId),
      ...optimisticSuggestionHandlers(queryClient, suggestionId, {
        patch: (prev, { params }: DeleteMutationVars) => {
          // Packages the matcher found too stay, which only the server knows.
          const packages = { ...prev.packages };
          for (const attr of params.package_attributes) {
            delete packages[attr];
          }
          const unavailable_packages = prev.unavailable_packages.filter(
            (attr) => !params.package_attributes.includes(attr),
          );
          return { ...prev, packages, unavailable_packages };
        },
        errorTitle: ({ params }) =>
          `Failed to delete ${params.package_attributes.length > 1 ? "packages" : "package"}`,
        conflictTitle: ({ params }) =>
          `${params.package_attributes.length > 1 ? "Packages" : "Package"} already deleted`,
        onSuccess: () => {
          // The maintainers of the deleted package go away too, which only the server knows.
          invalidateCachedSuggestion(queryClient, suggestionId);
          invalidateActivityLog(queryClient, suggestionId);
          staleQuietly(queryClient, getListSuggestionsQueryKey());
        },
      }),
    },
  });
}

/**
 * Client-side port of the orphan rule of `categorize_maintainers`.
 * Used to give instant feedback (in the maintainer section) to the user when a package is ignored/restored.
 */
function recomputeOrphans(
  packages: SuggestionPackages,
  maintainers: SuggestionMaintainers,
): SuggestionMaintainers {
  const activePackageMaintainerIds = new Set(
    Object.values(packages)
      .filter(({ status }) => status === "active")
      .flatMap(({ package: pkg }) => pkg.maintainer_ids.map(String)),
  );
  return Object.fromEntries(
    Object.entries(maintainers).map(([githubId, entry]) => [
      githubId,
      { ...entry, orphan: entry.status !== "added" && !activePackageMaintainerIds.has(githubId) },
    ]),
  );
}
