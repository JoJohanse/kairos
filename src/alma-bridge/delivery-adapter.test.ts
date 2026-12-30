import { describe, expect, it, vi } from 'vitest';
import type { ProactiveDeliveryPayload } from '../builtins/proactive-chat/types.js';
import {
  createAlmaDeliveryHandler,
  type AlmaFetch,
  type AlmaFetchInit,
  type AlmaFetchResponse,
} from './delivery-adapter.js';

const breakdown = { score: 0.9 } as unknown as ProactiveDeliveryPayload['breakdown'];

function fakeFetch(
  responder: (url: string, init: AlmaFetchInit) => AlmaFetchResponse,
): { fetchImpl: AlmaFetch; calls: Array<{ url: string; init: AlmaFetchInit; body: Record<string, unknown> }> } {
  const calls: Array<{ url: string; init: AlmaFetchInit; body: Record<string, unknown> }> = [];
  const fetchImpl: AlmaFetch = async (url, init) => {
    calls.push({ url, init, body: JSON.parse(init.body) as Record<string, unknown> });
    return responder(url, init);
  };
  return { fetchImpl, calls };
}

const okResponse: AlmaFetchResponse = {
  ok: true,
  status: 200,
  text: async () => JSON.stringify({ ok: true, message_ids: ['qq-msg-1'] }),
};

describe('createAlmaDeliveryHandler', () => {
  it('posts the delegate directive to {qq,text} and writes back origin=outreach', async () => {
    const { fetchImpl, calls } = fakeFetch(() => okResponse);
    const writeback = vi.fn(async () => {});
    const handler = createAlmaDeliveryHandler({
      pushUrl: 'http://127.0.0.1:23102/push',
      fetchImpl,
      writeback,
    });

    await handler({
      kind: 'inject',
      sessionId: 'qq-10001',
      directive: 'Say hi to Johanse',
      score: 0.9,
      breakdown,
    });

    expect(calls).toHaveLength(1);
    expect(calls[0]?.url).toBe('http://127.0.0.1:23102/push');
    expect(calls[0]?.init.method).toBe('POST');
    expect(calls[0]?.init.headers['content-type']).toBe('application/json');
    expect(calls[0]?.body).toEqual({ qq: 'qq-10001', text: 'Say hi to Johanse' });
    expect(writeback).toHaveBeenCalledWith('qq-10001', 'Say hi to Johanse');
  });

  it('posts self content without writeback (Heartbeat.#deliver owns ctx.send)', async () => {
    const { fetchImpl, calls } = fakeFetch(() => okResponse);
    const writeback = vi.fn(async () => {});
    const handler = createAlmaDeliveryHandler({ pushUrl: 'http://127.0.0.1:23102/push', fetchImpl, writeback });

    await handler({
      kind: 'send',
      sessionId: 'qq-10001',
      content: 'A genuine proactive message',
      score: 0.92,
      breakdown,
    });

    expect(calls[0]?.body).toEqual({ qq: 'qq-10001', text: 'A genuine proactive message' });
    expect(writeback).not.toHaveBeenCalled();
  });

  it('uses resolveQq and fixed qq override', async () => {
    const { fetchImpl, calls } = fakeFetch(() => okResponse);
    const handler = createAlmaDeliveryHandler({
      pushUrl: 'http://127.0.0.1:23102/push',
      qq: 'fallback-qq',
      resolveQq: (sid) => (sid === 'thread-abc' ? 'mapped-qq' : undefined),
      fetchImpl,
    });
    const payload: ProactiveDeliveryPayload = {
      kind: 'send',
      sessionId: 'thread-abc',
      content: 'mapped',
      score: 0.9,
      breakdown,
    };
    await handler(payload);
    await handler({ ...payload, sessionId: 'thread-xyz' });

    expect(calls.map((call) => call.body['qq'])).toEqual(['mapped-qq', 'fallback-qq']);
  });

  it('rejects on non-2xx or ok=false without writing back', async () => {
    const writeback = vi.fn(async () => {});
    const badStatus = createAlmaDeliveryHandler({
      pushUrl: 'http://127.0.0.1:23102/push',
      fetchImpl: fakeFetch(() => ({ ok: false, status: 502, text: async () => '{}' })).fetchImpl,
      writeback,
    });
    await expect(
      badStatus({ kind: 'inject', sessionId: 's1', directive: 'hi', score: 0.9, breakdown }),
    ).rejects.toThrow(/status 502/);

    const okFalse = createAlmaDeliveryHandler({
      pushUrl: 'http://127.0.0.1:23102/push',
      fetchImpl: fakeFetch(() => ({ ok: true, status: 200, text: async () => '{"ok":false}' })).fetchImpl,
      writeback,
    });
    await expect(
      okFalse({ kind: 'inject', sessionId: 's1', directive: 'hi', score: 0.9, breakdown }),
    ).rejects.toThrow(/ok=false/);
    expect(writeback).not.toHaveBeenCalled();
  });

  it('rejects empty payloads before any HTTP call', async () => {
    const { fetchImpl, calls } = fakeFetch(() => okResponse);
    const handler = createAlmaDeliveryHandler({ pushUrl: 'http://127.0.0.1:23102/push', fetchImpl });
    await expect(
      handler({ kind: 'inject', sessionId: 's1', directive: '   ', score: 0.9, breakdown }),
    ).rejects.toThrow(/empty inject/);
    expect(calls).toHaveLength(0);
  });
});
