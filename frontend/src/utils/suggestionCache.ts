/**
 * The same suggestion can be cached in:
 * - the detail query
 * - embedded in one or more paginated list pages (`getListSuggestionsQueryKey`)
 * - embedded in an issue list page, or an issue detail query (`suggestions`)
 * - embedded in a notification list page, or a notification detail query (`suggestion`)
 * These helpers aim to maintain coherent caches across all of the above.
 */
import type { QueryClient, QueryFilters, QueryKey } from "@tanstack/react-query";
import {
  getGetSuggestionActivityLogQueryKey,
  getGetSuggestionQueryKey,
  getGetSuggestionsSharedStateQueryKey,
  getListIssuesQueryKey,
  getListNotificationsQueryKey,
  getListSuggestionsQueryKey,
} from "@/api/generated/endpoints";
import type {
  Issue,
  ListSuggestionsParams,
  Notification,
  PaginatedIssueList,
  PaginatedNotificationList,
  PaginatedSuggestionList,
  Suggestion,
} from "@/api/generated/models";
import { mapPreservingIdentity } from "@/utils/array";

const listQueryKeyPrefix = getListSuggestionsQueryKey();
const suggestionsUrl = listQueryKeyPrefix[0];
const sharedStateQueryKeyPrefix = getGetSuggestionsSharedStateQueryKey();
const listIssuesUrl = getListIssuesQueryKey()[0];
const listNotificationsUrl = getListNotificationsQueryKey()[0];

// Matches only the suggestion detail endpoint
// Not sub-resources under it such as `/api/v1/suggestions/42/activity_log`.
const detailUrlPattern = new RegExp(`^${listQueryKeyPrefix[0]}/\\d+$`);

// Matches only the issue detail endpoint (`/api/v1/issues/<code>`)
// Not sub-resources under it.
const issueDetailUrlPattern = new RegExp(`^${listIssuesUrl}/[^/]+$`);

// Matches only the notification detail endpoint (`/api/v1/notifications/<id>`)
// Not sub-resources/actions under it (e.g. `/api/v1/notifications/mark-all-read`).
const notificationDetailUrlPattern = new RegExp(`^${listNotificationsUrl}/\\d+$`);

// Matches only the suggestion by-cve lookup endpoint (`/api/v1/suggestions/by-cve/<cve_id>`)
const byCveUrlPattern = new RegExp(`^${listQueryKeyPrefix[0]}/by-cve/[^/]+$`);

// Common query key prefix regardless of query params (e.g. activity log)
function detailQueryKeyPrefix(id: number) {
  return getGetSuggestionQueryKey(id);
}

/** Looks up a suggestion wherever it may be cached: detail/list, or embedded in issues/notifications. */
export function getCachedSuggestion(queryClient: QueryClient, id: number): Suggestion | undefined {
  for (const query of queryClient.getQueryCache().getAll()) {
    const found = extractEmbeddedSuggestions(query.queryKey, query.state.data).find(
      (s) => s.id === id,
    );
    if (found) return found;
  }
  return undefined;
}

function isIssueDetailQuery(queryKey: QueryKey): boolean {
  return typeof queryKey[0] === "string" && issueDetailUrlPattern.test(queryKey[0]);
}

function isNotificationDetailQuery(queryKey: QueryKey): boolean {
  return typeof queryKey[0] === "string" && notificationDetailUrlPattern.test(queryKey[0]);
}

// Every query that may hold a copy of the suggestion, whether as the detail or embedded in a list or issue or notification.
function suggestionQueryFilters(id: number): QueryFilters[] {
  return [
    { queryKey: detailQueryKeyPrefix(id) },
    { queryKey: listQueryKeyPrefix },
    { queryKey: getListIssuesQueryKey() },
    { predicate: (query) => isIssueDetailQuery(query.queryKey) },
    { queryKey: getListNotificationsQueryKey() },
    { predicate: (query) => isNotificationDetailQuery(query.queryKey) },
  ];
}

export async function cancelCachedSuggestionQueries(
  queryClient: QueryClient,
  id: number,
): Promise<void> {
  await Promise.all(
    suggestionQueryFilters(id).map((filters) => queryClient.cancelQueries(filters)),
  );
}

/** Patches a single suggestion (by id) wherever it may be cached, by id equality. */
export function setCachedSuggestion(
  queryClient: QueryClient,
  id: number,
  updater: (prev: Suggestion) => Suggestion,
): void {
  patchCachedSuggestionsMatching(queryClient, (s) => s.id === id, updater);
}

