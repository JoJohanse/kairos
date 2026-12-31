import { randomUUID } from 'node:crypto';
import type { Message, MessageMetadata, MessageRole, Session } from './types.js';

/**
 * Minimal publish surface the session store needs. Structurally satisfied by the
 * kernel's {@link EventBus}, declared here so this module never imports the
 * runtime (avoiding a circular dependency).
 */
export interface MessageEventEmitter {
  emit(topic: 'message:appended', payload: { message: Message }): void;
}

/** Options for {@link SessionManager}. */
export interface SessionManagerOptions {
  /** Injectable clock (ms since epoch). Defaults to `Date.now`. */
  now?: () => number;
  /**
   * Optional event emitter. When supplied, every appended message (any role)
   * emits `message:appended` after it has been stored. When omitted the store
   * behaves exactly as before (no emission).
   */
  eventBus?: MessageEventEmitter;
}

/**
 * In-memory session store. Sessions live only for the lifetime of the process;
 * persistence is intentionally out of scope for the kernel.
 */
export class SessionManager {
  readonly #sessions = new Map<string, Session>();
  readonly #now: () => number;
  readonly #eventBus: MessageEventEmitter | undefined;

  constructor(options: SessionManagerOptions = {}) {
    this.#now = options.now ?? (() => Date.now());
    this.#eventBus = options.eventBus;
  }

  /** Create a new session with a generated id. */
  create(metadata: Record<string, unknown> = {}): Session {
    const now = this.#now();
    const session: Session = {
      id: randomUUID(),
      createdAt: now,
      lastActivityAt: now,
      messages: [],
      metadata: { ...metadata },
    };
    this.#sessions.set(session.id, session);
    return session;
  }

  /** Look up a session by id. */
  get(id: string): Session | undefined {
    return this.#sessions.get(id);
  }

  /** Return the session for `id`, creating it when absent. */
  getOrCreate(id: string, metadata: Record<string, unknown> = {}): Session {
    const existing = this.#sessions.get(id);
    if (existing) return existing;
    const now = this.#now();
    const session: Session = {
      id,
      createdAt: now,
      lastActivityAt: now,
      messages: [],
      metadata: { ...metadata },
    };
    this.#sessions.set(id, session);
    return session;
  }

  /**
   * Append a message to a session, refreshing `lastActivityAt`.
   *
   * `metadata` carries optional provenance (which kind of turn produced an agent
   * message). It is copied onto the stored message only when supplied, so callers
   * that pass nothing produce exactly the message they produced before.
   *
   * `id` lets a host supply a stable, externally-owned message id (e.g. Alma's
   * `message.id`), so digest evidence gates can cite ids the host actually
   * knows and re-feeding the same message is idempotent. Omitted or blank ids
   * keep the generated UUID.
   *
   * `timestamp` lets a host replay a historical message with its original
   * timestamp (ms since epoch), so `lastActivityAt` and silence calculations
   * reflect when the turn really happened rather than the replay moment.
   * Omitted or non-finite values keep `#now()`.
   *
   * `historical` marks a replayed row as transcript reconstruction rather than a
   * live interaction; subscribers can skip online-user effects such as emotion
   * coupling. Omitted or false keeps existing behaviour.
   *
   * @throws If the session does not exist.
   */
  appendMessage(
    sessionId: string,
    role: MessageRole,
    content: string,
    metadata?: MessageMetadata,
    id?: string,
    timestamp?: number,
    historical?: boolean,
  ): Message {
    const session = this.#sessions.get(sessionId);
    if (!session) {
      throw new Error(`SessionManager: unknown session "${sessionId}"`);
    }
    const timestampValue =
      typeof timestamp === 'number' && Number.isFinite(timestamp) ? timestamp : this.#now();
    const mergedMetadata: MessageMetadata | undefined =
      metadata === undefined && historical !== true
        ? undefined
        : { ...metadata, ...(historical === true ? { historical: true } : {}) };
    const message: Message = {
      id: id !== undefined && id.trim() !== '' ? id : randomUUID(),
      sessionId,
      role,
      content,
      timestamp: timestampValue,
      ...(mergedMetadata === undefined ? {} : { metadata: mergedMetadata }),
    };
    session.messages.push(message);
    session.lastActivityAt = timestampValue;
    // Observable side effect: emitted only after the message is stored so
    // subscribers always observe durable state.
    this.#eventBus?.emit('message:appended', { message });
    return message;
  }

  /** List all known sessions. */
  list(): Session[] {
    return [...this.#sessions.values()];
  }

  /** Milliseconds since the session's last activity, or `undefined` if unknown. */
  idleDurationMs(sessionId: string): number | undefined {
    const session = this.#sessions.get(sessionId);
    if (!session) return undefined;
    return this.#now() - session.lastActivityAt;
  }

  /** Remove a session. Returns whether a session was removed. */
  remove(sessionId: string): boolean {
    return this.#sessions.delete(sessionId);
  }
}
