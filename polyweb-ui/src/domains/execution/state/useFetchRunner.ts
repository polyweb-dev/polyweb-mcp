import { useCallback, useRef } from "react";
import { apiService } from "@/services/api/polywebApi";
import { cacheOnlyMissMessage } from "@/shared/api/http";
import type { BackendFetchRequest } from "@/domains/execution/api/wire";
import { formatExecutionError } from "@/domains/execution/model/providerError";
import type { FetchRequest, FetchResponse } from "@/domains/execution/model/types";
import { mapFetchResponse } from "@/services/api/mappers";
import { withTimeout } from "@/domains/execution/model/requestUtils";
import { toBackendId } from "@/domains/providers";
import { useAppDispatch } from "@/store/hooks";
import {
  fetchFailed,
  fetchFinished,
  fetchStarted,
  fetchSucceeded,
} from "@/store/playgroundSlice";
import type { DismissToast, ShowToast } from "./projectExecutionContext";
import { useScopedRequest } from "./useScopedRequest";

interface FetchRunnerDeps {
  projectId: string;
  showToast: ShowToast;
  dismissToast?: DismissToast;
  catalogNameOf?: (id: string) => string | undefined;
}

/** Wire body of one project fetch: the server routes across the project bindings. */
export function fetchBody(projectId: string, request: FetchRequest): BackendFetchRequest {
  const mode = request.routingMode ?? (request.providerId ? "require" : "auto");
  return {
    project_id: projectId,
    url: request.url.trim(),
    max_chars: request.maxChars ?? null,
    routing: {
      mode,
      providers: request.providerId ? [toBackendId(request.providerId)] : [],
      allow_fallback: request.allowFallback ?? true,
    },
    ...(request.providerOptions !== undefined ? { providerOptions: request.providerOptions } : {}),
    ...(request.cacheMode !== undefined ? { cache_mode: request.cacheMode } : {}),
  };
}

/**
 * Project fetch orchestration: request mapping, timeout, abort, and toasts.
 * The fetched document and its status live in the project playground slice.
 * Unmount or a project switch aborts the request, and a late result never
 * dispatches.
 */
export function useFetchRunner({
  projectId,
  showToast,
  dismissToast,
  catalogNameOf,
}: FetchRunnerDeps) {
  const dispatch = useAppDispatch();
  const { begin, end } = useScopedRequest();
  const errorToastIdRef = useRef<string | null>(null);

  const clearErrorToast = useCallback(() => {
    if (errorToastIdRef.current !== null) {
      dismissToast?.(errorToastIdRef.current);
      errorToastIdRef.current = null;
    }
  }, [dismissToast]);

  return useCallback(
    async (request: FetchRequest): Promise<FetchResponse | null> => {
      const controller = begin();
      clearErrorToast();
      // Starting a fetch also drops the previous document (fetchStarted).
      dispatch(fetchStarted());
      const startedAt = performance.now();
      try {
        const { body, traceId } = await apiService.fetchDoc(
          fetchBody(projectId, request),
          withTimeout(controller.signal, request.timeoutMs),
        );
        if (controller.signal.aborted) return null;
        const response = mapFetchResponse(body, {
          wallClockMs: Math.round(performance.now() - startedAt),
          catalogNameOf,
          traceId,
        });
        clearErrorToast();
        dispatch(fetchSucceeded(response));
        return response;
      } catch (error) {
        if (controller.signal.aborted) return null;
        const cacheMiss = cacheOnlyMissMessage(error);
        const message =
          cacheMiss ?? formatExecutionError(error, "Document fetch failed", catalogNameOf);
        dispatch(fetchFailed(message));
        if (cacheMiss === null) {
          const toastId = showToast(message, "error");
          errorToastIdRef.current = typeof toastId === "string" ? toastId : null;
        }
        return null;
      } finally {
        if (!controller.signal.aborted) dispatch(fetchFinished());
        end(controller);
      }
    },
    [begin, catalogNameOf, clearErrorToast, end, dispatch, projectId, showToast],
  );
}
