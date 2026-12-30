/**
 * Alma-side KAIROS bridge entry.
 *
 * Boots the same kernel and `ProactiveChatPlugin` as the Hermes sidecar, but
 * with an Alma session adapter (inbound) and an `alma-qq-bridge` push adapter
 * (outbound). It does not import `src/hermes-bridge/` or `hermes-plugin/`, and it
 * does not touch `hermesBridge.enabled` — the Hermes bridge can stay disabled.
 *
 * Two run modes:
 * - daemon (default): `runtime.start()`, keep the process alive, heartbeat on
 *   the plugin's own configured scheduler interval.
 * - `--run-once`: boot, force one `plugin.runOnce()` evaluation, tear down.
 *
 * Zero runtime dependencies beyond node builtins.
 */

import { homedir } from 'node:os';
import { resolve, isAbsolute } from 'node:path';
import { parseArgs } from 'node:util';
import { fileURLToPath } from 'node:url';
import {
  DEFAULT_ALMA_BRIDGE,
  defaultConfigWarn,
  loadConfig,
  resolveAlmaBridgeConfig,
  type AlmaBridgeConfig,
  type ConfigWarnHandler,
  type HermesConfig,
} from '../config/config.js';
import { HermesRuntime } from '../core/runtime.js';
import { ProactiveChatPlugin } from '../builtins/proactive-chat/index.js';
import type { ProactiveDeliveryMode } from '../builtins/proactive-chat/types.js';
import type { JevProvider } from '../jev/types.js';
import type { LLMProvider } from '../llm/types.js';
import { OpenAICompatibleProvider } from '../llm/openai-compatible.js';
import {
  createAlmaDeliveryHandler,
  defaultAlmaFetch,
  type AlmaFetch,
} from './delivery-adapter.js';
import { AlmaSessionAdapter } from './session-adapter.js';

/** Signals treated as a graceful stop request (SIGBREAK supports Windows CTRL_BREAK_EVENT). */
export const ALMA_SHUTDOWN_SIGNALS = ['SIGINT', 'SIGTERM', 'SIGBREAK'] as const;

/** Diagnostics sink; injectable so tests can capture boot lines. */
export interface AlmaLogger {
  info(message: string, ...args: unknown[]): void;
  warn(message: string, ...args: unknown[]): void;
  error(message: string, ...args: unknown[]): void;
}

/** Default logger routing to the matching `console` method. */
export const consoleAlmaLogger: AlmaLogger = {
  info: (message, ...args) => console.log(message, ...args),
  warn: (message, ...args) => console.warn(message, ...args),
  error: (message, ...args) => console.error(message, ...args),
};

/** Process side effects needed by the boot lifecycle; injectable for tests. */
export interface AlmaBootProcess {
  readonly pid: number;
  onSignal(signal: string, handler: () => void): void;
  setExitCode(code: number): void;
}

const nodeBootProcess: AlmaBootProcess = {
  pid: process.pid,
  onSignal: (signal, handler) => {
    process.on(signal as NodeJS.Signals, handler);
  },
  setExitCode: (code) => {
    process.exitCode = code;
  },
};

/** One parsed Alma argv flag (all optional). */
export interface AlmaArgv {
  config?: string;
  dataDir?: string;
  pushUrl?: string;
  qq?: string;
  enable?: boolean;
  runOnce?: boolean;
  /** True when at least one known flag was present — implies an explicit launch. */
  explicitLaunch?: boolean;
}

/** Thrown by {@link parseAlmaArgs} for a malformed flag value. */
export class AlmaArgvError extends Error {
  constructor(message: string) {
    super(message);
    this.name = 'AlmaArgvError';
  }
}

const ARG_OPTIONS = {
  config: { type: 'string' },
  'data-dir': { type: 'string' },
  'push-url': { type: 'string' },
  qq: { type: 'string' },
  enable: { type: 'boolean' },
  'run-once': { type: 'boolean' },
} as const;

/**
 * Parse Alma bridge argv. Unknown flags/positionals are ignored so a wrapper
 * can pass extra arguments.
 */
