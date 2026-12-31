import { describe, expect, it, vi } from 'vitest';
import { SessionManager } from '../core/session-manager.js';
import { AlmaSessionAdapter } from './session-adapter.js';
import { decide } from '../builtins/proactive-chat/decision.js';
import {
  DEFAULT_EMOTION_DYNAMICS,
  DEFAULT_EMOTION_STATE,
  evolveEmotion,
} from '../builtins/proactive-chat/emotion.js';
import { DEFAULT_PROACTIVE_CHAT } from '../builtins/proactive-chat/config.js';

const HOUR_MS = 3_600_000;
/** Local timestamp on 2026-12-31 at the given hour. */
const at = (hour: number) => new Date(2026, 11, 31, hour, 0, 0, 0).getTime();

const HERMES_DECISION = {
  ...DEFAULT_PROACTIVE_CHAT.decision,
  sendThreshold: 0.24,
  holdThreshold: 0.22,
  maxPerHour: 6,
  maxPerDay: 24,
  cooldownMinutes: 20,
  noSendAfterActivityMinutes: 5,
  quietHours: { start: '01:30', end: '05:30' },
  timeWindows: [
    { startMinute: 0, endMinute: 90, fitness: 0.85 },
    { startMinute: 330, endMinute: 420, fitness: 0.9 },
    { startMinute: 420, endMinute: 540, fitness: 1.0 },
    { startMinute: 540, endMinute: 720, fitness: 0.85 },
    { startMinute: 720, endMinute: 1080, fitness: 0.85 },
    { startMinute: 1080, endMinute: 1320, fitness: 1.0 },
    { startMinute: 1320, endMinute: 1410, fitness: 0.85 },
    { startMinute: 1410, endMinute: 1440, fitness: 0.85 },
  ],
};
const HERMES_EMOTION = {
  ...DEFAULT_EMOTION_DYNAMICS,
  decayRatePerHour: 0.1,
  socialNeedGrowthPerHour: 0.4,
  arousalFloor: 0.25,
};

describe('historical replay + relaxed decision params', () => {
  it('rebuilds silence from the original timestamp without resetting socialNeed', () => {
    const boot = at(11);
    const originalAt = boot - 3 * HOUR_MS;
    const sessions = new SessionManager({ now: () => boot });
    const send = vi.fn(async () => sessions.getOrCreate('s1').messages[0]!);
    const adapter = new AlmaSessionAdapter({ sessions, send });

    const ingested = adapter.ingest('s1', {
      id: 'row-1',
      sessionId: 's1',
      timestamp: new Date(originalAt).toISOString(),
      message: { id: 'msg-1', role: 'user', parts: [{ type: 'text', text: 'old turn' }] },
    }, 0, true);
    expect(ingested.ok).toBe(true);
    if (ingested.ok) expect(ingested.message.metadata).toEqual({ historical: true });
    expect(sessions.get('s1')?.lastActivityAt).toBe(originalAt);

    // Historical replay skips user coupling, so the emotion store keeps evolving
    // from its last saved state across the downtime (3h here).
    const emotion = evolveEmotion(DEFAULT_EMOTION_STATE, 3 * HOUR_MS, HERMES_EMOTION);
    expect(emotion.socialNeed).toBeGreaterThan(0.9);

    const result = decide({
      emotion,
      now: boot,
      lastMessageAt: sessions.get('s1')?.lastActivityAt,
      lastProactiveSendAt: undefined,
      sentThisHour: 0,
      sentToday: 0,
      config: HERMES_DECISION,
    });
    expect(result.veto).toBeNull();
    expect(result.breakdown.silenceMinutes).toBeCloseTo(180, 1);
    expect(result.score).toBeGreaterThanOrEqual(HERMES_DECISION.sendThreshold);
    expect(result.outcome).toBe('generate');
  });
});
