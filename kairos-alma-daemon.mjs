/**
 * Resident launcher for KAIROS on the Alma host (ECS deployment).
 *
 * `bootAlmaBridge` wires the outbound `alma-qq-bridge` push adapter and exposes
 * `AlmaSessionAdapter.ingest()`, but the upstream `main()` has no inbound
 * source. This launcher owns the inbound side: it polls the local alma-server
 * HTTP API (`/api/threads`, `/api/threads/<id>/messages`) and feeds Alma rows
 * into `handle.sessionAdapter.ingest()` so emotion coupling, activity clocks,
 * and digests see real user turns.
 *
 * Zero runtime dependencies beyond the built `dist/` and node builtins.
 */
import { existsSync, mkdirSync, readFileSync, renameSync, writeFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { bootAlmaBridge } from './dist/alma-bridge/main.js';
const configPath = process.env.KAIROS_CONFIG ?? '/root/kairos/hermes.config.json';
const almaBase = (process.env.KAIROS_ALMA_BASE_URL ?? 'http://127.0.0.1:23001').replace(/\/+$/, '');
const threadMapPath = process.env.KAIROS_QQ_THREAD_MAP ?? '/root/alma-qq-bridge/threads.json';
const pollIntervalMs = Number(process.env.KAIROS_POLL_INTERVAL_MS ?? 3000);
const requestTimeoutMs = Number(process.env.KAIROS_POLL_TIMEOUT_MS ?? 6000);
const maxInitialMessages = Number(process.env.KAIROS_MAX_INITIAL_MESSAGES ?? 40);
const maxBootstrapMessages = Number(process.env.KAIROS_BOOTSTRAP_MESSAGES ?? 20);
const logQuiet = process.env.KAIROS_POLL_QUIET !== '1';
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
async function fetchJson(url) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), requestTimeoutMs);
  timer.unref?.();
  try {
    const response = await fetch(url, { signal: controller.signal });
    if (!response.ok) throw new Error(`HTTP ${response.status} for ${url}`);
    return await response.json();
  } finally {
    clearTimeout(timer);
  }
}
/** Read the bridge's qq -> thread mapping (no credentials in this file). */
function readThreadMap() {
  try {
    if (!existsSync(threadMapPath)) return [];
    const parsed = JSON.parse(readFileSync(threadMapPath, 'utf8'));
    if (typeof parsed !== 'object' || parsed === null) return [];
    const out = [];
    for (const [qq, entry] of Object.entries(parsed)) {
      const threadId = typeof entry === 'object' && entry !== null ? entry.thread_id : undefined;
      if (typeof threadId === 'string' && threadId !== '') {
        out.push({ threadId, qq: typeof entry.qq === 'string' ? entry.qq : qq });
      }
    }
    return out;
  } catch (error) {
    console.warn(`[kairos-poll] failed to read thread map ${threadMapPath}: ${String(error)}`);
    return [];
  }
}
/** Discover QQ threads to ingest: bridge mapping first, then `QQ <openid>` titles. */
async function discoverThreads() {
  const byId = new Map();
  for (const item of readThreadMap()) byId.set(item.threadId, item.qq);
  const threads = await fetchJson(`${almaBase}/api/threads`);
  if (!Array.isArray(threads)) throw new Error('/api/threads did not return an array');
  for (const thread of threads) {
    if (typeof thread?.id !== 'string' || thread.id === '') continue;
    if (byId.has(thread.id)) continue;
    const match = typeof thread.title === 'string' ? /^QQ\s+([0-9A-Fa-f]+)\s*$/.exec(thread.title) : null;
    if (match?.[1]) byId.set(thread.id, match[1]);
  }
  return [...byId.entries()].map(([threadId, qq]) => ({ threadId, qq }));
}
function loadPollState(path) {
  try {
    const parsed = JSON.parse(readFileSync(path, 'utf8'));
    if (typeof parsed === 'object' && parsed !== null && typeof parsed.byThread === 'object') {
      return { byThread: { ...parsed.byThread } };
    }
  } catch {
    // Fresh state.
  }
  return { byThread: {} };
}
function savePollState(path, state) {
  mkdirSync(dirname(path), { recursive: true });
  const tmp = `${path}.tmp`;
  writeFileSync(tmp, JSON.stringify(state, null, 2), 'utf8');
  // Atomic replace so a crash mid-write cannot corrupt state.
  renameSync(tmp, path);
}
/** Normalize the role of an Alma row (outer or nested `message`). */
function rowRole(row) {
  const raw = row?.message?.role ?? row?.role ?? row?.kind;
  if (typeof raw !== 'string') return undefined;
  const role = raw.trim().toLowerCase();
  if (role === 'user' || role === 'human') return 'user';
  if (role === 'assistant' || role === 'agent' || role === 'bot') return 'assistant';
  return undefined;
}
async function main() {
  const handle = await bootAlmaBridge({ argv: [], configPath, signals: [] });
  const statePath = join(handle.dataDir, 'poll-state.json');
  const state = loadPollState(statePath);
  let stopping = false;
  let inFlight = false;
  /**
   * Rebuild kernel sessions on restart before polling.
   *
   * Poll state advances past already-seen message ids, so a restarted daemon sees
   * zero new rows and `ctx.sessions.list()` stays empty — the heartbeat then has
   * nothing to tick, and `#save()` can prune the restored HOLD queue to `{}`.
   * Replaying the last user and assistant turns of each known thread recreates
   * the session; `ingest()` deduplicates by message id, so replays are safe.
   */
  const bootstrapSessions = async () => {
    const targets = await discoverThreads();
    for (const { threadId } of targets) {
      if (stopping) break;
      const lastId = state.byThread[threadId];
      if (typeof lastId !== 'string') continue;
      try {
        const rows = await fetchJson(
          `${almaBase}/api/threads/${encodeURIComponent(threadId)}/messages?limit=${maxBootstrapMessages}`,
        );
        if (!Array.isArray(rows) || rows.length === 0) continue;
        const recent = rows.slice(-maxBootstrapMessages);
        let lastUser = -1;
        let lastAssistant = -1;
        for (let i = 0; i < recent.length; i += 1) {
          const role = rowRole(recent[i]);
          if (role === 'user') lastUser = i;
          else if (role === 'assistant') lastAssistant = i;
        }
        const replayIndexes = [lastUser, lastAssistant]
          .filter((i) => i >= 0)
          .sort((a, b) => a - b);
        let replayed = 0;
        for (const i of replayIndexes) {
          const row = recent[i];
          const result = handle.sessionAdapter.ingest(threadId, { ...row, sessionId: threadId }, i, true);
          if (result.ok) replayed += 1;
        }
        console.log(
          `[kairos-boot] thread=${threadId} replayed=${replayed} sessions=${handle.runtime.sessions.list().length}`,
        );
      } catch (error) {
        console.warn(`[kairos-boot] replay failed for ${threadId}: ${String(error)}`);
      }
    }
  };
  const pollOnce = async () => {
    if (stopping || inFlight) return;
    inFlight = true;
    try {
      const targets = await discoverThreads();
      let ingested = 0;
      let duplicates = 0;
      let changed = false;
      for (const { threadId } of targets) {
        if (stopping) break;
        const rows = await fetchJson(`${almaBase}/api/threads/${encodeURIComponent(threadId)}/messages`);
        if (!Array.isArray(rows) || rows.length === 0) continue;
        const lastId = state.byThread[threadId];
        let start = 0;
        if (typeof lastId === 'string') {
          const index = rows.findIndex((row) => row && row.id === lastId);
          start = index >= 0 ? index + 1 : Math.max(0, rows.length - maxInitialMessages);
        } else {
          start = Math.max(0, rows.length - maxInitialMessages);
        }
        for (let i = start; i < rows.length; i += 1) {
          const row = rows[i];
          if (!row || typeof row !== 'object') continue;
          const result = handle.sessionAdapter.ingest(threadId, { ...row, sessionId: threadId }, i);
          if (result.ok) ingested += 1;
          else duplicates += 1;
        }
        const newestId = rows[rows.length - 1]?.id;
        if (typeof newestId === 'string' && newestId !== lastId) {
          state.byThread[threadId] = newestId;
          changed = true;
        }
      }
      if (changed) savePollState(statePath, state);
      if (logQuiet && (ingested > 0 || targets.length === 0)) {
        console.log(
          `[kairos-poll] threads=${targets.length} ingested=${ingested} skipped=${duplicates}`,
        );
      }
    } catch (error) {
      console.warn(`[kairos-poll] poll failed: ${String(error)}`);
    } finally {
      inFlight = false;
    }
  };
  try {
    await bootstrapSessions();
  } catch (error) {
    console.warn(`[kairos-boot] replay pass failed: ${String(error)}`);
  }
  await pollOnce();
  const timer = setInterval(() => { void pollOnce(); }, pollIntervalMs);
  timer.unref?.();
  const keepAlive = setInterval(() => {}, 2 ** 31 - 1);
  let shutdown;
  const stop = (signal) => {
    if (shutdown) return shutdown;
    stopping = true;
    clearInterval(timer);
    shutdown = (async () => {
      console.log(`[kairos-poll] received ${signal}, shutting down…`);
      await handle.stop(signal);
      clearInterval(keepAlive);
    })();
    return shutdown;
  };
  for (const signal of ['SIGINT', 'SIGTERM', 'SIGBREAK']) {
    process.on(signal, () => { void stop(signal); });
  }
}
main().catch((error) => {
  console.error('[kairos-poll] failed to start:', error);
  process.exitCode = 1;
});