export function parseAlmaArgs(argv: readonly string[]): AlmaArgv {
  let values: Record<string, unknown>;
  try {
    const parsed = parseArgs({
      args: [...argv],
      options: ARG_OPTIONS,
      strict: false,
      allowPositionals: true,
    });
    values = parsed.values as Record<string, unknown>;
  } catch (error) {
    throw new AlmaArgvError(
      `failed to parse alma argv: ${error instanceof Error ? error.message : String(error)}`,
    );
  }

  const string = (key: string): string | undefined =>
    typeof values[key] === 'string' ? (values[key] as string) : undefined;
  const bool = (key: string): boolean | undefined =>
    typeof values[key] === 'boolean' ? (values[key] as boolean) : undefined;

  const result: AlmaArgv = {};
  const config = string('config');
  if (config !== undefined) {
    if (config.trim() === '') throw new AlmaArgvError('--config must be a non-empty path');
    result.config = config;
  }
  const dataDir = string('data-dir');
  if (dataDir !== undefined) {
    if (dataDir.trim() === '') throw new AlmaArgvError('--data-dir must be a non-empty path');
    result.dataDir = dataDir;
  }
  const pushUrl = string('push-url');
  if (pushUrl !== undefined) {
    if (pushUrl.trim() === '') throw new AlmaArgvError('--push-url must be a non-empty URL');
    result.pushUrl = pushUrl;
  }
  const qq = string('qq');
  if (qq !== undefined) {
    if (qq.trim() === '') throw new AlmaArgvError('--qq must be a non-empty QQ id');
    result.qq = qq;
  }
  const enable = bool('enable');
  if (enable !== undefined) result.enable = enable;
  const runOnce = bool('run-once');
  if (runOnce !== undefined) result.runOnce = runOnce;

  const flagsPresent = argv.some((token) => {
    if (!token.startsWith('--')) return false;
    const name = token.slice(2).split('=')[0];
    return name !== undefined && Object.prototype.hasOwnProperty.call(ARG_OPTIONS, name);
  });
  if (flagsPresent) result.explicitLaunch = true;
  return result;
}

/** Expand a leading `~` to the user's home directory. */
export function expandDataDir(dataDir: string, home: () => string = homedir): string {
  if (dataDir === '~') return home();
  if (dataDir.startsWith('~/') || dataDir.startsWith('~\\')) {
    const rest = dataDir.slice(2).replace(/^[\\/]+/, '');
    return `${home().replace(/[\\/]+$/, '')}/${rest}`;
  }
  return isAbsolute(dataDir) ? dataDir : resolve(dataDir);
}

/** Result of applying argv over a resolved config. */
export interface ResolvedAlmaArgs {
  config: HermesConfig;
  bridge: AlmaBridgeConfig;
  /** Expanded data directory for plugin state. */
  dataDir: string;
  runOnce: boolean;
}

/**
 * Apply argv over `config`. Precedence is argv > config file > built-in default.
 * Explicit launch flags (or `--enable` / `--run-once`) imply `enabled: true`,
 * mirroring the Hermes bridge's launch convention.
 */
export function resolveAlmaBridgeArgs(
  config: HermesConfig,
  args: AlmaArgv,
  options: { onWarn?: ConfigWarnHandler; home?: () => string } = {},
): ResolvedAlmaArgs {
  const bridge = resolveAlmaBridgeConfig(
    {
      ...config.almaBridge,
      ...(args.dataDir !== undefined ? { dataDir: args.dataDir } : {}),
      ...(args.pushUrl !== undefined ? { pushUrl: args.pushUrl } : {}),
      ...(args.qq !== undefined ? { qq: args.qq } : {}),
      ...(args.enable === true || args.explicitLaunch === true || args.runOnce === true
        ? { enabled: true }
        : {}),
    },
    { onWarn: options.onWarn ?? defaultConfigWarn },
  );
  return {
    config,
    bridge,
    dataDir: expandDataDir(bridge.dataDir, options.home),
    runOnce: args.runOnce === true,
  };
}

