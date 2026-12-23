"use client";

import { useCallback, useEffect, useRef, useState } from "react";

export class ApiError extends Error {
  constructor(
    readonly status: number,
    message: string,
  ) {
    super(message);
  }
}

export async function api<T>(path: string, init?: { method: string; body?: unknown }): Promise<T> {
  let response: Response;
  try {
    response = await fetch(`/api${path}`, {
      method: init?.method ?? "GET",
      headers: init?.body === undefined ? undefined : { "Content-Type": "application/json" },
      body: init?.body === undefined ? undefined : JSON.stringify(init.body),
    });
  } catch {
    throw new ApiError(0, "Could not reach the server. Check your connection.");
  }
  if (!response.ok) {
    const detail: unknown = await response
      .json()
      .then((b: { detail?: unknown }) => b.detail)
      .catch(() => null);
    throw new ApiError(
      response.status,
      typeof detail === "string" ? detail : `The server answered with an error (${response.status}).`,
    );
  }
  return (await response.json()) as T;
}

interface State<T> {
  path: string;
  data: T | null;
  error: ApiError | null;
}

/**
 * Loads a path and optionally reloads while `poll(data)` is true.
 * A failed reload keeps the last good data and reports the error next to it.
 */
export function useApi<T>(path: string, poll?: (data: T) => boolean) {
  const [state, setState] = useState<State<T>>({ path, data: null, error: null });
  const latest = useRef(0);

  const reload = useCallback(async () => {
    const ticket = ++latest.current;
    try {
      const data = await api<T>(path);
      if (ticket === latest.current) setState({ path, data, error: null });
    } catch (caught) {
      const error = caught as ApiError;
      if (error.status === 401) {
        window.location.assign("/login");
        return;
      }
      if (ticket === latest.current)
        setState((old) => ({ path, data: old.path === path ? old.data : null, error }));
    }
  }, [path]);

  useEffect(() => {
    // The state update happens after the request, not synchronously in the effect.
    // eslint-disable-next-line react-hooks/set-state-in-effect
    void reload();
    const tickets = latest;
    return () => {
      tickets.current++; // an answer that arrives later is ignored
    };
  }, [reload]);

  const current = state.path === path ? state : { path, data: null, error: null };
  const active = current.data !== null && (poll?.(current.data) ?? false);
  useEffect(() => {
    if (!active) return;
    const timer = setInterval(() => {
      if (!document.hidden) void reload();
    }, 2000);
    return () => clearInterval(timer);
  }, [active, reload]);

  return { data: current.data, error: current.error, reload };
}
