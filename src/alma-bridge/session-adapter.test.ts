import { describe, expect, it, vi } from 'vitest';
import { EventBus } from '../core/event-bus.js';
import { SessionManager } from '../core/session-manager.js';
import { HermesRuntime, type KernelEvents } from '../core/runtime.js';
import { buildContextBundle } from '../builtins/proactive-chat/context.js';
import { MockProvider } from '../llm/mock.js';
import {
  AlmaSessionAdapter,
  extractAlmaText,
  parseAlmaMessage,
} from './session-adapter.js';

/** One Alma outer row wrapping a nested message object. */
function almaRow(overrides: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    id: 'row-1',
    sessionId: 'qq-10001',
    timestamp: 1_700_000_000_000,
    message: {
      id: 'alma-msg-abc',
      role: 'user',
      parts: [{ type: 'text', text: 'hello ' }, { type: 'text', text: 'Alma' }],
    },
    ...overrides,
  };
}

describe('parseAlmaMessage / extractAlmaText', () => {
  it('joins text parts and ignores non-text parts', () => {
    expect(
      extractAlmaText([
        { type: 'text', text: 'a' },
        { type: 'image', url: 'http://example/i.png' },
        { type: 'text', content: 'b' },
        { type: 'text', text: 42 },
      ]),
    ).toBe('ab');
    expect(extractAlmaText(undefined)).toBe('');
  });

  it('parses the nested Alma structure with a stable message id', () => {
    const parsed = parseAlmaMessage(almaRow());
    expect(parsed).toMatchObject({
      id: 'alma-msg-abc',
      role: 'user',
      content: 'hello Alma',
      timestamp: 1_700_000_000_000,
      sessionId: 'qq-10001',
    });
    expect(parsed?.origin).toBeUndefined();
  });

  it('maps assistant rows to agent/reply and outreach kinds to agent/outreach', () => {
    const reply = parseAlmaMessage(
      almaRow({
        message: { id: 'm2', role: 'assistant', parts: [{ type: 'text', text: 'hi there' }] },
      }),
    );
    expect(reply?.role).toBe('agent');
    expect(reply?.origin).toBe('reply');

    const outreach = parseAlmaMessage(
      almaRow({
        kind: 'outreach',
        turnId: 'turn-9',
        message: { id: 'm3', role: 'assistant', parts: [{ type: 'text', text: 'checking in' }] },
      }),
    );
    expect(outreach).toMatchObject({ role: 'agent', origin: 'outreach', turnId: 'turn-9' });
  });

  it('honors explicit origin metadata', () => {
    const parsed = parseAlmaMessage(
      almaRow({
        message: {
          id: 'm4',
          role: 'assistant',
          origin: 'outreach',
          parts: [{ type: 'text', text: 'yo' }],
        },
      }),
    );
    expect(parsed?.origin).toBe('outreach');
  });

  it('falls back to a deterministic id when no host id exists', () => {
    const row = almaRow({ id: undefined, message: { role: 'user', parts: [{ type: 'text', text: 'x' }] } });
    const a = parseAlmaMessage(row);
    const b = parseAlmaMessage(row);
    expect(a?.id).toMatch(/^alma-[0-9a-f]{20}$/);
    expect(a?.id).toBe(b?.id);
  });

  it('rejects rows with no text or unknown role', () => {
    expect(parseAlmaMessage(almaRow({ message: { id: 'x', role: 'user', parts: [] } }))).toBeUndefined();
    expect(parseAlmaMessage(almaRow({ message: { id: 'x', role: 'tool', parts: [{ type: 'text', text: 'ok' }] } }))).toBeUndefined();
    expect(parseAlmaMessage(null)).toBeUndefined();
  });
});

