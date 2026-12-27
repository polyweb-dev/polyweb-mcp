import { useCallback } from "react";
import { apiService } from "@/services/api/polywebApi";
import { errorMessage } from "@/shared/api/http";
import { useControlLoader } from "@/shared/lib/useControlLoader";
import type { ProviderConfig } from "@/domains/providers/model/types";
import { toBackendId } from "@/domains/providers/api/idMapping";
import { providerIdentity } from "@/domains/providers/model/providerIdentity";
import { mapProviderRows, updateProviderFromWire } from "@/domains/providers/model/providerMapping";
import type { ShowToast } from "./context";

interface StatusDeps {
  setProviders: React.Dispatch<React.SetStateAction<ProviderConfig[]>>;
  setProvidersLoading: React.Dispatch<React.SetStateAction<boolean>>;
  setProvidersError: React.Dispatch<React.SetStateAction<string | null>>;
  showToast: ShowToast;
  /** False for a role without control-read access: no request, empty state. */
  canReadControls: boolean;
}

export function useProviderStatus({
  setProviders,
  setProvidersLoading,
  setProvidersError,
  showToast,
  canReadControls,
}: StatusDeps) {
  const clearProviders = useCallback(() => {
    setProviders([]);
    setProvidersError(null);
    setProvidersLoading(false);
  }, [setProviders, setProvidersError, setProvidersLoading]);

  const loadProviders = useCallback(async (isCurrent: () => boolean): Promise<boolean> => {
    setProvidersLoading(true);
    setProvidersError(null);
    try {
      const rows = await apiService.listProviders();
      if (!isCurrent()) return false;
      setProviders(mapProviderRows(rows));
      return true;
    } catch (error) {
      if (!isCurrent()) return false;
      const message = errorMessage(error, "Unable to load providers");
      setProvidersError(message);
      showToast(message, "error");
      return false;
    } finally {
      if (isCurrent()) setProvidersLoading(false);
    }
  }, [setProviders, setProvidersLoading, setProvidersError, showToast]);

  const { refresh: refreshProviders, ensureLoaded: ensureProvidersLoaded } = useControlLoader({
    canReadControls,
    load: loadProviders,
    onBlocked: clearProviders,
  });

  const toggleProvider = useCallback(
    async (id: string, enabled: boolean): Promise<void> => {
      try {
        const wire = await apiService.patchProvider(toBackendId(id), { enabled });
        setProviders((previous) => updateProviderFromWire(previous, wire));
        const label = providerIdentity(id).name || id;
        showToast(`${enabled ? "Enabled" : "Disabled"} ${label}`, "success");
      } catch (error) {
        showToast(errorMessage(error, "Unable to update provider"), "error");
      }
    },
    [setProviders, showToast],
  );

  const toggleProviderSearch = useCallback(
    async (id: string, enabled: boolean): Promise<void> => {
      try {
        const wire = await apiService.patchProvider(toBackendId(id), { search_enabled: enabled });
        setProviders((previous) => updateProviderFromWire(previous, wire));
      } catch (error) {
        showToast(errorMessage(error, "Unable to update provider"), "error");
      }
    },
    [setProviders, showToast],
  );

  const toggleProviderFetch = useCallback(
    async (id: string, enabled: boolean): Promise<void> => {
      try {
        const wire = await apiService.patchProvider(toBackendId(id), { fetch_enabled: enabled });
        setProviders((previous) => updateProviderFromWire(previous, wire));
      } catch (error) {
        showToast(errorMessage(error, "Unable to update provider"), "error");
      }
    },
    [setProviders, showToast],
  );

  return {
    refreshProviders,
    ensureProvidersLoaded,
    toggleProvider,
    toggleProviderSearch,
    toggleProviderFetch,
  };
}
