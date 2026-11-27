"use client";

import type { Bill, Cart, Order, PaymentMethod, PublicMenu } from "@qrmenu/api-client";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api, ApiError, bearer, unwrap } from "./api";
import { POLL_MS } from "./config";
import { clearGuestSession, saveGuestSession, type GuestSession } from "./guest-session";

/** 401 = token expired/invalid, 410 = staff closed the table. Either way: re-join. */
function handleSessionEnd(qr: string, err: unknown): never {
  if (err instanceof ApiError && (err.status === 401 || err.status === 410)) {
    clearGuestSession(qr);
  }
  throw err;
}

export function useMenu(qr: string, session: GuestSession | null) {
  return useQuery<PublicMenu, ApiError>({
    queryKey: ["menu", qr, session?.sessionId ?? null],
    queryFn: async () => {
      // Seated guests load the menu through their session, so it keeps working after the
      // table's timed QR code expires. If their session ended, fall back to the QR code.
      if (session) {
        try {
          return await unwrap(api.GET("/v1/public/session/menu", { headers: bearer(session.token) }));
        } catch (e) {
          if (!(e instanceof ApiError && (e.status === 401 || e.status === 410))) throw e;
          clearGuestSession(qr);
        }
      }
      return unwrap(
        api.GET("/v1/public/tables/{qr_token}/menu", { params: { path: { qr_token: qr } } }),
      );
    },
    refetchInterval: 60_000, // pick up "sold out" changes
    retry: (count, err) => err.status !== 404 && err.status !== 410 && count < 2,
  });
}

export function useJoin(qr: string) {
  return useMutation({
    mutationFn: (guestName: string) =>
      unwrap(
        api.POST("/v1/public/tables/{qr_token}/sessions", {
          params: { path: { qr_token: qr } },
          body: { guest_name: guestName },
        }),
      ),
    onSuccess: (data, guestName) =>
      saveGuestSession(qr, {
        token: data.guest_token,
        guestId: data.guest_id,
        guestName: guestName.trim(),
        sessionId: data.session_id,
        channel: data.realtime_channel,
      }),
  });
}

export function useCart(qr: string, s: GuestSession) {
  return useQuery<Cart, ApiError>({
    queryKey: ["cart", s.sessionId],
    queryFn: () =>
      unwrap(api.GET("/v1/public/session/cart", { headers: bearer(s.token) })).catch((e) =>
        handleSessionEnd(qr, e),
      ),
    refetchInterval: POLL_MS,
  });
}

export function useOrders(qr: string, s: GuestSession) {
  return useQuery<Order[], ApiError>({
    queryKey: ["orders", s.sessionId],
    queryFn: () =>
      unwrap(api.GET("/v1/public/session/orders", { headers: bearer(s.token) })).catch((e) =>
        handleSessionEnd(qr, e),
      ),
    refetchInterval: POLL_MS,
  });
}

export function useCartActions(qr: string, s: GuestSession) {
  const qc = useQueryClient();
  const setCart = (cart: Cart) => qc.setQueryData(["cart", s.sessionId], cart);
  const onError = (e: unknown) => {
    if (e instanceof ApiError && (e.status === 401 || e.status === 410)) clearGuestSession(qr);
  };
  const headers = bearer(s.token);

  const add = useMutation({
    mutationFn: (v: { menuItemId: string; quantity?: number; note?: string | null }) =>
      unwrap(
        api.POST("/v1/public/session/cart/items", {
          headers,
          body: { menu_item_id: v.menuItemId, quantity: v.quantity ?? 1, note: v.note ?? null },
        }),
      ),
    onSuccess: setCart,
    onError,
  });
  const setQty = useMutation({
    mutationFn: (v: { lineId: string; quantity: number }) =>
      unwrap(
        v.quantity <= 0
          ? api.DELETE("/v1/public/session/cart/items/{cart_item_id}", {
              headers,
              params: { path: { cart_item_id: v.lineId } },
            })
          : api.PATCH("/v1/public/session/cart/items/{cart_item_id}", {
              headers,
              params: { path: { cart_item_id: v.lineId } },
              body: { quantity: v.quantity },
            }),
      ),
    onSuccess: setCart,
    onError,
  });
  const placeOrder = useMutation({
    mutationFn: () => unwrap(api.POST("/v1/public/session/orders", { headers })),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["cart", s.sessionId] });
      void qc.invalidateQueries({ queryKey: ["orders", s.sessionId] });
      void qc.invalidateQueries({ queryKey: ["bill", s.sessionId] });
    },
    onError,
  });
  return { add, setQty, placeOrder };
}

export function useBill(qr: string, s: GuestSession) {
  return useQuery<Bill, ApiError>({
    queryKey: ["bill", s.sessionId],
    queryFn: () =>
      unwrap(api.GET("/v1/public/session/bill", { headers: bearer(s.token) })).catch((e) =>
        handleSessionEnd(qr, e),
      ),
    refetchInterval: POLL_MS,
  });
}

export function usePay(qr: string, s: GuestSession) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (v: { method: PaymentMethod; reference?: string | null }) =>
      unwrap(
        api.POST("/v1/public/session/payments", {
          headers: bearer(s.token),
          body: { method: v.method, reference: v.reference || null },
        }),
      ),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["bill", s.sessionId] }),
    onError: (e) => {
      if (e instanceof ApiError && (e.status === 401 || e.status === 410)) clearGuestSession(qr);
    },
  });
}
