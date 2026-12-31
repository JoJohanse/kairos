/**
 * Local integration harness for the resident Alma daemon boot replay.
 *
 * Stubs the three HTTP endpoints the daemon depends on (alma-server, magpie
 * LLM, QQ bridge push) and boots the real daemon three times against the same
 * data directory:
 *   1. cold boot (empty poll-state) ingests all messages;
 *   2. restart with an advanced poll-state and no new messages replay sessions;
 *   3. a further restart keeps sessions tickable and never prunes to `{}`.
 *
 * Zero dependencies beyond node builtins. Run with `node scripts/test-daemon-boot.mjs`.
 */
import { spawn } from 'node:child_process';
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { createServer } from 'node:http';
import { tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const root = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const daemonPath = join(root, 'kairos-alma-daemon.mjs');
const threadId = 'test-thread';
const qq = 'TESTQQ';

let passed = 0;
let failed = 0;
const check = (name, ok, detail = '') => {
  if (ok) {
    passed += 1;
    console.log(`PASS ${name}${detail ? ` — ${detail}` : ''}`);
  } else {
    failed += 1;
    console.error(`FAIL ${name}${detail ? ` — ${detail}` : ''}`);
  }
};

const json = (res, data, status = 200) => {
  res.writeHead(status, { 'content-type': 'application/json' });
  res.end(JSON.stringify(data));
};

async function listen(server) {
  await new Promise((done, reject) => {
    server.once('error', reject);
    server.listen(0, '127.0.0.1', done);
  });
  return server.address().port;
}

const now = Date.now();
const messages = [
  {
    id: 'row-1',
    threadId,
    message: {
      id: 'msg-1',
      role: 'user',
      parts: [{ type: 'text', text: 'first user turn from 70 minutes ago' }],
    },
    timestamp: new Date(now - 70 * 60_000).toISOString(),
    metadata: {},
  },
  {
    id: 'row-2',
    threadId,
    message: {
      id: 'msg-2',
      role: 'assistant',
      parts: [{ type: 'text', text: 'assistant reply from 69 minutes ago' }],
    },
    timestamp: new Date(now - 69 * 60_000).toISOString(),
    metadata: {},
  },
  {
    id: 'row-3',
    threadId,
    message: {
      id: 'msg-3',
      role: 'user',
      parts: [{ type: 'text', text: 'second user turn from 65 minutes ago' }],
    },
    timestamp: new Date(now - 65 * 60_000).toISOString(),
    metadata: {},
  },
];

let pushCount = 0;
let llmCount = 0;
const almaServer = createServer((req, res) => {
  if (req.url === '/api/threads') return json(res, [{ id: threadId, title: `QQ ${qq}` }]);
  if (req.url === `/api/threads/${threadId}/messages` || req.url?.startsWith(`/api/threads/${threadId}/messages?`)) {
    return json(res, messages);
  }
  return json(res, { error: 'not found' }, 404);
});
const llmServer = createServer((req, res) => {
  let body = '';
  req.on('data', (chunk) => { body += chunk; });
  req.on('end', () => {
    llmCount += 1;
    json(res, {
      id: 'chatcmpl-mock',
      object: 'chat.completion',
      created: Math.floor(Date.now() / 1000),
      model: 'group/flash',
      choices: [
        { index: 0, message: { role: 'assistant', content: 'hey, just checking in~' }, finish_reason: 'stop' },
      ],
      usage: { prompt_tokens: 10, completion_tokens: 5, total_tokens: 15 },
    });
  });
});
const pushServer = createServer((req, res) => {
  let body = '';
  req.on('data', (chunk) => { body += chunk; });
  req.on('end', () => {
    pushCount += 1;
    console.log(`[mock-push] #${pushCount} ${req.method} ${req.url} bytes=${body.length}`);
    json(res, { ok: true });
  });
});

/** Boot the daemon once, stream output, wait for a predicate, then SIGTERM. */
async function bootOnce(label, configPath, threadMapPath, almaPort, waitFor, waitMs = 9000) {
  const lines = [];
  const child = spawn(process.execPath, [daemonPath], {
    env: {
      ...process.env,
      KAIROS_CONFIG: configPath,
      KAIROS_ALMA_BASE_URL: `http://127.0.0.1:${almaPort}`,
      KAIROS_QQ_THREAD_MAP: threadMapPath,
      KAIROS_POLL_INTERVAL_MS: '400',
      KAIROS_POLL_QUIET: '0',
    },
    stdio: ['ignore', 'pipe', 'pipe'],
  });
  const onData = (chunk) => {
    for (const line of String(chunk).split(/\r?\n/)) {
      if (line.trim() === '') continue;
      lines.push(line);
      console.log(`[${label}] ${line}`);
    }
  };
  child.stdout.on('data', onData);
  child.stderr.on('data', onData);
  const matched = await new Promise((done) => {
    const started = Date.now();
    const timer = setInterval(() => {
      if (waitFor(lines) || Date.now() - started > waitMs) {
        clearInterval(timer);
        done(waitFor(lines));
      }
    }, 100);
  });
  // Let a couple more heartbeats run before shutdown.
  await new Promise((done) => setTimeout(done, 1200));
  const exited = await new Promise((done) => {
    if (child.exitCode !== null) return done(child.exitCode);
    child.once('exit', (code) => done(code));
    child.kill('SIGTERM');
    setTimeout(() => { if (child.exitCode === null) child.kill('SIGKILL'); }, 3000);
  });
  return { matched, lines, exited };
}

const main = async () => {
  const [almaPort, llmPort, pushPort] = await Promise.all([
    listen(almaServer), listen(llmServer), listen(pushServer),
  ]);
  const tmp = mkdtempSync(join(tmpdir(), 'kairos-boot-test-'));
  const dataDir = join(tmp, 'data');
  const configPath = join(tmp, 'hermes.config.json');
  const threadMapPath = join(tmp, 'threads.json');
  writeFileSync(configPath, JSON.stringify({
    llm: { baseURL: `http://127.0.0.1:${llmPort}`, apiKey: '', model: 'group/flash', requestTimeoutMs: 3000 },
    storage: { dataDir },
    almaBridge: { enabled: true, dataDir, pushUrl: `http://127.0.0.1:${pushPort}/push`, qq },
    plugins: {
      proactiveChat: {
        heartbeat: { intervalMs: 300 },
        decision: {
          sendThreshold: 0.55,
          holdThreshold: 0.01,
          noSendAfterActivityMinutes: 0,
          cooldownMinutes: 1,
          gate: { mode: 'score' },
        },
        delivery: { mode: 'self' },
        emotion: { decayRatePerHour: 0.1, socialNeedGrowthPerHour: 0.4, arousalFloor: 0.25 },
        persistence: { enabled: true, saveIntervalTicks: 1 },
      },
    },
  }, null, 2));
  writeFileSync(threadMapPath, JSON.stringify({ [qq]: { thread_id: threadId, qq } }));

  const readSnapshot = () => JSON.parse(readFileSync(join(dataDir, 'proactive-chat.json'), 'utf8'));
  const readPollState = () => JSON.parse(readFileSync(join(dataDir, 'poll-state.json'), 'utf8'));
  try {
    // (a) Cold boot: no poll-state, ingest all three messages.
    const boot1 = await bootOnce(
      'boot1', configPath, threadMapPath, almaPort,
      (ls) => ls.some((l) => l.includes('ingested=3')) && ls.some((l) => l.includes('[proactive-chat] save')),
    );
    check('a. cold boot ingested 3 messages', boot1.matched);
    check('a. poll-state advanced to last message', readPollState().byThread[threadId] === 'row-3');
    const snap1 = readSnapshot();
    check('a. snapshot has live session', Object.keys(snap1.sessions || {}).includes(threadId),
      `sessions=${Object.keys(snap1.sessions || {}).length}`);

    // (b) Restart with advanced poll-state and no new messages: replay rebuilds session.
    // Seed a snapshot saved 75 minutes ago so emotion evolution across downtime
    // is observable and any live-user coupling would reset socialNeed to 0.1.
    const seeded = JSON.parse(readFileSync(join(dataDir, 'proactive-chat.json'), 'utf8'));
    seeded.savedAt = Date.now() - 75 * 60_000;
    seeded.sessions[threadId] = {
      emotion: { valence: 0.7, arousal: 0.25, socialNeed: 0.1 },
      sends: [],
      queue: [],
      lastSeenAt: seeded.savedAt,
    };
    writeFileSync(join(dataDir, 'proactive-chat.json'), JSON.stringify(seeded, null, 2));
    const boot2 = await bootOnce(
      'boot2', configPath, threadMapPath, almaPort,
      (ls) => ls.some((l) => l.includes('[kairos-boot]')) && ls.some((l) => l.includes('[proactive-chat] save')),
    );
    check('b. boot replay logged with sessions>=1',
      boot2.lines.some((l) => /\[kairos-boot\] thread=test-thread replayed=2 sessions=1/.test(l)));
    const snap2 = readSnapshot();
    check('b. snapshot not pruned to {}', Object.keys(snap2.sessions || {}).includes(threadId),
      `sessions=${Object.keys(snap2.sessions || {}).length}`);
    const replayStub = Object.values(snap2.sessions?.[threadId]?.queue ?? {})[0];
    const replaySilence = replayStub?.breakdown?.silenceMinutes;
    check('b. replay preserves historical silence (not now)',
      typeof replaySilence === 'number' && replaySilence > 55 && replaySilence < 80,
      `silenceMinutes=${replaySilence}`);
    const replaySocialNeed = snap2.sessions?.[threadId]?.emotion?.socialNeed;
    check('b. replay does not couple emotion (socialNeed not reset to 0.1)',
      typeof replaySocialNeed === 'number' && replaySocialNeed > 0.45,
      `socialNeed=${replaySocialNeed}`);

    // (c) Third boot: sessions remain tickable; save keeps them.
    const boot3 = await bootOnce(
      'boot3', configPath, threadMapPath, almaPort,
      (ls) => ls.some((l) => l.includes('[proactive-chat] save sessions=1 live=1')),
    );
    check('c. third boot has tickable session', boot3.matched);
    check('c. third boot replayed 2 and saw session',
      boot3.lines.some((l) => /\[kairos-boot\] thread=test-thread replayed=2 sessions=1/.test(l)));
    const snap3 = readSnapshot();
    check('c. snapshot still non-empty', Object.keys(snap3.sessions || {}).includes(threadId));
    console.log(`[observe] pushCount=${pushCount} llmCount=${llmCount}`);
  } finally {
    almaServer.close();
    llmServer.close();
    pushServer.close();
    rmSync(tmp, { recursive: true, force: true });
  }
  console.log(`passed=${passed} failed=${failed}`);
  process.exitCode = failed === 0 ? 0 : 1;
};
main().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
