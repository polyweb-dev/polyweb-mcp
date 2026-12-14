import React, { useState } from "react";
import type { ProviderConfig } from "@/domains/providers/model/types";
import { ProvidersContext, type ShowToast } from "./context";
import { useProviderStatus } from "./useProviderStatus";
import { useProviderHealth } from "./useProviderHealth";

export type { ShowToast } from "./context";

const EMPTY_PROVIDERS: ProviderConfig[] = [];

export const ProvidersProvider: React.FC<{
  showToast: ShowToast;
  canReadControls: boolean;
  canEditControls: boolean;
  children: React.ReactNode;
}> = ({ showToast, canReadControls, canEditControls, children }) => {
  const [providers, setProviders] = useState<ProviderConfig[]>(EMPTY_PROVIDERS);
  const [providersLoading, setProvidersLoading] = useState(false);
  const [providersError, setProvidersError] = useState<string | null>(null);

  const {
    refreshProviders,
    ensureProvidersLoaded,
    toggleProvider,
    toggleProviderSearch,
    toggleProviderFetch,
  } =
    useProviderStatus({
      setProviders,
      setProvidersLoading,
      setProvidersError,
      showToast,
      canReadControls,
    });
  const { setCircuitBreaker, testProviderConnection } = useProviderHealth({
    providers,
    setProviders,
    showToast,
  });

  const value = React.useMemo(
    () => ({
      providers: canReadControls ? providers : EMPTY_PROVIDERS,
      providersLoading: canReadControls ? providersLoading : false,
      providersError: canReadControls ? providersError : null,
      canReadControls,
      canEditControls,
      refreshProviders,
      ensureProvidersLoaded,
      toggleProvider,
      toggleProviderSearch,
      toggleProviderFetch,
      setCircuitBreaker,
      testProviderConnection,
    }),
    [
      providers,
      providersLoading,
      providersError,
      canReadControls,
      canEditControls,
      refreshProviders,
      ensureProvidersLoaded,
      toggleProvider,
      toggleProviderSearch,
      toggleProviderFetch,
      setCircuitBreaker,
      testProviderConnection,
    ],
  );

  return <ProvidersContext.Provider value={value}>{children}</ProvidersContext.Provider>;
};
