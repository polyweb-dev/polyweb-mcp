import { useCallback, useRef } from "react";
import { apiService } from "@/services/api/polywebApi";
import { cacheOnlyMissMessage } from "@/shared/api/http";
import type { BackendSearchRequest } from "@/domains/execution/api/wire";
import { formatExecutionError } from "@/domains/execution/model/providerError";
import type { SearchRequest, SearchResponse } from "@/domains/execution/model/types";
import { mapSearchResponse } from "@/services/api/mappers";
import { clampLimit, withTimeout } from "@/domains/execution/model/requestUtils";
import { toBackendId } from "@/domains/providers";
import { useAppDispatch } from "@/store/hooks";
import {
  searchFailed,
  searchFinished,
  searchStarted,
  searchSucceeded,
} from "@/store/playgroundSlice";
import type { DismissToast, ShowToast } from "./projectExecutionContext";
import { useScopedRequest } from "./useScopedRequest";

interface SearchRunnerDeps {
  projectId: string;
  showToast: ShowToast;
  dismissToast?: DismissToast;
  catalogNameOf: (id: string) => string | undefined;
}

/** Wire body of one project search: the server routes across the project bindings. */
export function searchBody(projectId: string, request: SearchRequest): BackendSearchRequest {
  const providerIds = request.providerIds ?? [];
  const isFanout = Boolean(request.fanout);
  return {
    project_id: projectId,
    query: request.query.trim(),
    limit: clampLimit(request.maxResults),
    language: null,
    country_code: null,
    domains: [],
    routing: {
      mode: isFanout ? "fanout" : providerIds.length > 0 ? "require" : "auto",
      providers: providerIds.map(toBackendId),
      allow_fallback: true,
    },
    ...(isFanout ? { fanout: true } : {}),
    ...(request.cacheMode !== undefined ? { cache_mode: request.cacheMode } : {}),
  };
}

/**
 * Project search orchestration: request mapping, timeout budget, abort, and
 * toasts. Every body carries the URL project and travels on the human session;
 * the server owns provider fallback, so a failure (a Tavily 402 included)
 * shows the backend message once and is never retried here. Unmount or a
 * project switch aborts the request, and a late result never dispatches.
 */
export function useSearchRunner({
  projectId,
  showToast,
  dismissToast,
  catalogNameOf,
}: SearchRunnerDeps) {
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
    async (request: SearchRequest): Promise<SearchResponse | null> => {
      const controller = begin();
      clearErrorToast();
      dispatch(searchStarted());
      const startedAt = performance.now();
      try {
        const { body, traceId } = await apiService.search(
          searchBody(projectId, request),
          withTimeout(controller.signal, request.timeoutMs),
        );
        if (controller.signal.aborted) return null;
        const response = mapSearchResponse(body, {
          wallClockMs: Math.round(performance.now() - startedAt),
          catalogNameOf,
          traceId,
        });
        clearErrorToast();
        dispatch(searchSucceeded(response));
        return response;
      } catch (error) {
        if (controller.signal.aborted) return null;
        const cacheMiss = cacheOnlyMissMessage(error);
        const message = cacheMiss ?? formatExecutionError(error, "Search failed", catalogNameOf);
        dispatch(searchFailed(message));
        if (cacheMiss === null) {
          const toastId = showToast(message, "error");
          errorToastIdRef.current = typeof toastId === "string" ? toastId : null;
        }
        return null;
      } finally {
        if (!controller.signal.aborted) dispatch(searchFinished());
        end(controller);
      }
    },
    [begin, clearErrorToast, end, dispatch, projectId, showToast, catalogNameOf],
  );
}
