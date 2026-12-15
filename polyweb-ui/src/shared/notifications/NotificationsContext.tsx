import React, { useCallback, useEffect, useRef, useState } from "react";
import { NotificationsContext, type ToastNotification, type ToastOptions } from "./context";

let toastSequence = 0;

/** A toast with an action (Undo) stays a little longer, so there is time to press it. */
const DISMISS_MS = 4500;
const ACTION_DISMISS_MS = 8000;

export const NotificationsProvider: React.FC<{ children: React.ReactNode }> = ({ children }) => {
  const [toasts, setToasts] = useState<ToastNotification[]>([]);
  // One auto-dismiss timer per live toast; cleared when the toast closes early or the provider unmounts.
  const timers = useRef(new Map<string, ReturnType<typeof setTimeout>>());
  // Close callbacks of live toasts; pressing the action drops the callback first.
  const closers = useRef(new Map<string, () => void>());

  useEffect(() => {
    const live = timers.current;
    const closing = closers.current;
    return () => {
      for (const timer of live.values()) clearTimeout(timer);
      live.clear();
      closing.clear();
    };
  }, []);

  const dismissToast = useCallback((id: string) => {
    const timer = timers.current.get(id);
    if (timer !== undefined) {
      clearTimeout(timer);
      timers.current.delete(id);
    }
    const closer = closers.current.get(id);
    closers.current.delete(id);
    closer?.();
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
      const given = options?.action;
      const action = given && {
        ...given,
        onAction: () => {
          closers.current.delete(id);
          given.onAction();
        },
      };
      if (options?.onDismiss) closers.current.set(id, options.onDismiss);
      setToasts((previous) => [...previous, action ? { id, message, type, action } : { id, message, type }]);
      timers.current.set(id, setTimeout(() => dismissToast(id), action ? ACTION_DISMISS_MS : DISMISS_MS));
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
