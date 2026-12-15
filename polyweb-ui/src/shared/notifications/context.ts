import { createContext } from "react";

/** One button on a toast, such as Undo; pressing it runs the action and closes the toast. */
export interface ToastAction {
  label: string;
  onAction: () => void;
}

export interface ToastOptions {
  action?: ToastAction;
  /**
   * Runs once when the toast closes without its action being pressed: the
   * Dismiss button, the auto-dismiss timer, or `dismissToast`.
   */
  onDismiss?: () => void;
}

export interface ToastNotification {
  id: string;
  message: string;
  type: "success" | "info" | "warning" | "error";
  action?: ToastAction;
}

interface NotificationsValue {
  toasts: ToastNotification[];
  showToast: (message: string, type?: ToastNotification["type"], options?: ToastOptions) => string | void;
  dismissToast: (id: string) => void;
}

export const NotificationsContext = createContext<NotificationsValue | undefined>(undefined);
