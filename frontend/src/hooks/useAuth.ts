import { useQuery } from "@tanstack/react-query";
import { ApiError } from "@/api/client";
import { getV1MeRetrieveQueryKey, v1MeRetrieve } from "@/api/generated/endpoints";
import { getCsrfToken } from "@/utils/csrf";

export function useAuth() {
  const { data, isLoading, error } = useQuery({
    queryKey: getV1MeRetrieveQueryKey(),
    queryFn: async ({ signal }) => {
      try {
        return await v1MeRetrieve(undefined, signal);
      } catch (e) {
        // NOTE(@florentc): a 401 is the normal "logged out" answer, not a failure.
        // Returning null keeps the query in a success state and avoids refetching over and over.
        if (e instanceof ApiError && e.status === 401) return null;
        throw e;
      }
    },
    staleTime: Infinity, // login and logout both reload the page
    retry: false,
  });

  return {
    user: data ?? null,
    isAuthenticated: data != null,
    isLoading,
    error,
  };
}

/** Whether the user may edit suggestions, mirroring the permission the API enforces. */
export function useCanEditSuggestions(): boolean {
  const { user } = useAuth();
  return Boolean(user?.is_committer || user?.is_admin);
}

/** Builds and submits a hidden POST form (handles the CSRF token + server-side redirect). */
function submitForm(action: string, fields: Record<string, string>): void {
  const form = document.createElement("form");
  form.method = "POST";
  form.action = action;

  const csrfInput = document.createElement("input");
  csrfInput.type = "hidden";
  csrfInput.name = "csrfmiddlewaretoken";
  csrfInput.value = getCsrfToken() ?? "";
  form.appendChild(csrfInput);

  for (const [name, value] of Object.entries(fields)) {
    const input = document.createElement("input");
    input.type = "hidden";
    input.name = name;
    input.value = value;
    form.appendChild(input);
  }

  document.body.appendChild(form);
  form.submit();
}

/**
 * Initiates GitHub login via allauth's headless API.
 * https://docs.allauth.org/en/latest/headless/index.html
 */
export function login(): void {
  submitForm("/_allauth/browser/v1/auth/provider/redirect", {
    provider: "github",
    process: "login",
    callback_url: "/",
  });
}

export function logout(): void {
  // Form submission to allauth's logout endpoint (handles redirect server-side)
  submitForm("/accounts/logout/", { next: "/" });
}
