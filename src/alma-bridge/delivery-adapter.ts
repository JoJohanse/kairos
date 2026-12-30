/**
 * Delivery adapter from KAIROS proactive outreach to `alma-qq-bridge`.
 *
 * The bridge exposes `POST http://127.0.0.1:23102/push` with `{qq, text}`.
 * Unlike the Hermes lane there is no echo-guard marker: Alma does not feed a
 * directive back as a user turn. There *is* one critical invariant though —
 * delegate mode must write back `{origin: 'outreach'}` into the kernel session,
 * otherwise `userAbsenceMs` / `recent_activity` read the session as active and
 * the next heartbeat never fires.
 *
 * Zero runtime dependencies.
 */

import type { ProactiveDeliveryHandler, ProactiveDeliveryPayload } from '../builtins/proactive-chat/types.js';

/** Narrowed response shape, structurally satisfied by global `fetch`'s Response. */
export interface AlmaFetchResponse {
  ok: boolean;
  status: number;
  text(): Promise<string>;
}

/** Narrowed request init passed to the injected `fetch`. */
export interface AlmaFetchInit {
  method: string;
  headers: Record<string, string>;
  body: string;
  signal?: AbortSignal;
}

/** Injectable HTTP transport. */
export type AlmaFetch = (url: string, init: AlmaFetchInit) => Promise<AlmaFetchResponse>;

/** Default transport backed by `globalThis.fetch`. */
export const defaultAlmaFetch: AlmaFetch = async (url, init) => globalThis.fetch(url, init);

/** Resolve a kernel `sessionId` to the QQ openid the bridge expects. */
export type QqResolver = (sessionId: string) => string | undefined;

/** Options for {@link createAlmaDeliveryHandler}. */
export interface AlmaDeliveryOptions {
  /** `alma-qq-bridge` push URL (default `http://127.0.0.1:23102/push`). */
  pushUrl: string;
  /** Optional fixed qq override, used when no resolver returns an id. */
  qq?: string;
  /** Custom sessionId → qq mapping, e.g. from Alma's thread registry. */
  resolveQq?: QqResolver;
  /** Injectable outbound HTTP (defaults to `globalThis.fetch`). */
  fetchImpl?: AlmaFetch;
  /**
   * Writeback called after a successful `delegate` (`inject`) delivery.
   * Bootstrap supplies `(sessionId, text) => sessionAdapter.recordOutreach(...)`,
   * which speaks through `runtime.send` with `{origin: 'outreach'}`.
   */
  writeback?: (sessionId: string, text: string) => Promise<unknown>;
  /** Per-request timeout in milliseconds. Defaults to `5_000`. */
  timeoutMs?: number;
}

/** Default delivery timeout in milliseconds. */
export const DEFAULT_ALMA_DELIVERY_TIMEOUT_MS = 5_000;

/**
 * Build an awaited {@link ProactiveDeliveryHandler} targeting `alma-qq-bridge`.
 *
 * - `inject` (delegate): POST `payload.directive`, then write back
 *   `{origin: 'outreach'}`. The heartbeat records its send slot *after* this
 *   handler resolves, so a rejected POST leaves cooldown/caps untouched.
 * - `send` (self): POST `payload.content` only. `Heartbeat.#deliver` itself
 *   calls `ctx.send(sessionId, content, {origin: 'outreach'})` right after the
 *   handler resolves, so writing back here too would double the activity stamp.
 */
export function createAlmaDeliveryHandler(options: AlmaDeliveryOptions): ProactiveDeliveryHandler {
  const fetchImpl = options.fetchImpl ?? defaultAlmaFetch;
  const timeoutMs = options.timeoutMs ?? DEFAULT_ALMA_DELIVERY_TIMEOUT_MS;

  return async (payload: ProactiveDeliveryPayload): Promise<void> => {
    const text =
      payload.kind === 'inject'
        ? typeof payload.directive === 'string'
          ? payload.directive
          : ''
        : typeof payload.content === 'string'
          ? payload.content
          : '';
    if (text.trim() === '') {
      throw new Error(`alma-delivery: empty ${payload.kind} payload for session "${payload.sessionId}"`);
    }

    const qq = options.resolveQq?.(payload.sessionId) ?? options.qq ?? payload.sessionId;
    if (typeof qq !== 'string' || qq.trim() === '') {
      throw new Error(`alma-delivery: cannot resolve qq for session "${payload.sessionId}"`);
    }

    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), timeoutMs);
    timer.unref?.();
    try {
      const response = await fetchImpl(options.pushUrl, {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify({ qq, text }),
        signal: controller.signal,
      });
      if (!response.ok) {
        throw new Error(`alma-delivery: push returned status ${response.status}`);
      }
      // `alma-qq-bridge` answers 200 {ok:true, message_ids:[...]} or a non-2xx;
      // guard against a 200 {ok:false} proxy/shim as well.
      let body: unknown;
      try {
        body = JSON.parse(await response.text());
      } catch {
        body = undefined;
      }
      if (typeof body === 'object' && body !== null && (body as { ok?: unknown }).ok === false) {
        throw new Error('alma-delivery: push reported ok=false');
      }
    } finally {
      clearTimeout(timer);
    }

    // Delegate mode: the plugin does not call ctx.send on this path, so we must
    // stamp our own outreach into the session ourselves.
    if (payload.kind === 'inject' && options.writeback !== undefined) {
      await options.writeback(payload.sessionId, text);
    }
  };
}