describe('AlmaSessionAdapter', () => {
  it('feeds user and reply rows into SessionManager with stable ids', () => {
    const sessions = new SessionManager();
    const send = vi.fn(async () => sessions.getOrCreate('qq-10001').messages[0]!);
    const adapter = new AlmaSessionAdapter({ sessions, send });

    const user = adapter.ingest('qq-10001', almaRow());
    expect(user.ok).toBe(true);
    if (user.ok) {
      expect(user.message.id).toBe('alma-msg-abc');
      expect(user.message.role).toBe('user');
      expect(user.message.content).toBe('hello Alma');
    }

    const reply = adapter.ingest(
      'qq-10001',
      almaRow({
        message: {
          id: 'alma-msg-reply',
          role: 'assistant',
          parts: [{ type: 'text', text: 'hey~' }],
        },
      }),
    );
    expect(reply.ok).toBe(true);
    if (reply.ok) expect(reply.message.metadata).toEqual({ origin: 'reply' });

    // The digest's `stimuli` cite message ids; stable Alma ids keep the evidence
    // gate working with ids the host actually owns.
    const bundle = buildContextBundle(sessions, 'qq-10001', { valence: 0.5, arousal: 0.1, socialNeed: 0.1 }, 1_700_000_000_000);
    expect(bundle?.stimuli).toEqual(['alma-msg-abc', 'alma-msg-reply']);
  });

  it('propagates historical Alma row timestamps to session.lastActivityAt', () => {
    const sessions = new SessionManager({ now: () => 1_700_000_000_000 });
    const send = vi.fn(async () => sessions.getOrCreate('s1').messages[0]!);
    const adapter = new AlmaSessionAdapter({ sessions, send });
    const historical = 1_699_996_000_000;

    const ingested = adapter.ingest('s1', almaRow({ timestamp: new Date(historical).toISOString() }));
    expect(ingested.ok).toBe(true);
    if (ingested.ok) expect(ingested.message.timestamp).toBe(historical);
    expect(sessions.get('s1')?.lastActivityAt).toBe(historical);
    expect(sessions.idleDurationMs('s1')).toBe(4_000_000);
  });

  it('marks ingested rows as historical when requested', () => {
    const sessions = new SessionManager();
    const send = vi.fn(async () => sessions.getOrCreate('s1').messages[0]!);
    const adapter = new AlmaSessionAdapter({ sessions, send });

    const live = adapter.ingest('s1', almaRow());
    expect(live.ok).toBe(true);
    if (live.ok) expect(live.message.metadata).toBeUndefined();

    const replay = adapter.ingest(
      's1',
      almaRow({ id: 'row-2', message: { id: 'alma-msg-old', role: 'user', parts: [{ type: 'text', text: 'old' }] } }),
      undefined,
      true,
    );
    expect(replay.ok).toBe(true);
    if (replay.ok) expect(replay.message.metadata).toEqual({ historical: true });
  });

  it('deduplicates replays by stable id', () => {
    const sessions = new SessionManager();
    const send = vi.fn(async () => sessions.getOrCreate('s1').messages[0]!);
    const adapter = new AlmaSessionAdapter({ sessions, send });

    expect(adapter.ingest('s1', almaRow({ sessionId: 's1' })).ok).toBe(true);
    const again = adapter.ingest('s1', almaRow({ sessionId: 's1' }));
    expect(again).toEqual({ ok: false, reason: 'duplicate message id "alma-msg-abc"' });
    expect(sessions.get('s1')?.messages).toHaveLength(1);
    expect(adapter.seenCount('s1')).toBe(1);
  });

  it('rejects an empty sessionId', () => {
    const sessions = new SessionManager();
    const send = vi.fn(async () => sessions.getOrCreate('s1').messages[0]!);
    const adapter = new AlmaSessionAdapter({ sessions, send });
    expect(adapter.ingest('', almaRow())).toEqual({
      ok: false,
      reason: 'sessionId must be a non-empty string',
    });
  });

  it('writes back outreach through runtime.send with origin=outreach and emits message:outbound', async () => {
    const bus = new EventBus<KernelEvents>();
    const outbound: string[] = [];
    bus.on('message:outbound', (event) => outbound.push(event.content));

    const runtime = new HermesRuntime({
      config: { llm: { baseURL: 'http://x', apiKey: '', model: 'm' }, plugins: {} },
      llm: new MockProvider(),
      eventBus: bus,
    });
    const adapter = new AlmaSessionAdapter({
      sessions: runtime.sessions,
      send: (sessionId, content, metadata) => runtime.send(sessionId, content, metadata),
      now: () => 1_700_000_000_000,
    });

    const message = await adapter.recordOutreach('qq-10001', 'thinking of you~');
    expect(message.role).toBe('agent');
    expect(message.metadata).toEqual({ origin: 'outreach' });
    expect(runtime.sessions.get('qq-10001')?.messages[0]?.id).toBe(message.id);
    expect(outbound).toEqual(['thinking of you~']);
  });
});
