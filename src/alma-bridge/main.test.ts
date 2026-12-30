import { existsSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { afterEach, describe, expect, it, vi } from 'vitest';
import {
  DEFAULT_ALMA_BRIDGE,
  DEFAULT_HERMES_BRIDGE,
  defaultConfigWarn,
  loadConfig,
  type ConfigWarning,
  type HermesConfig,
} from '../config/config.js';
import { DEFAULT_EMOTION_DYNAMICS, DEFAULT_EMOTION_STATE } from '../builtins/proactive-chat/emotion.js';
import { MockProvider } from '../llm/mock.js';
import type { AlmaFetch } from './delivery-adapter.js';
import {
  AlmaArgvError,
  AlmaBridgeDisabledError,
  bootAlmaBridge,
  expandDataDir,
  parseAlmaArgs,
  resolveAlmaBridgeArgs,
} from './main.js';

const tempDirs: string[] = [];

function makeTempDir(): string {
  const dir = mkdtempSync(join(tmpdir(), 'alma-bridge-'));
  tempDirs.push(dir);
  return dir;
}

afterEach(() => {
  while (tempDirs.length > 0) {
    const dir = tempDirs.pop();
    if (dir) rmSync(dir, { recursive: true, force: true });
  }
});

function testConfig(overrides: Partial<HermesConfig> = {}): HermesConfig {
  return {
    llm: { baseURL: 'http://127.0.0.1:11434/v1', apiKey: '', model: 'mock', requestTimeoutMs: 1000 },
    jev: { apiKey: '', baseURL: 'https://api.commandcode.ai/provider/v1/systemone', model: 'typesafe/jev', requestTimeoutMs: 1000 },
    storage: { dataDir: '.hermes-data' },
    hermesBridge: { ...DEFAULT_HERMES_BRIDGE, enabled: false },
    almaBridge: { ...DEFAULT_ALMA_BRIDGE },
    plugins: {
      proactiveChat: {
        decision: { gate: { mode: 'score' } },
        delivery: { mode: 'delegate' },
      },
    },
    ...overrides,
  };
}

const silentLogger = {
  info: vi.fn(),
  warn: vi.fn(),
  error: vi.fn(),
};

const okFetch: AlmaFetch = async () => ({ ok: true, status: 200, text: async () => '{"ok":true}' });

describe('Alma config slice', () => {
  it('exposes disabled-by-default almaBridge defaults without requiring hermesBridge', () => {
    const config = loadConfig({ configPath: join(makeTempDir(), 'absent.json'), env: {} });
    expect(config.almaBridge).toEqual(DEFAULT_ALMA_BRIDGE);
    expect(config.hermesBridge.enabled).toBe(false);
  });

  it('loads and validates the almaBridge section from a config file', () => {
    const dir = makeTempDir();
    const path = join(dir, 'hermes.config.json');
    writeFileSync(
      path,
      JSON.stringify({
        almaBridge: {
          enabled: true,
          dataDir: '~/.config/alma/kairos-data',
          pushUrl: 'http://127.0.0.1:23102/push',
          qq: 'qq-10001',
        },
      }),
      'utf8',
    );
    const warnings: ConfigWarning[] = [];
    const config = loadConfig({ configPath: path, env: {}, onWarn: (w) => warnings.push(w) });
    expect(config.almaBridge).toEqual({
      enabled: true,
      dataDir: '~/.config/alma/kairos-data',
      pushUrl: 'http://127.0.0.1:23102/push',
      qq: 'qq-10001',
    });
    expect(warnings).toEqual([]);
  });

  it('warns on non-object almaBridge section and keeps defaults', () => {
    const dir = makeTempDir();
    const path = join(dir, 'hermes.config.json');
    writeFileSync(path, JSON.stringify({ almaBridge: 7 }), 'utf8');
    const warnings: ConfigWarning[] = [];
    const config = loadConfig({ configPath: path, env: {}, onWarn: (w) => warnings.push(w) });
    expect(config.almaBridge).toEqual(DEFAULT_ALMA_BRIDGE);
    expect(warnings.map((w) => w.field)).toEqual(['almaBridge']);
  });
});

describe('parseAlmaArgs / resolveAlmaBridgeArgs', () => {
  it('parses all flags and marks explicitLaunch', () => {
    const args = parseAlmaArgs([
      '--config', 'C:/cfg/hermes.config.json',
      '--data-dir', 'D:/kairos-data',
      '--push-url', 'http://127.0.0.1:23102/push',
      '--qq', 'qq-10001',
      '--run-once',
    ]);
    expect(args).toEqual({
      config: 'C:/cfg/hermes.config.json',
      dataDir: 'D:/kairos-data',
      pushUrl: 'http://127.0.0.1:23102/push',
      qq: 'qq-10001',
      runOnce: true,
      explicitLaunch: true,
    });
  });

  it('throws AlmaArgvError on empty string flags', () => {
    expect(() => parseAlmaArgs(['--data-dir', ''])).toThrow(AlmaArgvError);
    expect(() => parseAlmaArgs(['--qq', ''])).toThrow(AlmaArgvError);
  });

  it('applies argv precedence and implies enabled on explicit launch', () => {
    const config = testConfig();
    const resolved = resolveAlmaBridgeArgs(config, parseAlmaArgs([
      '--data-dir', 'D:/data',
      '--push-url', 'http://127.0.0.1:9999/push',
      '--qq', 'qq-42',
    ]));
    expect(resolved.bridge.enabled).toBe(true);
    expect(resolved.bridge.pushUrl).toBe('http://127.0.0.1:9999/push');
    expect(resolved.bridge.qq).toBe('qq-42');
    expect(resolved.dataDir).toBe('D:/data');

    const disabled = resolveAlmaBridgeArgs(config, {}, {
      onWarn: defaultConfigWarn,
      home: () => '/home/alma',
    });
    expect(disabled.bridge.enabled).toBe(false);
    expect(disabled.dataDir).toBe(expandDataDir(DEFAULT_ALMA_BRIDGE.dataDir, () => '/home/alma'));
    expect(disabled.dataDir).toBe('/home/alma/.config/alma/kairos-data');
  });

  it('expands ~ to the home directory', () => {
    expect(expandDataDir('~/kairos-data', () => '/home/alma')).toBe('/home/alma/kairos-data');
    expect(expandDataDir('~', () => '/home/alma')).toBe('/home/alma');
  });
});

describe('bootAlmaBridge', () => {
  it('refuses to boot when almaBridge is disabled and no argv is given', async () => {
    await expect(bootAlmaBridge({ config: testConfig(), logger: silentLogger })).rejects.toThrow(
      AlmaBridgeDisabledError,
    );
  });

  it('boots with hermesBridge.enabled=false, uses the Alma dataDir, and runs one heartbeat', async () => {
    const dataDir = makeTempDir();
    const config = testConfig({
      almaBridge: {
        ...DEFAULT_ALMA_BRIDGE,
        enabled: true,
        dataDir,
        pushUrl: 'http://127.0.0.1:23102/push',
      },
    });
    const handle = await bootAlmaBridge({
      config,
      llm: new MockProvider(),
      fetchImpl: okFetch,
      logger: silentLogger,
      onWarn: () => {},
    });

    try {
      expect(handle.runtime.started).toBe(true);
      expect(handle.dataDir).toBe(resolve(dataDir));
      expect(handle.bridge.pushUrl).toBe('http://127.0.0.1:23102/push');
      expect(handle.deliveryMode).toBe('delegate');
      // Plugin config slice is passed through untouched and emotion constants stay calibrated.
      expect(handle.plugin.config?.decision.gate.mode).toBe('score');
      expect(DEFAULT_EMOTION_STATE).toEqual({ valence: 0.7, arousal: 0.8, socialNeed: 0.5 });
      expect(DEFAULT_EMOTION_DYNAMICS).toEqual({
        decayRatePerHour: 0.1,
        socialNeedGrowthPerHour: 0.2,
        arousalFloor: 0.2,
      });

      const ingested = handle.sessionAdapter.ingest('qq-10001', {
        id: 'row-1',
        message: { id: 'alma-m-1', role: 'user', parts: [{ type: 'text', text: 'hi Alma' }] },
      });
      expect(ingested.ok).toBe(true);
      expect(handle.runtime.sessions.get('qq-10001')?.messages[0]?.id).toBe('alma-m-1');

      await handle.runOnce();
      await handle.stop();
      expect(handle.runtime.started).toBe(false);
      expect(existsSync(join(dataDir, 'proactive-chat.json'))).toBe(true);
    } finally {
      await handle.stop();
    }
  });

  it('overrides config from argv and boots from a config file', async () => {
    const dataDir = makeTempDir();
    const configPath = join(dataDir, 'hermes.config.json');
    writeFileSync(
      configPath,
      JSON.stringify({
        hermesBridge: { enabled: false },
        almaBridge: { enabled: true, dataDir, pushUrl: 'http://127.0.0.1:23102/push', qq: 'qq-7' },
        plugins: { proactiveChat: { decision: { gate: { mode: 'score' } }, delivery: { mode: 'self' } } },
      }),
      'utf8',
    );
    const handle = await bootAlmaBridge({
      argv: ['--config', configPath, '--push-url', 'http://127.0.0.1:9999/push'],
      llm: new MockProvider(),
      fetchImpl: okFetch,
      logger: silentLogger,
      onWarn: () => {},
    });
    try {
      expect(handle.bridge.pushUrl).toBe('http://127.0.0.1:9999/push');
      expect(handle.bridge.qq).toBe('qq-7');
      expect(handle.dataDir).toBe(resolve(dataDir));
      expect(handle.deliveryMode).toBe('self');
    } finally {
      await handle.stop();
    }
  });
});
