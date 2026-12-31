/**
 * Session adapter between Alma's message rows and the KAIROS `SessionManager`.
 *
 * Alma hands us an outer row that wraps a nested `message` object whose `parts`
 * array carries `type: 'text'` segments. The kernel only knows flat
 * `{id, role, content, timestamp, metadata}` messages, so this module normalizes
 * the shape, preserves a *stable* message id, and deduplicates replays.
 *
 * Evidence-gate note: Hermes' transcript ids came from its own store. Alma's
 * `message.id` is different, but equally usable — we write it into
 * `Message.id` (via `SessionManager.appendMessage`'s optional id argument), so
 * the digest's `<messageId>` evidence gate keeps working with ids the host
 * actually owns. When Alma supplies no id at all, a deterministic content hash
 * gives every message a stable id instead of silently breaking the gate.
 *
 * Zero runtime dependencies beyond `node:crypto`.
 */

import { createHash } from 'node:crypto';
import type { SessionManager } from '../core/session-manager.js';
import type { Message, MessageMetadata, MessageOrigin, MessageRole } from '../core/types.js';

/** One part inside Alma's nested `message.parts`. */
export interface AlmaMessagePart {
  type?: unknown;
  text?: unknown;
  content?: unknown;
}

/** Alma's nested `message` object. */
export interface AlmaNestedMessage {
  id?: unknown;
  role?: unknown;
  origin?: unknown;
  parts?: unknown;
  content?: unknown;
  text?: unknown;
  timestamp?: unknown;
  createdAt?: unknown;
  metadata?: unknown;
}

/** Alma's outer row (the line that wraps the nested `message` object). */
export interface AlmaRow {
  id?: unknown;
  messageId?: unknown;
  sessionId?: unknown;
  role?: unknown;
  kind?: unknown;
  origin?: unknown;
  content?: unknown;
  text?: unknown;
  timestamp?: unknown;
  createdAt?: unknown;
  turnId?: unknown;
  metadata?: unknown;
  message?: unknown;
}

/** A normalized message ready for `SessionManager.appendMessage`. */
export interface ParsedAlmaMessage {
  id: string;
  role: MessageRole;
  content: string;
  timestamp: number;
  /** Provenance for agent messages (`reply` / `outreach` / `unknown`). */
  origin?: MessageOrigin;
  turnId?: string;
  sessionId?: string;
}

/** Result of ingesting one Alma row. */
export type IngestResult =
  | { ok: true; message: Message }
  | { ok: false; reason: string };

/** Outbound speak path used for outreach writeback (`HermesRuntime.send`). */
export type AlmaSend = (
  sessionId: string,
  content: string,
  metadata?: MessageMetadata,
) => Promise<Message>;

/** Options for {@link AlmaSessionAdapter}. */
export interface AlmaSessionAdapterOptions {
  sessions: SessionManager;
  send: AlmaSend;
  /** Injectable clock (ms since epoch). Defaults to `Date.now`. */
  now?: () => number;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function nonEmptyString(value: unknown): string | undefined {
  return typeof value === 'string' && value.trim() !== '' ? value : undefined;
}

function readTimestamp(value: unknown, fallback: number): number {
  if (typeof value === 'number' && Number.isFinite(value)) return value;
  if (typeof value === 'string') {
    const numeric = Number(value);
    if (value.trim() !== '' && Number.isFinite(numeric)) return numeric;
    const parsed = Date.parse(value);
    if (Number.isFinite(parsed)) return parsed;
  }
  return fallback;
}

function roleFrom(value: unknown): MessageRole | undefined {
  if (typeof value !== 'string') return undefined;
  const normalized = value.trim().toLowerCase();
  if (normalized === 'user' || normalized === 'human') return 'user';
  if (normalized === 'assistant' || normalized === 'agent' || normalized === 'bot') return 'agent';
  if (normalized === 'system') return 'system';
  return undefined;
}

function originFrom(...values: unknown[]): MessageOrigin | undefined {
  for (const value of values) {
    if (value === 'reply' || value === 'outreach' || value === 'unknown') return value;
  }
  return undefined;
}

/** Join all `type: 'text'` parts of a nested Alma message. */
export function extractAlmaText(parts: unknown): string {
  if (!Array.isArray(parts)) return '';
  const chunks: string[] = [];
  for (const raw of parts) {
    if (!isRecord(raw) || raw['type'] !== 'text') continue;
    const text = raw['text'] ?? raw['content'];
    if (typeof text === 'string' && text !== '') chunks.push(text);
  }
  return chunks.join('');
}

/** Deterministic id for rows that carry no host-owned message id. */
function stableHash(seed: string): string {
  return createHash('sha1').update(seed).digest('hex').slice(0, 20);
}

/**
 * Parse one Alma row (or bare nested message) into a kernel message.
 *
 * Returns `undefined` when the row has no usable role or text: non-text events
 * (tool calls, attachments with no text, blank turns) are ignored rather than
 * appended as empty user turns, which would corrupt emotion coupling and the
 * activity clock.
 */
export function parseAlmaMessage(
  raw: unknown,
  options: { now?: () => number; fallbackIndex?: number } = {},
): ParsedAlmaMessage | undefined {
  if (!isRecord(raw)) return undefined;
  const now = (options.now ?? (() => Date.now()))();

  const inner = isRecord(raw['message']) ? (raw['message'] as AlmaNestedMessage) : undefined;
  const nestedMeta = isRecord(inner?.['metadata']) ? inner['metadata'] : undefined;
  const rowMeta = isRecord(raw['metadata']) ? raw['metadata'] : undefined;

  const role = roleFrom(inner?.['role']) ?? roleFrom(raw['role']) ?? roleFrom(raw['kind']);
  if (role === undefined) return undefined;

  const content =
    extractAlmaText(inner?.['parts']) ||
    (typeof inner?.['content'] === 'string' ? inner['content'] : '') ||
    (typeof inner?.['text'] === 'string' ? inner['text'] : '') ||
    (typeof raw['content'] === 'string' ? raw['content'] : '') ||
    (typeof raw['text'] === 'string' ? raw['text'] : '');
  if (content.trim() === '') return undefined;

  const timestamp = readTimestamp(inner?.['timestamp'] ?? inner?.['createdAt'], now);
  const fromTimestamp = readTimestamp(raw['timestamp'] ?? raw['createdAt'], timestamp);
  const turnId = nonEmptyString(raw['turnId']);
  const sessionId = nonEmptyString(raw['sessionId']);

  const kind = raw['kind'];
  const origin =
    originFrom(raw['origin'], inner?.['origin'], rowMeta?.['origin'], nestedMeta?.['origin']) ??
    (kind === 'outreach' ? 'outreach' : role === 'agent' ? 'reply' : undefined);

  // Prefer the nested `message.id`, then the row's messageId, then the outer id.
  // Fall back to a deterministic hash so re-ingesting the same row never mints a
  // second message id (which would break digest evidence).
  const hostId =
    nonEmptyString(inner?.['id']) ??
    nonEmptyString(raw['messageId']) ??
    nonEmptyString(raw['id']);
  const id =
    hostId ??
    `alma-${stableHash(`${sessionId ?? ''}|${role}|${fromTimestamp}|${options.fallbackIndex ?? 0}|${content}`)}`;

  return {
    id,
    role,
    content,
    timestamp: fromTimestamp,
    ...(origin === undefined ? {} : { origin }),
    ...(turnId === undefined ? {} : { turnId }),
    ...(sessionId === undefined ? {} : { sessionId }),
  };
}

/**
 * Feed Alma rows into a kernel session, with stable ids and replay deduplication.
 *
 * - `user` rows go through `sessions.appendMessage('user', ...)` so the plugin's
 *   `message:appended` subscription couples emotion and resolves outcomes.
 * - Agent replies are appended with `{origin: 'reply'}` (or an explicit origin
 *   from the row) so `#isTurnEnd` schedules a digest only for real replies.
 * - `recordOutreach` is the *writeback* path for our own proactive sends: it
 *   speaks through `runtime.send` with `{origin: 'outreach'}` so the activity
 *   clock, `lastOutreach` and outcome tracking never mistake outreach for idle.
 */
export class AlmaSessionAdapter {
  readonly #sessions: SessionManager;
  readonly #send: AlmaSend;
  readonly #now: () => number;
  readonly #seenBySession = new Map<string, Set<string>>();