/** Options for {@link bootAlmaBridge}; every default is the production adapter. */
export interface AlmaBootOptions {
  /** Raw argv after the script name. Defaults to `[]`. */
  argv?: readonly string[];
  /** Config override (tests). Defaults to `loadConfig(...)`. */
  config?: HermesConfig;
  /** Explicit config file path (defaults to `<cwd>/hermes.config.json`). */
  configPath?: string;
  /** Working directory for config loading. Defaults to `process.cwd()`. */
  cwd?: string;
  /** Environment source for `loadConfig`. Defaults to `process.env`. */
  env?: NodeJS.ProcessEnv;
  /** Warning sink for silently-rejected config fields. */
  onWarn?: ConfigWarnHandler;
  /** LLM provider override (tests). */
  llm?: LLMProvider;
  /** Jev provider override (tests). Takes precedence over `ctx.jev`. */
  jev?: JevProvider;
  /** Outbound push transport (defaults to `globalThis.fetch`). */
  fetchImpl?: AlmaFetch;
  /** Diagnostics sink. */
  logger?: AlmaLogger;
  /** Injectable clock (ms since epoch). */
  now?: () => number;
  /** Signals that trigger graceful shutdown. Defaults to none (main installs them). */
  signals?: readonly string[];
  /** Process adapter. Defaults to the real `process`. */
  process?: AlmaBootProcess;
}

/** Handle over a booted Alma bridge. */
export interface AlmaBootHandle {
  readonly runtime: HermesRuntime;
  readonly plugin: ProactiveChatPlugin;
  readonly sessionAdapter: AlmaSessionAdapter;
  readonly config: HermesConfig;
  readonly bridge: AlmaBridgeConfig;
  readonly dataDir: string;
  /** Delivery mode resolved by the plugin's own config slice (`self` | `delegate`). */
  readonly deliveryMode: ProactiveDeliveryMode;
  /** Force one immediate heartbeat evaluation. */
  runOnce(): Promise<void>;
  /** Idempotent graceful shutdown: runtime teardown only (no sockets owned). */
  stop(signal?: string): Promise<void>;
}

/** Thrown by {@link bootAlmaBridge} when `almaBridge.enabled` is false. */
export class AlmaBridgeDisabledError extends Error {
  constructor() {
    super('alma-bridge is disabled');
    this.name = 'AlmaBridgeDisabledError';
  }
}

/**
 * Boot the Alma bridge: load config, apply argv, construct the runtime with
 * `dataDir = ~/.config/alma/kairos-data`, wire the session and delivery
 * adapters, register the proactive-chat plugin and start the runtime.
 *
 * The plugin's config slice is handed over verbatim — this entry never injects
 * defaults or overrides `delivery.mode`, `decision.gate.mode`, or emotion
 * constants.
 */