export function invalidateCachedSuggestion(queryClient: QueryClient, id: number): void {
  for (const filters of suggestionQueryFilters(id)) {
    queryClient.invalidateQueries(filters);
  }
}

/**
 * Refetches every cached suggestion, wherever it is cached, and what selections of suggestions have in common.
 * For changes to suggestions not known in advance, such as bulk operations.
 */
export function invalidateAllCachedSuggestions(queryClient: QueryClient): void {
  // Suggestion lists and details, their activity logs, CVE lookups and shared states.
  queryClient.invalidateQueries({
    predicate: (query) => {
      const url = query.queryKey[0];
      return (
        typeof url === "string" && (url === suggestionsUrl || url.startsWith(`${suggestionsUrl}/`))
      );
    },
  });
  queryClient.invalidateQueries({ queryKey: getListIssuesQueryKey() });
  queryClient.invalidateQueries({ predicate: (query) => isIssueDetailQuery(query.queryKey) });
  queryClient.invalidateQueries({ queryKey: getListNotificationsQueryKey() });
  queryClient.invalidateQueries({
    predicate: (query) => isNotificationDetailQuery(query.queryKey),
  });
}

/**
 * Refetches what selections of suggestions have in common, if shown, since any change to a suggestion may alter it.
 * Meant to run once a change is settled server-side: an optimistic update happens before it is.
 */
export function invalidateSharedState(queryClient: QueryClient): void {
  queryClient.invalidateQueries({ queryKey: sharedStateQueryKeyPrefix });
}

/** Refetches the activity log of a suggestion, e.g. after a mutation created a new entry server-side. */
export function invalidateActivityLog(queryClient: QueryClient, id: number): void {
  queryClient.invalidateQueries({ queryKey: getGetSuggestionActivityLogQueryKey(id) });
}

/**
 * Mark queries under stale refresh when component is mounted again in the future without refetching fresh data right now.
 * Used when a mutation may move a suggestion in/out of a filtered list to keep showing the old suggestion in faded form.
 */
export function staleQuietly(queryClient: QueryClient, queryKeyPrefix: QueryKey): void {
  queryClient.invalidateQueries({ queryKey: queryKeyPrefix, refetchType: "none" });
}

/** Empty every cached suggestion list page filtered to the issue draft (`in_issue_draft: true`). */
export function clearCachedIssueDraftLists(queryClient: QueryClient): void {
  const draftListQueries = queryClient.getQueryCache().findAll({
    queryKey: listQueryKeyPrefix,
    predicate: (query) =>
      (query.queryKey[1] as ListSuggestionsParams | undefined)?.in_issue_draft === true,
  });
  for (const query of draftListQueries) {
    queryClient.setQueryData<PaginatedSuggestionList>(query.queryKey, (prev) =>
      prev ? { ...prev, results: [], count: 0, next: null, previous: null } : prev,
    );
  }
}

/**
 * Patches every cached copy of a suggestion matching `predicate`, wherever it may be cached or
 * embedded: the suggestion detail query, the standalone suggestion list, embedded in an issue
 * list/detail, and embedded in a notification list/detail.
 */
