import React, { useCallback, useState } from "react";
import { apiService } from "@/services/api/polywebApi";
import { errorMessage } from "@/shared/api/http";
import { useControlLoader } from "@/shared/lib/useControlLoader";
import type { ToastNotification } from "@/shared/notifications/context";
import type { UsdUsageTotal, DashboardQuota, ProviderLimits, UsageEvent, UsageTotal } from "@/domains/dashboard";
import {
  mapDashboardQuotas,
  mapDashboardTotals,
  mapDashboardUsage,
} from "@/services/api/mappers";
import { decodeUsdUsageTotals, decodeProviderLimits } from "../api/limitsWire";

export type ShowToast = (message: string, type?: ToastNotification["type"]) => void;

import { DashboardContext } from "./context";

const EMPTY_EVENTS: UsageEvent[] = [];
const EMPTY_TOTALS: UsageTotal[] = [];
const EMPTY_QUOTAS: DashboardQuota[] = [];
const EMPTY_LIMITS: ProviderLimits[] = [];
const EMPTY_USD_TOTALS: UsdUsageTotal[] = [];

export const DashboardProvider: React.FC<{
  showToast: ShowToast;
  catalogNameOf: (id: string) => string | undefined;
  canReadControls: boolean;
  canEditControls: boolean;
  children: React.ReactNode;
}> = ({ showToast, catalogNameOf, canReadControls, canEditControls, children }) => {
  const [usageEvents, setUsageEvents] = useState<UsageEvent[]>(EMPTY_EVENTS);
  const [usageLoading, setUsageLoading] = useState(false);
  const [usageError, setUsageError] = useState<string | null>(null);
  const [usageTotals, setUsageTotals] = useState<UsageTotal[]>(EMPTY_TOTALS);
  const [dashboardQuotas, setDashboardQuotas] = useState<DashboardQuota[]>(EMPTY_QUOTAS);
  const [providerLimits, setProviderLimits] = useState<ProviderLimits[]>(EMPTY_LIMITS);
  const [usdUsageTotals, setUsdUsageTotals] = useState<UsdUsageTotal[]>(EMPTY_USD_TOTALS);
  const [dashboardNotice, setDashboardNotice] = useState<string | null>(null);

  const clearDashboardState = useCallback(() => {
    setUsageEvents(EMPTY_EVENTS);
    setUsageTotals(EMPTY_TOTALS);
    setDashboardQuotas(EMPTY_QUOTAS);
    setProviderLimits(EMPTY_LIMITS);
    setUsdUsageTotals(EMPTY_USD_TOTALS);
    setDashboardNotice(null);
    setUsageError(null);
    setUsageLoading(false);
  }, []);

  const loadDashboard = useCallback(async (isCurrent: () => boolean): Promise<boolean> => {
    setUsageLoading(true);
    setUsageError(null);
    try {
      const dashboard = await apiService.getDashboard();
      if (!isCurrent()) return false;
      setUsageEvents(mapDashboardUsage(dashboard, catalogNameOf));
      setUsageTotals(mapDashboardTotals(dashboard));
      setDashboardQuotas(mapDashboardQuotas(dashboard));
      setProviderLimits(decodeProviderLimits(dashboard.provider_limits));
      setUsdUsageTotals(decodeUsdUsageTotals(dashboard.spend_totals));
      setDashboardNotice(dashboard.notice);
      return true;
    } catch (error) {
      if (!isCurrent()) return false;
      const message = errorMessage(error, "Unable to load usage telemetry");
      clearDashboardState();
      setUsageError(message);
      showToast(message, "error");
      return false;
    } finally {
      if (isCurrent()) setUsageLoading(false);
    }
  }, [catalogNameOf, clearDashboardState, showToast]);

  const { refresh: refreshDashboard, ensureLoaded: ensureDashboardLoaded } = useControlLoader({
    canReadControls,
    load: loadDashboard,
    onBlocked: clearDashboardState,
  });

  const value = React.useMemo(
    () => ({
      usageEvents: canReadControls ? usageEvents : EMPTY_EVENTS,
      usageLoading: canReadControls ? usageLoading : false,
      usageError: canReadControls ? usageError : null,
      usageTotals: canReadControls ? usageTotals : EMPTY_TOTALS,
      dashboardQuotas: canReadControls ? dashboardQuotas : EMPTY_QUOTAS,
      providerLimits: canReadControls ? providerLimits : EMPTY_LIMITS,
      usdUsageTotals: canReadControls ? usdUsageTotals : EMPTY_USD_TOTALS,
      quotaAvailable: canReadControls && dashboardQuotas.length > 0,
      dashboardNotice: canReadControls ? dashboardNotice : null,
      canReadControls,
      canEditControls,
      refreshDashboard,
      ensureDashboardLoaded,
    }),
    [
      usageEvents,
      usageLoading,
      usageError,
      usageTotals,
      dashboardQuotas,
      providerLimits,
      usdUsageTotals,
      dashboardNotice,
      canReadControls,
      canEditControls,
      refreshDashboard,
      ensureDashboardLoaded,
    ],
  );

  return <DashboardContext.Provider value={value}>{children}</DashboardContext.Provider>;
};
