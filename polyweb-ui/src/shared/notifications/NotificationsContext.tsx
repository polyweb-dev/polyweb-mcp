import React, { useCallback, useState } from "react";
import { NotificationsContext, type ToastNotification, type ToastOptions } from "./context";

let toastSequence = 0;

/** A toast with an action (Undo) stays a little longer, so there is time to press it. */
const DISMISS_MS = 4500;
const ACTION_DISMISS_MS = 8000;

function scheduleDismiss(id: string, dismiss: (id: string) => void, ms: number) {
  setTimeout(() => {
    if (typeof window !== "undefined") dismiss(id);
  }, ms);
}

export const NotificationsProvider: React.FC<{ children: React.ReactNode }> = ({ children }) => {
  const [toasts, setToasts] = useState<ToastNotification[]>([]);

  const dismissToast = useCallback((id: string) => {
    setToasts((previous) =>
      previous.some((toast) => toast.id === id)
        ? previous.filter((toast) => toast.id !== id)
        : previous,
    );
  }, []);

  const showToast = useCallback(
    (message: string, type: ToastNotification["type"] = "info", options?: ToastOptions) => {
      toastSequence += 1;
      const id = `toast-${toastSequence}`;
      const action = options?.action;
      setToasts((previous) => [...previous, action ? { id, message, type, action } : { id, message, type }]);
      scheduleDismiss(id, dismissToast, action ? ACTION_DISMISS_MS : DISMISS_MS);
      return id;
    },
    [dismissToast],
  );

  const value = React.useMemo(
    () => ({ toasts, showToast, dismissToast }),
    [toasts, showToast, dismissToast],
  );

  return <NotificationsContext.Provider value={value}>{children}</NotificationsContext.Provider>;
};