export function patchCachedSuggestionsMatching(
  queryClient: QueryClient,
  predicate: (suggestion: Suggestion) => boolean,
  updater: (suggestion: Suggestion) => Suggestion,
): void {
  // Suggestion detail
  queryClient.setQueriesData<Suggestion>(
    {
      predicate: (query) =>
        typeof query.queryKey[0] === "string" && detailUrlPattern.test(query.queryKey[0]),
    },
    (prev) => (prev && predicate(prev) ? updater(prev) : prev),
  );

  const patch = (s: Suggestion) => (predicate(s) ? updater(s) : s);
  const patchEmbedded = (s: number | Suggestion) => (isEmbeddedSuggestion(s) ? patch(s) : s);

  // Standalone suggestion list
  queryClient.setQueriesData<PaginatedSuggestionList>({ queryKey: listQueryKeyPrefix }, (prev) => {
    if (!prev) return prev;
    const results = mapPreservingIdentity(prev.results, patch);
    return results === prev.results ? prev : { ...prev, results };
  });

  // Embedded in issue list pages
  queryClient.setQueriesData<PaginatedIssueList>({ queryKey: getListIssuesQueryKey() }, (prev) => {
    if (!prev) return prev;
    const results = mapPreservingIdentity(prev.results, (issue) => {
      const suggestions = mapPreservingIdentity(issue.suggestions, patchEmbedded);
      return suggestions === issue.suggestions ? issue : { ...issue, suggestions };
    });
    return results === prev.results ? prev : { ...prev, results };
  });

  // Embedded in an issue detail query
  queryClient.setQueriesData<Issue>(
    { predicate: (query) => isIssueDetailQuery(query.queryKey) },
    (prev) => {
      if (!prev) return prev;
      const suggestions = mapPreservingIdentity(prev.suggestions, patchEmbedded);
      return suggestions === prev.suggestions ? prev : { ...prev, suggestions };
    },
  );

  // Embedded in notification list pages
  queryClient.setQueriesData<PaginatedNotificationList>(
    { queryKey: getListNotificationsQueryKey() },
    (prev) => {
      if (!prev) return prev;
      const results = mapPreservingIdentity(prev.results, (n) =>
        n.suggestion && predicate(n.suggestion) ? { ...n, suggestion: updater(n.suggestion) } : n,
      );
      return results === prev.results ? prev : { ...prev, results };
    },
  );

  // Embedded in a notification detail query
  queryClient.setQueriesData<Notification>(
    { predicate: (query) => isNotificationDetailQuery(query.queryKey) },
    (prev) =>
      prev?.suggestion && predicate(prev.suggestion)
        ? { ...prev, suggestion: updater(prev.suggestion) }
        : prev,
  );
}

/**
 * Extract suggestions embedded in a query response (suggestion list/detail, or issue list/detail).
 */
function extractEmbeddedSuggestions(queryKey: QueryKey, data: unknown): Suggestion[] {
  const url = typeof queryKey[0] === "string" ? queryKey[0] : undefined;
  if (!url || !data) return [];

  if (url === listQueryKeyPrefix[0]) {
    return (data as PaginatedSuggestionList).results ?? [];
  }
  if (detailUrlPattern.test(url)) {
    return [data as Suggestion];
  }
  if (byCveUrlPattern.test(url)) {
    return [data as Suggestion];
  }
  if (url === listIssuesUrl) {
    const issues = (data as PaginatedIssueList).results ?? [];
    return issues.flatMap((issue) => issue.suggestions.filter(isEmbeddedSuggestion));
  }
  if (issueDetailUrlPattern.test(url)) {
    return (data as Issue).suggestions.filter(isEmbeddedSuggestion);
  }
  if (url === listNotificationsUrl) {
    const notifications = (data as PaginatedNotificationList).results ?? [];
    return notifications.map((n) => n.suggestion).filter((s): s is Suggestion => s != null);
  }
  if (notificationDetailUrlPattern.test(url)) {
    const suggestion = (data as Notification).suggestion;
    return suggestion ? [suggestion] : [];
  }

  return [];
}

function isEmbeddedSuggestion(item: number | Suggestion): item is Suggestion {
  return typeof item === "object";
}

/**
 * Seeds the activity-log query cache for suggestion embedded in a successful query response, as soon as that response is cached.
 *
 * Avoids firing a redundant activity log refetches on component mount.
 */
export function syncEmbeddedActivityLogs(
  queryClient: QueryClient,
  queryKey: QueryKey,
  data: unknown,
): void {
  for (const suggestion of extractEmbeddedSuggestions(queryKey, data)) {
    if (!suggestion.activity_log) continue;
    queryClient.setQueryData(getGetSuggestionActivityLogQueryKey(suggestion.id), [
      ...suggestion.activity_log,
    ]);
  }
}

/**
 * Seeds the by-id suggestion detail query cache from a successful by-cve lookup response.
 *
 * Browsing to a suggestion detail `by-cve` redirects to the `by-id` URL once it fetches the suggestion from API.
 * Pre-populating the `by-id` cache means the redirect won't trigger a redundant `by-id` request.
 */
export function seedSuggestionDetailFromByCve(
  queryClient: QueryClient,
  queryKey: QueryKey,
  data: unknown,
): void {
  const url = typeof queryKey[0] === "string" ? queryKey[0] : undefined;
  if (!url || !data || !byCveUrlPattern.test(url)) return;

  const suggestion = data as Suggestion;
  queryClient.setQueryData(
    getGetSuggestionQueryKey(suggestion.id, { activity_log: true }),
    suggestion,
  );
}