export async function bootAlmaBridge(options: AlmaBootOptions = {}): Promise<AlmaBootHandle> {
  const logger = options.logger ?? consoleAlmaLogger;
  const proc = options.process ?? nodeBootProcess;
  const onWarn = options.onWarn ?? defaultConfigWarn;
  const argv = parseAlmaArgs(options.argv ?? []);
  const config =
    options.config ??
    loadConfig({
      cwd: options.cwd,
      env: options.env,
      configPath: options.configPath ?? argv.config,
      onWarn,
    });
  const { bridge, dataDir, runOnce: runOnceArg } = resolveAlmaBridgeArgs(config, argv, {
    onWarn,
  });

  if (!bridge.enabled) throw new AlmaBridgeDisabledError();

  const llm =
    options.llm ??
    new OpenAICompatibleProvider({
      baseURL: config.llm.baseURL,
      apiKey: config.llm.apiKey,
      model: config.llm.model,
      requestTimeoutMs: config.llm.requestTimeoutMs,
    });

  const runtime = new HermesRuntime({
    config: {
      ...config,
      storage: { dataDir },
      // Plugin config is self-owned: pass through untouched.
      plugins: config.plugins,
    },
    llm,
  });

  const sessionAdapter = new AlmaSessionAdapter({
    sessions: runtime.sessions,
    send: (sessionId, content, metadata) => runtime.send(sessionId, content, metadata),
    ...(options.now === undefined ? {} : { now: options.now }),
  });

  const plugin = new ProactiveChatPlugin({
    onWarn,
    deliveryHandler: createAlmaDeliveryHandler({
      pushUrl: bridge.pushUrl,
      ...(bridge.qq === '' ? {} : { qq: bridge.qq }),
      fetchImpl: options.fetchImpl ?? defaultAlmaFetch,
      writeback: (sessionId, text) => sessionAdapter.recordOutreach(sessionId, text),
    }),
    ...(options.jev === undefined ? {} : { jev: options.jev }),
  });
  runtime.register(plugin);
  await runtime.start();

  const deliveryMode: ProactiveDeliveryMode = plugin.config?.delivery.mode ?? 'self';
  if (plugin.config?.decision.gate.mode === 'jev' && options.jev === undefined && runtime.config.jev?.apiKey === '') {
    logger.warn(
      '[alma-bridge] gate.mode=jev without a Jev provider; set decision.gate.mode to "llm" or "score" locally',
    );
  }
  logger.info(
    `[alma-bridge] started (dataDir=${dataDir}, pushUrl=${bridge.pushUrl}, delivery=${deliveryMode}, runOnce=${runOnceArg})`,
  );

  let shutdown: Promise<void> | undefined;
  const stop = (signal?: string): Promise<void> => {
    if (shutdown) return shutdown;
    shutdown = (async (): Promise<void> => {
      if (signal !== undefined) logger.info(`[alma-bridge] received ${signal}, shutting down…`);
      try {
        await runtime.stop();
      } catch (error) {
        logger.error(`[alma-bridge] shutdown error: ${String(error)}`);
        proc.setExitCode(1);
      }
    })();
    return shutdown;
  };

  for (const signal of options.signals ?? []) {
    try {
      proc.onSignal(signal, () => {
        void stop(signal);
      });
    } catch {
      // Platform does not support this signal.
    }
  }

  return {
    runtime,
    plugin,
    sessionAdapter,
    config,
    bridge,
    dataDir,
    deliveryMode,
    runOnce: () => plugin.runOnce(),
    stop,
  };
}

/**
 * CLI entry point. `--run-once` boots, evaluates one tick and exits; otherwise
 * it stays resident on the plugin's heartbeat scheduler until a shutdown signal.
 */
export async function main(argv: readonly string[] = process.argv.slice(2)): Promise<void> {
  const args = parseAlmaArgs(argv);
  let handle: AlmaBootHandle | undefined;
  let keepAlive: NodeJS.Timeout | undefined;
  try {
    handle = await bootAlmaBridge({ argv, signals: [] });
    if (args.runOnce === true) {
      await handle.runOnce();
      await handle.stop();
      return;
    }
    // Scheduled plugin timers are unref'd; the daemon owns liveness explicitly.
    keepAlive = setInterval(() => {}, 2 ** 31 - 1);
  } catch (error) {
    if (error instanceof AlmaBridgeDisabledError) {
      console.error(
        '[alma-bridge] disabled: set almaBridge.enabled = true in hermes.config.json, or pass --enable',
      );
    } else if (error instanceof AlmaArgvError) {
      console.error(`[alma-bridge] ${error.message}`);
    } else {
      console.error('[alma-bridge] failed to start:', error);
    }
    if (keepAlive !== undefined) clearInterval(keepAlive);
    if (handle !== undefined) await handle.stop().catch(() => {});
    process.exitCode = 1;
    return;
  }

  // Signals were registered by bootAlmaBridge; once stop finishes, clear the
  // keep-alive timer so the process can exit cleanly.
  const stopWithKeepAlive = (signal: string): void => {
    void handle?.stop(signal).finally(() => {
      if (keepAlive !== undefined) clearInterval(keepAlive);
    });
  };
  for (const signal of ALMA_SHUTDOWN_SIGNALS) {
    process.on(signal as NodeJS.Signals, () => stopWithKeepAlive(signal));
  }
}

// Only auto-boot when executed directly, so tests can import the factory.
const invokedDirectly =
  process.argv[1] !== undefined && resolve(process.argv[1]) === fileURLToPath(import.meta.url);
if (invokedDirectly) {
  main().catch((error: unknown) => {
    console.error('[alma-bridge] failed to start:', error);
    process.exitCode = 1;
  });
}
