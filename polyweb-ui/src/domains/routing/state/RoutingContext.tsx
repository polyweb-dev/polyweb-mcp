import React, { useCallback, useState } from "react";
import { apiService } from "@/services/api/polywebApi";
import { errorMessage } from "@/shared/api/http";
import { useControlLoader } from "@/shared/lib/useControlLoader";
import type { ToastNotification } from "@/shared/notifications/context";
import type { FallbackConfig } from "@/domains/routing/model/types";
import { mapRoutingConfig } from "@/services/api/mappers";

export type ShowToast = (message: string, type?: ToastNotification["type"]) => void;

const INITIAL_FALLBACK_CONFIG: FallbackConfig = {
  enabled: true,
  maxAttempts: 3,
  fallbackOnRateLimit: true,
  fallbackOnTimeout: true,
  fallbackOnServerError: true,
};

import { RoutingContext } from "./context";
import { useRoutingPolicy } from "./useRoutingPolicy";

export const RoutingProvider: React.FC<{
  showToast: ShowToast;
  canReadControls: boolean;
  canEditControls: boolean;
  children: React.ReactNode;
}> = ({ showToast, canReadControls, canEditControls, children }) => {
  const [fallbackConfig, setFallbackConfig] = useState<FallbackConfig>(INITIAL_FALLBACK_CONFIG);
  const [routingLoading, setRoutingLoading] = useState(false);
  const [routingError, setRoutingError] = useState<string | null>(null);

  const clearRoutingStatus = useCallback(() => {
    setRoutingError(null);
    setRoutingLoading(false);
  }, []);

  const loadRouting = useCallback(async (isCurrent: () => boolean): Promise<boolean> => {
    setRoutingLoading(true);
    setRoutingError(null);
    try {
      const wire = await apiService.getRoutingConfig();
      if (!isCurrent()) return false;
      setFallbackConfig((previous) => ({ ...previous, ...mapRoutingConfig(wire) }));
      return true;
    } catch (error) {
      if (!isCurrent()) return false;
      const message = errorMessage(error, "Unable to load routing configuration");
      setRoutingError(message);
      showToast(message, "error");
      return false;
    } finally {
      if (isCurrent()) setRoutingLoading(false);
    }
  }, [showToast]);

  const { refresh: refreshRouting, ensureLoaded: ensureRoutingLoaded } = useControlLoader({
    canReadControls,
    load: loadRouting,
    onBlocked: clearRoutingStatus,
  });

  const { updateFallbackConfig } = useRoutingPolicy({
    showToast,
    canEditControls,
    fallbackConfig,
    setFallbackConfig,
  });
  const value = React.useMemo(
    () => ({
      fallbackConfig: canReadControls ? fallbackConfig : INITIAL_FALLBACK_CONFIG,
      routingLoading: canReadControls ? routingLoading : false,
      routingError: canReadControls ? routingError : null,
      canReadControls,
      canEditControls,
      updateFallbackConfig,
      refreshRouting,
      ensureRoutingLoaded,
    }),
    [
      fallbackConfig,
      routingLoading,
      routingError,
      canReadControls,
      canEditControls,
      updateFallbackConfig,
      refreshRouting,
      ensureRoutingLoaded,
    ],
  );

  return <RoutingContext.Provider value={value}>{children}</RoutingContext.Provider>;
};
