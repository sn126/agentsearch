import { useQuery } from "@tanstack/react-query";
import { api } from "./api";
import { useSessionKey } from "./auth";

export const NOTIFICATIONS_KEY = "monitor-notifications";

/** In-app monitor notifications (matches across the user's monitors) and the unread count for the nav badge. */
export function useMonitorNotifications(enabled = true) {
  const key = useSessionKey();
  return useQuery({
    queryKey: [NOTIFICATIONS_KEY, key],
    queryFn: () => api.monitorNotifications(),
    enabled: !!key && enabled,
    refetchInterval: 60_000,
  });
}

/** Badge text for an unread count: nothing at zero, "99+" past 99. */
export const unreadBadge = (n: number | undefined): string | null => (!n || n <= 0 ? null : n > 99 ? "99+" : String(n));