  constructor(options: AlmaSessionAdapterOptions) {
    this.#sessions = options.sessions;
    this.#send = options.send;
    this.#now = options.now ?? (() => Date.now());
  }

  /** Whether this session/message id has already been ingested. */
  hasSeen(sessionId: string, messageId: string): boolean {
    return this.#seenBySession.get(sessionId)?.has(messageId) === true;
  }

  /** Number of distinct message ids remembered for a session. */
  seenCount(sessionId: string): number {
    return this.#seenBySession.get(sessionId)?.size ?? 0;
  }

  /** Parse and append one Alma row. Blank/unparseable rows are ignored. */
  ingest(sessionId: string, raw: unknown, fallbackIndex?: number, historical = false): IngestResult {
    if (typeof sessionId !== 'string' || sessionId.trim() === '') {
      return { ok: false, reason: 'sessionId must be a non-empty string' };
    }
    const parsed = parseAlmaMessage(raw, { now: this.#now, fallbackIndex });
    if (!parsed) return { ok: false, reason: 'no usable role or text in Alma row' };
    if (this.hasSeen(sessionId, parsed.id)) {
      return { ok: false, reason: `duplicate message id "${parsed.id}"` };
    }

    const metadata: MessageMetadata = {};
    if (parsed.origin !== undefined) metadata.origin = parsed.origin;
    if (parsed.turnId !== undefined) metadata.turnId = parsed.turnId;

    this.#sessions.getOrCreate(sessionId);
    const message = this.#sessions.appendMessage(
      sessionId,
      parsed.role,
      parsed.content,
      Object.keys(metadata).length > 0 ? metadata : undefined,
      parsed.id,
      parsed.timestamp,
      historical,
    );
    this.#mark(sessionId, parsed.id);
    return { ok: true, message };
  }

  /**
   * Write back a proactive outreach as `{origin: 'outreach'}`.
   *
   * Calls `runtime.send` (the kernel's single speak path) so `message:outbound`
   * fires and the plugin's `#handleMessageAppended` records `lastOutreach`.
   */
  async recordOutreach(sessionId: string, text: string): Promise<Message> {
    // A proactive QQ push can target a user who has never written to Alma yet;
    // `runtime.send` requires the session to exist first.
    this.#sessions.getOrCreate(sessionId);
    const id = `outreach-${this.#now()}-${stableHash(`${sessionId}|${text}`)}`;
    const message = await this.#send(sessionId, text, { origin: 'outreach' });
    this.#mark(sessionId, id);
    return message;
  }

  /** Clear dedupe state (tests / session reset). */
  clear(): void {
    this.#seenBySession.clear();
  }

  #mark(sessionId: string, messageId: string): void {
    let seen = this.#seenBySession.get(sessionId);
    if (!seen) {
      seen = new Set<string>();
      this.#seenBySession.set(sessionId, seen);
    }
    seen.add(messageId);
  }
}
