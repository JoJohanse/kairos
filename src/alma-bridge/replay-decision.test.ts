import { describe, expect, it, vi } from 'vitest';
import { SessionManager } from '../core/session-manager.js';
import { AlmaSessionAdapter } from './session-adapter.js';
import { decide } from '../builtins/proactive-chat/decision.js';
import {
  applyUserMessageCoupling,
  DEFAULT_EMOTION_DYNAMICS,
  DEFAULT_EMOTION_STATE,
  DEFAULT_INTERACTION_SOCIAL_NEED_RESET,
  DEFAULT_USER_MESSAGE_AROUSAL_BUMP,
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
  it('does not mistake a replayed 3h-old turn for a fresh user interaction', () => {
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
    });
    expect(ingested.ok).toBe(true);
    expect(sessions.get('s1')?.lastActivityAt).toBe(originalAt);

    // User-message coupling still fires on replay, resetting socialNeed.
    const coupled = applyUserMessageCoupling(DEFAULT_EMOTION_STATE, {
      userMessageArousalBump: DEFAULT_USER_MESSAGE_AROUSAL_BUMP,
      interactionSocialNeedReset: DEFAULT_INTERACTION_SOCIAL_NEED_RESET,
    });

    const atBoot = decide({
      emotion: coupled,
      now: boot,
      lastMessageAt: sessions.get('s1')?.lastActivityAt,
      lastProactiveSendAt: undefined,
      sentThisHour: 0,
      sentToday: 0,
      config: HERMES_DECISION,
    });
    expect(atBoot.breakdown.silenceMinutes).toBeCloseTo(180, 1);
    expect(atBoot.score).toBeLessThan(HERMES_DECISION.sendThreshold);

    // Two hours of silence after boot: socialNeed grows 0.4/h, silence 5h.
    const later = boot + 2 * HOUR_MS;
    const evolved = evolveEmotion(coupled, 2 * HOUR_MS, HERMES_EMOTION);
    const result = decide({
      emotion: evolved,
      now: later,
      lastMessageAt: sessions.get('s1')?.lastActivityAt,
      lastProactiveSendAt: undefined,
      sentThisHour: 0,
      sentToday: 0,
      config: HERMES_DECISION,
    });
    expect(result.veto).toBeNull();
    expect(result.breakdown.silenceMinutes).toBeCloseTo(300, 1);
    expect(result.breakdown.socialNeed).toBeGreaterThan(0.85);
    expect(result.score).toBeGreaterThanOrEqual(HERMES_DECISION.sendThreshold);
    expect(result.outcome).toBe('generate');
  });
});
