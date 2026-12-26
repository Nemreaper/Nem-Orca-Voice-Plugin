import { spawn } from 'node:child_process'
import { randomBytes } from 'node:crypto'
import { existsSync, readFileSync } from 'node:fs'
import { mkdir, readFile, rename, unlink, writeFile } from 'node:fs/promises'
import { homedir } from 'node:os'
import { basename, dirname, isAbsolute, join, relative, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'
import type { CommandContext, Disposable, OrcaWorkerApi } from 'orca/worker'

export type VoiceState = {
  enabled: boolean
  voice: string
  rate: string
  mute_background: boolean
}

export type VoiceStateReadResult = {
  state: VoiceState
  exists: boolean
  readable: boolean
}

export type WriteVoiceStateOptions = {
  retries?: number
  retryDelayMs?: number
  renameFn?: (src: string, dst: string) => Promise<void>
}

export type SubprocessRunOptions = {
  timeoutMs?: number
  stateDir?: string
  signal?: AbortSignal
  env?: NodeJS.ProcessEnv
  maxOutputBytes?: number
}

export type SubprocessResult = {
  ok: boolean
  code: number | null
  stdout: string
  stderr: string
  timedOut?: boolean
  aborted?: boolean
  spawnErrorCode?: string
  error?: string
}

export type StopOutcomeKind =
  | 'stopped'
  | 'not_running'
  | 'indeterminate'
  | 'still_running'
  | 'kill_failed'
  | 'lock_timeout'
  | 'missing_python'
  | 'missing_script'
  | 'legacy_script'
  | 'aborted'
  | 'error'

export type StopPlaybackResult = {
  ok: boolean
  stopped: boolean
  kind: StopOutcomeKind
  message: string
  lockAcquired?: boolean
  workerStatus?: string
  playerStatus?: string
}

export type VoiceTestResult = {
  ok: boolean
  kind: 'ok' | 'missing_python' | 'missing_script' | 'aborted' | 'timeout' | 'error'
  code: number | null
  stdout: string
  stderr: string
  message: string
  error?: string
}

export type VoiceControlAdapter = {
  stop(options: {
    voiceDir: string
    stateDir: string
    signal?: AbortSignal
    timeoutMs?: number
  }): Promise<StopPlaybackResult>
  testVoice(options: {
    voiceDir: string
    stateDir: string
    signal?: AbortSignal
    timeoutMs?: number
  }): Promise<VoiceTestResult>
}

export type VoicePluginControllerOptions = {
  writeStateFn?: (stateDir: string, state: VoiceState) => Promise<void>
}

// Bundled voice scripts ship in <plugin root>/voice. Orca imports this worker from the
// installed plugin folder, so the path resolves for any user and install location.
export const PLUGIN_ROOT = resolve(dirname(fileURLToPath(import.meta.url)), '..')
export const BUNDLED_VOICE_DIR = join(PLUGIN_ROOT, 'voice')

export const DEFAULT_VOICE = 'en-US-AndrewNeural'
export const DEFAULT_RATE = '-5%'
export const RATE_RE = /^[+-]\d+%$/

// Replaced/deprecated edge-tts voice IDs mapped to active Neural equivalents.
export const VOICE_ALIASES: Record<string, string> = {
  'en-GB-RyanNeural': 'en-GB-ThomasNeural',
  'en-GB-SoniaNeural': 'en-GB-LibbyNeural'
}

const DEFAULT_STATE: VoiceState = {
  enabled: true,
  voice: DEFAULT_VOICE,
  rate: DEFAULT_RATE,
  mute_background: true
}

const DEFAULT_MAX_OUTPUT_BYTES = 64 * 1024
const RETRYABLE_RENAME_CODES = new Set(['EPERM', 'EACCES', 'EBUSY'])

export function expandHomePath(rawPath: string, home: string = homedir()): string {
  const trimmed = rawPath.trim()
  if (trimmed === '~') return home
  if (trimmed.startsWith('~/') || trimmed.startsWith('~\\')) {
    return join(home, trimmed.slice(2))
  }
  return trimmed
}

function readNemVoiceManifest(manifestPath: string): Record<string, unknown> | null {
  if (!existsSync(manifestPath)) return null
  try {
    const parsed = JSON.parse(readFileSync(manifestPath, 'utf8')) as unknown
    if (
      parsed &&
      typeof parsed === 'object' &&
      !Array.isArray(parsed) &&
      (parsed as Record<string, unknown>).id === 'nem-voice'
    ) {
      return parsed as Record<string, unknown>
    }
  } catch {
    return null
  }
  return null
}

/**
 * Match Python's is_bundled_plugin_dir identically:
 * - True if candidate itself contains a nem-voice orca-plugin.json.
 * - True if candidate is a 'voice' directory whose parent contains a nem-voice
 *   orca-plugin.json whose declared main entrypoint exists on disk.
 * - False for external folders even if their parent happens to contain an unrelated orca-plugin.json.
 */
export function isBundledPluginDir(candidate: string): boolean {
  const base = resolve(candidate)
  if (readNemVoiceManifest(join(base, 'orca-plugin.json'))) {
    return true
  }
  if (basename(base).toLowerCase() === 'voice') {
    const parent = dirname(base)
    const manifest = readNemVoiceManifest(join(parent, 'orca-plugin.json'))
    const mainRel = typeof manifest?.main === 'string' ? manifest.main.trim() : ''
    if (mainRel && existsSync(join(parent, mainRel))) {
      return true
    }
  }
  return false
}

export function resolveStateDir(
  env: NodeJS.ProcessEnv = process.env,
  platform: NodeJS.Platform = process.platform,
  home: string = homedir()
): string {
  const override = env.NEM_VOICE_STATE_DIR?.trim()
  if (override) return expandHomePath(override, home)

  if (platform === 'win32') {
    const localApp = env.LOCALAPPDATA?.trim()
    return localApp ? join(localApp, 'NemVoice') : join(home, 'AppData', 'Local', 'NemVoice')
  }

  if (platform === 'darwin') {
    return join(home, 'Library', 'Application Support', 'NemVoice')
  }

  const xdgState = env.XDG_STATE_HOME?.trim()
  return xdgState ? join(xdgState, 'NemVoice') : join(home, '.local', 'state', 'NemVoice')
}

export function isPathInside(
  candidate: string,
  parent: string,
  platform: NodeJS.Platform = process.platform
): boolean {
  let absCandidate = resolve(candidate)
  let absParent = resolve(parent)
  if (platform === 'win32') {
    absCandidate = absCandidate.toLowerCase()
    absParent = absParent.toLowerCase()
  }
  const rel = relative(absParent, absCandidate)
  return rel === '' || (!rel.startsWith('..') && !isAbsolute(rel))
}

/**
 * Resolve runtime state directory with locked precedence identical to Python:
 * 1. NEM_VOICE_STATE_DIR always wins (even over an external voiceDir), with '~' expanded.
 * 2. Explicit external voiceDir outside a Nem Voice plugin bundle stores state beside those scripts.
 * 3. Empty or bundled plugin voiceDir uses the per-user state directory so the plugin tree stays immutable.
 */
export function resolveEffectiveStateDir(
  voiceDir: string,
  env: NodeJS.ProcessEnv = process.env,
  platform: NodeJS.Platform = process.platform,
  home: string = homedir(),
  pluginRoot: string = PLUGIN_ROOT
): string {
  const override = env.NEM_VOICE_STATE_DIR?.trim()
  if (override) return expandHomePath(override, home)

  const configured = voiceDir.trim()
  if (
    configured &&
    !isPathInside(configured, pluginRoot, platform) &&
    !isBundledPluginDir(configured)
  ) {
    return resolve(configured)
  }
  return resolveStateDir(env, platform, home)
}

export function isValidRate(rate: unknown): rate is string {
  return typeof rate === 'string' && RATE_RE.test(rate.trim())
}

export function sanitizeRate(rate: unknown, fallback = DEFAULT_RATE): string {
  return isValidRate(rate) ? rate.trim() : fallback
}

export function resolveVoice(voice: unknown): string {
  if (typeof voice !== 'string') return DEFAULT_VOICE
  const trimmed = voice.trim()
  if (!trimmed) return DEFAULT_VOICE
  return VOICE_ALIASES[trimmed] ?? trimmed
}

export function shortVoiceLabel(voice: string): string {
  const resolved = resolveVoice(voice)
  const last = resolved.split('-').pop() ?? resolved
  return last.replace(/(?:Multilingual)?Neural$/i, '')
}

function statePath(stateDir: string): string {
  return join(stateDir, '.voice-state')
}

function sleepMs(ms: number): Promise<void> {
  return new Promise((resolvePromise) => setTimeout(resolvePromise, ms))
}

function mergeVoiceState(raw: unknown): VoiceState {
  const merged: VoiceState = { ...DEFAULT_STATE }
  if (raw && typeof raw === 'object') {
    const obj = raw as Record<string, unknown>
    if (typeof obj.enabled === 'boolean') merged.enabled = obj.enabled
    if (typeof obj.voice === 'string' && obj.voice.trim()) {
      merged.voice = resolveVoice(obj.voice)
    }
    if (isValidRate(obj.rate)) merged.rate = obj.rate.trim()
    if (typeof obj.mute_background === 'boolean') {
      merged.mute_background = obj.mute_background
    }
  }
  return merged
}

export async function readVoiceStateStrict(
  stateDir: string,
  retries = 4
): Promise<VoiceStateReadResult> {
  const target = statePath(stateDir)
  if (!existsSync(target)) {
    return { state: { ...DEFAULT_STATE }, exists: false, readable: true }
  }

  for (let attempt = 0; attempt < Math.max(1, retries); attempt++) {
    try {
      const parsed = JSON.parse(await readFile(target, 'utf8')) as unknown
      if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
        return { state: mergeVoiceState(parsed), exists: true, readable: true }
      }
    } catch {
      if (!existsSync(target)) {
        return { state: { ...DEFAULT_STATE }, exists: false, readable: true }
      }
    }
    if (attempt + 1 < retries) {
      await sleepMs(20)
    }
  }

  // Fail-silent on unreadable/corrupt state file: report enabled=false.
  return {
    state: { ...DEFAULT_STATE, enabled: false },
    exists: existsSync(target),
    readable: false
  }
}

export async function readVoiceState(stateDir: string): Promise<VoiceState> {
  const res = await readVoiceStateStrict(stateDir)
  return res.state
}

export async function writeVoiceState(
  stateDir: string,
  state: VoiceState,
  options?: WriteVoiceStateOptions
): Promise<void> {
  await mkdir(stateDir, { recursive: true })
  const target = statePath(stateDir)
  const sanitized: VoiceState = {
    enabled: Boolean(state.enabled),
    voice: resolveVoice(state.voice),
    rate: sanitizeRate(state.rate),
    mute_background: Boolean(state.mute_background)
  }
  const tmp = `${target}.${process.pid}.${randomBytes(6).toString('hex')}.tmp`
  const payload = `${JSON.stringify(sanitized, null, 2)}\n`
  const maxAttempts = Math.max(1, options?.retries ?? 6)
  const baseDelay = Math.max(1, options?.retryDelayMs ?? 20)
  const renameOp = options?.renameFn ?? rename

  await writeFile(tmp, payload, 'utf8')
  let lastError: unknown
  try {
    for (let attempt = 0; attempt < maxAttempts; attempt++) {
      try {
        await renameOp(tmp, target)
        return
      } catch (err: unknown) {
        lastError = err
        const code = (err as NodeJS.ErrnoException | undefined)?.code
        if (!code || !RETRYABLE_RENAME_CODES.has(code) || attempt + 1 >= maxAttempts) {
          throw err
        }
        await sleepMs(baseDelay * (attempt + 1))
      }
    }
    throw lastError
  } catch (err) {
    try {
      await unlink(tmp)
    } catch {
      // ignore temp cleanup failure
    }
    throw err
  }
}

export class SubprocessRunner {
  private readonly defaultMaxOutputBytes: number
  private readonly spawnFn: typeof spawn

  constructor(options?: { maxOutputBytes?: number; spawnFn?: typeof spawn }) {
    this.defaultMaxOutputBytes = Math.max(64, options?.maxOutputBytes ?? DEFAULT_MAX_OUTPUT_BYTES)
    this.spawnFn = options?.spawnFn ?? spawn
  }

  run(cmd: string, args: string[], options?: SubprocessRunOptions): Promise<SubprocessResult> {
    const timeoutMs = options?.timeoutMs ?? 10_000
    const maxBytes = Math.max(64, options?.maxOutputBytes ?? this.defaultMaxOutputBytes)
    const signal = options?.signal

    if (signal?.aborted) {
      return Promise.resolve({
        ok: false,
        code: null,
        stdout: '',
        stderr: '',
        aborted: true,
        error: 'Aborted'
      })
    }

    const env: NodeJS.ProcessEnv = {
      ...process.env,
      ...options?.env,
      PYTHONDONTWRITEBYTECODE: '1'
    }
    if (options?.stateDir) {
      env.NEM_VOICE_STATE_DIR = options.stateDir
    }

    return new Promise((resolvePromise) => {
      let stdout = ''
      let stderr = ''
      let stdoutBytes = 0
      let stderrBytes = 0
      let stdoutTruncated = false
      let stderrTruncated = false
      let settled = false

      const appendBounded = (
        chunk: Buffer | string,
        current: string,
        usedBytes: number,
        truncated: boolean
      ): { text: string; bytes: number; truncated: boolean } => {
        if (truncated) return { text: current, bytes: usedBytes, truncated: true }
        const buf = typeof chunk === 'string' ? Buffer.from(chunk, 'utf8') : chunk
        const remaining = maxBytes - usedBytes
        if (remaining <= 0) {
          return { text: `${current}\n...[truncated]`, bytes: maxBytes, truncated: true }
        }
        if (buf.length <= remaining) {
          return {
            text: current + buf.toString('utf8'),
            bytes: usedBytes + buf.length,
            truncated: false
          }
        }
        return {
          text: `${current}${buf.subarray(0, remaining).toString('utf8')}\n...[truncated]`,
          bytes: maxBytes,
          truncated: true
        }
      }

      let timer: ReturnType<typeof setTimeout> | undefined
      let onAbort: (() => void) | undefined

      const finish = (result: SubprocessResult): void => {
        if (settled) return
        settled = true
        if (timer !== undefined) {
          clearTimeout(timer)
        }
        if (signal && onAbort) {
          signal.removeEventListener('abort', onAbort)
        }
        resolvePromise(result)
      }

      let child: ReturnType<typeof spawn>
      try {
        child = this.spawnFn(cmd, args, {
          stdio: ['ignore', 'pipe', 'pipe'],
          shell: false,
          windowsHide: true,
          env
        })
      } catch (err: unknown) {
        const errno = (err as NodeJS.ErrnoException | undefined)?.code
        finish({
          ok: false,
          code: null,
          stdout: '',
          stderr: '',
          spawnErrorCode: errno,
          error: err instanceof Error ? err.message : String(err)
        })
        return
      }

      const killChild = (): void => {
        try {
          child.kill()
        } catch {
          // ignore
        }
      }

      onAbort = (): void => {
        killChild()
        finish({
          ok: false,
          code: null,
          stdout: stdout.trim(),
          stderr: stderr.trim(),
          aborted: true,
          error: 'Aborted'
        })
      }

      if (signal) {
        signal.addEventListener('abort', onAbort, { once: true })
      }

      timer = setTimeout(() => {
        killChild()
        finish({
          ok: false,
          code: null,
          stdout: stdout.trim(),
          stderr: stderr.trim(),
          timedOut: true,
          error: `Timed out after ${timeoutMs}ms`
        })
      }, timeoutMs)

      child.stdout?.on('data', (chunk: Buffer | string) => {
        const next = appendBounded(chunk, stdout, stdoutBytes, stdoutTruncated)
        stdout = next.text
        stdoutBytes = next.bytes
        stdoutTruncated = next.truncated
      })
      child.stderr?.on('data', (chunk: Buffer | string) => {
        const next = appendBounded(chunk, stderr, stderrBytes, stderrTruncated)
        stderr = next.text
        stderrBytes = next.bytes
        stderrTruncated = next.truncated
      })
      child.on('error', (err: NodeJS.ErrnoException) => {
        finish({
          ok: false,
          code: null,
          stdout: stdout.trim(),
          stderr: stderr.trim(),
          spawnErrorCode: err.code,
          error: err.message
        })
      })
      child.on('close', (code) => {
        finish({
          ok: code === 0,
          code,
          stdout: stdout.trim(),
          stderr: stderr.trim()
        })
      })
    })
  }
}

const DEFAULT_RUNNER = new SubprocessRunner()

function defaultPythonCommand(): string {
  return process.platform === 'win32' ? 'python' : 'python3'
}

function isMissingPythonError(res: SubprocessResult): boolean {
  if (res.spawnErrorCode === 'ENOENT') return true
  const msg = `${res.error ?? ''} ${res.stderr}`.toLowerCase()
  return (
    msg.includes('enoent') ||
    msg.includes('is not recognized as an internal or external command') ||
    msg.includes('python was not found')
  )
}

type PythonStopProcessStatus = {
  status?: string
  pid?: number | null
}

type PythonStopPayload = {
  ok: boolean
  stopped: boolean
  lock_acquired?: boolean
  error?: string | null
  message?: string
  worker?: PythonStopProcessStatus
  player?: PythonStopProcessStatus
}

function parsePythonStopProcessStatus(value: unknown): PythonStopProcessStatus | undefined | null {
  if (value === undefined) return undefined
  if (!value || typeof value !== 'object' || Array.isArray(value)) return null
  const obj = value as Record<string, unknown>
  const parsed: PythonStopProcessStatus = {}
  if (obj.status !== undefined) {
    if (typeof obj.status !== 'string') return null
    parsed.status = obj.status
  }
  if (obj.pid !== undefined) {
    if (obj.pid !== null && (typeof obj.pid !== 'number' || !Number.isInteger(obj.pid))) {
      return null
    }
    parsed.pid = obj.pid
  }
  return parsed
}

function looksLikeJsonOutput(rawStdout: string): boolean {
  const trimmed = rawStdout.trim()
  if (!trimmed) return false
  if (trimmed.startsWith('{') || trimmed.startsWith('[')) return true
  try {
    JSON.parse(trimmed)
    return true
  } catch {
    return false
  }
}

export function parsePythonStopJson(rawStdout: string): PythonStopPayload | null {
  const trimmed = rawStdout.trim()
  if (!trimmed) return null
  try {
    const parsed = JSON.parse(trimmed) as unknown
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return null
    const obj = parsed as Record<string, unknown>
    if (typeof obj.ok !== 'boolean' || typeof obj.stopped !== 'boolean') return null

    const result: PythonStopPayload = {
      ok: obj.ok,
      stopped: obj.stopped
    }

    if (obj.lock_acquired !== undefined) {
      if (typeof obj.lock_acquired !== 'boolean') return null
      result.lock_acquired = obj.lock_acquired
    }
    if (obj.error !== undefined) {
      if (obj.error !== null && typeof obj.error !== 'string') return null
      result.error = obj.error
    }
    if (obj.message !== undefined) {
      if (typeof obj.message !== 'string') return null
      result.message = obj.message
    }

    const worker = parsePythonStopProcessStatus(obj.worker)
    if (worker === null) return null
    if (worker !== undefined) result.worker = worker

    const player = parsePythonStopProcessStatus(obj.player)
    if (player === null) return null
    if (player !== undefined) result.player = player

    return result
  } catch {
    return null
  }
}

export function createPythonVoiceControlAdapter(
  runner: SubprocessRunner = DEFAULT_RUNNER,
  pythonCmd: string = defaultPythonCommand()
): VoiceControlAdapter {
  const missingPythonMsg =
    'Python 3 runtime not found on PATH. Install Python 3 and ensure "python" is available on PATH.'

  return {
    async stop({ voiceDir, stateDir, signal, timeoutMs = 10_000 }): Promise<StopPlaybackResult> {
      const script = join(voiceDir, 'voice.py')
      if (!existsSync(script)) {
        return {
          ok: false,
          stopped: false,
          kind: 'missing_script',
          message: `Voice stop failed: voice.py not found at ${script}`
        }
      }

      const res = await runner.run(pythonCmd, ['-B', script, 'stop', '--json'], {
        timeoutMs,
        stateDir,
        signal
      })

      if (res.aborted) {
        return {
          ok: false,
          stopped: false,
          kind: 'aborted',
          message: 'Voice stop cancelled.'
        }
      }

      if (isMissingPythonError(res)) {
        return {
          ok: false,
          stopped: false,
          kind: 'missing_python',
          message: missingPythonMsg
        }
      }

      const payload = parsePythonStopJson(res.stdout)
      if (!payload) {
        if (looksLikeJsonOutput(res.stdout)) {
          return {
            ok: false,
            stopped: false,
            kind: 'error',
            message: 'Voice stop failed: malformed JSON payload from voice.py.'
          }
        }
        // Older external voice.py lacking --json (returns plain text or unknown-flag usage).
        if (
          res.ok ||
          res.stdout.toLowerCase().includes('stopped') ||
          res.stdout.toLowerCase().includes('usage:') ||
          res.stderr.toLowerCase().includes('unrecognized') ||
          res.stderr.toLowerCase().includes('usage:')
        ) {
          return {
            ok: false,
            stopped: false,
            kind: 'legacy_script',
            message:
              'External voice.py does not support structured stop (--json). Update your external voice scripts folder or clear "Voice scripts folder" in settings to use the bundled scripts.'
          }
        }
        const detail =
          res.stderr || res.error || res.stdout || `python exited with code ${res.code ?? 'unknown'}`
        return {
          ok: false,
          stopped: false,
          kind: 'error',
          message: `Voice stop failed: ${detail}`
        }
      }

      const workerStatus = payload.worker?.status
      const playerStatus = payload.player?.status

      if (!payload.ok || !res.ok) {
        if (payload.error === 'lock_timeout' || payload.lock_acquired === false) {
          return {
            ok: false,
            stopped: false,
            kind: 'lock_timeout',
            lockAcquired: false,
            workerStatus,
            playerStatus,
            message:
              'Could not stop voice playback: voice lock timed out. Another voice operation may still be running; try again.'
          }
        }
        if (
          payload.error === 'kill_failed' ||
          workerStatus === 'kill_failed' ||
          playerStatus === 'kill_failed'
        ) {
          return {
            ok: false,
            stopped: false,
            kind: 'kill_failed',
            lockAcquired: payload.lock_acquired ?? true,
            workerStatus,
            playerStatus,
            message:
              payload.message ||
              'Voice stop failed: could not terminate active voice process; pidfile preserved.'
          }
        }
        if (
          payload.error === 'still_running' ||
          workerStatus === 'still_running' ||
          playerStatus === 'still_running'
        ) {
          return {
            ok: false,
            stopped: false,
            kind: 'still_running',
            lockAcquired: payload.lock_acquired ?? true,
            workerStatus,
            playerStatus,
            message:
              payload.message ||
              'Voice stop incomplete: active voice process is still running; pidfile preserved.'
          }
        }
        return {
          ok: false,
          stopped: false,
          kind: 'error',
          lockAcquired: payload.lock_acquired,
          workerStatus,
          playerStatus,
          message: payload.message || `Voice stop failed (${payload.error ?? 'unknown error'}).`
        }
      }

      if (payload.stopped) {
        return {
          ok: true,
          stopped: true,
          kind: 'stopped',
          lockAcquired: true,
          workerStatus,
          playerStatus,
          message: 'Stopped voice playback.'
        }
      }

      if (workerStatus === 'indeterminate' || playerStatus === 'indeterminate') {
        return {
          ok: true,
          stopped: false,
          kind: 'indeterminate',
          lockAcquired: true,
          workerStatus,
          playerStatus,
          message: 'Could not verify active voice process; pidfiles preserved. Try Stop again.'
        }
      }

      return {
        ok: true,
        stopped: false,
        kind: 'not_running',
        lockAcquired: true,
        workerStatus,
        playerStatus,
        message: 'No active voice playback.'
      }
    },

    async testVoice({ voiceDir, stateDir, signal, timeoutMs = 25_000 }): Promise<VoiceTestResult> {
      const script = join(voiceDir, 'voice.py')
      if (!existsSync(script)) {
        const message = `Voice test failed: voice.py not found at ${script}`
        return {
          ok: false,
          kind: 'missing_script',
          code: null,
          stdout: '',
          stderr: '',
          message
        }
      }

      const res = await runner.run(pythonCmd, ['-B', script, 'test'], {
        timeoutMs,
        stateDir,
        signal
      })

      if (res.aborted) {
        return {
          ok: false,
          kind: 'aborted',
          code: null,
          stdout: res.stdout,
          stderr: res.stderr,
          message: 'Voice test cancelled.',
          error: res.error
        }
      }

      if (isMissingPythonError(res)) {
        return {
          ok: false,
          kind: 'missing_python',
          code: null,
          stdout: res.stdout,
          stderr: res.stderr,
          message: `Voice test failed: ${missingPythonMsg}`,
          error: res.error
        }
      }

      if (res.timedOut) {
        return {
          ok: false,
          kind: 'timeout',
          code: null,
          stdout: res.stdout,
          stderr: res.stderr,
          message: `Voice test failed: ${res.error ?? `Timed out after ${timeoutMs}ms`}`,
          error: res.error
        }
      }

      if (!res.ok) {
        const detail =
          res.stderr || res.error || res.stdout || `python exited with code ${res.code ?? 'unknown'}`
        return {
          ok: false,
          kind: 'error',
          code: res.code,
          stdout: res.stdout,
          stderr: res.stderr,
          message: `Voice test failed: ${detail}`,
          error: res.error
        }
      }

      return {
        ok: true,
        kind: 'ok',
        code: res.code,
        stdout: res.stdout,
        stderr: res.stderr,
        message: 'Playing test line'
      }
    }
  }
}

export const DEFAULT_VOICE_CONTROL_ADAPTER: VoiceControlAdapter = createPythonVoiceControlAdapter()

export async function stopPlayback(
  voiceDir: string,
  stateDir: string,
  options?: { adapter?: VoiceControlAdapter; signal?: AbortSignal; timeoutMs?: number }
): Promise<StopPlaybackResult> {
  const adapter = options?.adapter ?? DEFAULT_VOICE_CONTROL_ADAPTER
  return adapter.stop({
    voiceDir,
    stateDir,
    signal: options?.signal,
    timeoutMs: options?.timeoutMs
  })
}

export async function runVoiceTest(
  script: string,
  timeoutMs = 25_000,
  stateDir?: string,
  signal?: AbortSignal
): Promise<SubprocessResult> {
  return DEFAULT_RUNNER.run(defaultPythonCommand(), ['-B', script, 'test'], {
    timeoutMs,
    stateDir,
    signal
  })
}

function resolveVoiceDirFromSettings(all: Record<string, unknown>): string {
  const configured = all.voiceDir
  return typeof configured === 'string' && configured.trim() ? configured.trim() : BUNDLED_VOICE_DIR
}

function resolveStateDirFromSettings(all: Record<string, unknown>): string {
  const configured = all.voiceDir
  return resolveEffectiveStateDir(typeof configured === 'string' ? configured.trim() : '')
}

function buildStateFromSettings(
  all: Record<string, unknown>,
  fallback: VoiceState = DEFAULT_STATE
): VoiceState {
  return {
    enabled: typeof all.enabled === 'boolean' ? all.enabled : fallback.enabled,
    voice:
      typeof all.voice === 'string' && all.voice.trim()
        ? resolveVoice(all.voice)
        : resolveVoice(fallback.voice),
    rate: isValidRate(all.rate) ? all.rate.trim() : sanitizeRate(fallback.rate),
    mute_background:
      typeof all.muteBackground === 'boolean' ? all.muteBackground : fallback.mute_background
  }
}

function hasStatusBarUpdate(orca: OrcaWorkerApi): boolean {
  const host = orca.host as { has?: (method: string) => boolean } | undefined
  if (typeof host?.has === 'function') {
    return host.has('statusBar.update')
  }
  return true
}

async function refreshStatusBar(orca: OrcaWorkerApi, state: VoiceState): Promise<void> {
  if (!hasStatusBarUpdate(orca)) return
  const label = shortVoiceLabel(state.voice)
  await orca.host.call('statusBar.update', {
    id: 'nem-voice-toggle',
    text: state.enabled ? `Voice: ${label}` : 'Voice: OFF',
    icon: state.enabled ? 'play' : 'pause',
    tone: state.enabled ? 'success' : 'neutral',
    tooltip: state.enabled
      ? `Nem Voice ON (${state.voice} @ ${state.rate}) — click or Ctrl+Alt+V to mute`
      : 'Nem Voice OFF — click or Ctrl+Alt+V to enable'
  })
}

export async function syncFromSettings(
  orca: OrcaWorkerApi,
  adapter: VoiceControlAdapter = DEFAULT_VOICE_CONTROL_ADAPTER
): Promise<VoiceState> {
  const all = (await orca.settings.get()) as Record<string, unknown>
  const voiceDir = resolveVoiceDirFromSettings(all)
  const stateDir = resolveStateDirFromSettings(all)
  const diskResult = await readVoiceStateStrict(stateDir)
  const disk = diskResult.readable ? diskResult.state : { ...DEFAULT_STATE }
  const next = buildStateFromSettings(all, disk)
  await writeVoiceState(stateDir, next)
  if (!next.enabled) {
    const stopRes = await adapter.stop({ voiceDir, stateDir })
    if (!stopRes.ok) {
      orca.log(stopRes.message)
    }
  }
  await refreshStatusBar(orca, next)
  return next
}

export class VoicePluginController {
  private readonly orca: OrcaWorkerApi
  private readonly adapter: VoiceControlAdapter
  private readonly writeState: (stateDir: string, state: VoiceState) => Promise<void>
  private readonly disposables: Disposable[] = []
  private readonly activeAborts = new Set<AbortController>()
  private queueTail: Promise<void> = Promise.resolve()
  private queuedSyncPromise: Promise<VoiceState> | null = null
  private lastState: VoiceState = { ...DEFAULT_STATE }
  private lastStateDir: string | null = null
  private lastVoiceDir: string | null = null
  private disposed = false

  constructor(
    orca: OrcaWorkerApi,
    adapter: VoiceControlAdapter = DEFAULT_VOICE_CONTROL_ADAPTER,
    options?: VoicePluginControllerOptions
  ) {
    this.orca = orca
    this.adapter = adapter
    this.writeState = options?.writeStateFn ?? ((dir, st) => writeVoiceState(dir, st))
  }

  private trackDisposable(disposable: Disposable | void): void {
    if (disposable && typeof disposable.dispose === 'function') {
      this.disposables.push(disposable)
    }
  }

  private abortAllActive(): void {
    for (const ac of [...this.activeAborts]) {
      try {
        ac.abort()
      } catch {
        // ignore abort errors
      }
    }
    this.activeAborts.clear()
  }

  private async runWithAbort<T>(
    parentSignal: AbortSignal | undefined,
    fn: (signal: AbortSignal) => Promise<T>
  ): Promise<T> {
    const ac = new AbortController()
    this.activeAborts.add(ac)

    const onParentAbort = (): void => {
      ac.abort()
    }

    if (this.disposed || parentSignal?.aborted) {
      ac.abort()
    } else if (parentSignal) {
      parentSignal.addEventListener('abort', onParentAbort, { once: true })
    }

    try {
      return await fn(ac.signal)
    } finally {
      if (parentSignal) {
        parentSignal.removeEventListener('abort', onParentAbort)
      }
      this.activeAborts.delete(ac)
    }
  }

  private enqueueExclusive<T>(fn: () => Promise<T>): Promise<T> {
    const prev = this.queueTail
    const next = prev.then(fn, fn)
    this.queueTail = next.then(
      () => undefined,
      () => undefined
    )
    return next
  }

  private async stopPreviousDirIfChanged(
    nextVoiceDir: string,
    nextStateDir: string,
    signal?: AbortSignal
  ): Promise<void> {
    const prevStateDir = this.lastStateDir
    const prevVoiceDir = this.lastVoiceDir
    if (prevStateDir && prevStateDir !== nextStateDir) {
      const res = await this.runWithAbort(signal, (activeSignal) =>
        this.adapter.stop({
          voiceDir: prevVoiceDir ?? BUNDLED_VOICE_DIR,
          stateDir: prevStateDir,
          signal: activeSignal
        })
      )
      if (!res.ok) {
        this.orca.log(res.message)
      }
    }
    this.lastStateDir = nextStateDir
    this.lastVoiceDir = nextVoiceDir
  }

  private async performSync(): Promise<VoiceState> {
    if (this.disposed) return { ...this.lastState }
    const all = (await this.orca.settings.get()) as Record<string, unknown>
    const voiceDir = resolveVoiceDirFromSettings(all)
    const stateDir = resolveStateDirFromSettings(all)

    await this.stopPreviousDirIfChanged(voiceDir, stateDir)

    const diskResult = await readVoiceStateStrict(stateDir)
    const disk = diskResult.readable ? diskResult.state : { ...DEFAULT_STATE }
    const next = buildStateFromSettings(all, disk)

    await this.writeState(stateDir, next)
    this.lastState = next
    if (!next.enabled) {
      this.abortAllActive()
      const stopRes = await this.runWithAbort(undefined, (signal) =>
        this.adapter.stop({ voiceDir, stateDir, signal })
      )
      if (!stopRes.ok) {
        this.orca.log(stopRes.message)
      }
    }
    if (!this.disposed) {
      await refreshStatusBar(this.orca, next)
    }
    return next
  }

  enqueueSync(): Promise<VoiceState> {
    if (this.disposed) {
      return Promise.resolve({ ...this.lastState })
    }
    if (this.queuedSyncPromise) {
      return this.queuedSyncPromise
    }

    const syncPromise = this.enqueueExclusive(async () => {
      if (this.queuedSyncPromise === syncPromise) {
        this.queuedSyncPromise = null
      }
      return this.performSync()
    })
    this.queuedSyncPromise = syncPromise
    return syncPromise
  }

  async flushSync(): Promise<VoiceState> {
    let prev: Promise<void> | null = null
    while (prev !== this.queueTail) {
      prev = this.queueTail
      await prev
    }
    return { ...this.lastState }
  }

  private handleToggle(context?: CommandContext): Promise<string> {
    return this.enqueueExclusive(async () => {
      const all = (await this.orca.settings.get()) as Record<string, unknown>
      const voiceDir = resolveVoiceDirFromSettings(all)
      const stateDir = resolveStateDirFromSettings(all)
      await this.stopPreviousDirIfChanged(voiceDir, stateDir, context?.signal)

      // Authoritative toggle reads host settings rather than risking stale/corrupt disk state.
      const current = buildStateFromSettings(all, DEFAULT_STATE)
      const next: VoiceState = { ...current, enabled: !current.enabled }
      await this.writeState(stateDir, next)
      this.lastState = next
      if (!next.enabled) {
        this.abortAllActive()
        const stopRes = await this.runWithAbort(context?.signal, (signal) =>
          this.adapter.stop({ voiceDir, stateDir, signal })
        )
        if (!stopRes.ok) {
          this.orca.log(stopRes.message)
        }
      }

      await this.orca.settings.set('enabled', next.enabled)

      if (!this.disposed) {
        await refreshStatusBar(this.orca, next)
        // Schedule one coalesced reconciliation pass to pick up any concurrent setting edits.
        void this.enqueueSync().catch((err) =>
          this.orca.log(`settings sync error: ${String(err)}`)
        )
      }
      return next.enabled ? `Nem Voice ON (${next.voice} @ ${next.rate})` : 'Nem Voice OFF'
    })
  }

  private async handleStop(context?: CommandContext): Promise<string> {
    const all = (await this.orca.settings.get()) as Record<string, unknown>
    const voiceDir = resolveVoiceDirFromSettings(all)
    const stateDir = resolveStateDirFromSettings(all)
    this.abortAllActive()
    const res = await this.runWithAbort(context?.signal, (signal) =>
      this.adapter.stop({ voiceDir, stateDir, signal })
    )
    if (!res.ok) {
      this.orca.log(res.message)
    }
    return res.message
  }

  private async handleTest(context?: CommandContext): Promise<string> {
    const all = (await this.orca.settings.get()) as Record<string, unknown>
    const voiceDir = resolveVoiceDirFromSettings(all)
    const stateDir = resolveStateDirFromSettings(all)
    this.lastVoiceDir = voiceDir
    this.lastStateDir = stateDir
    const state = buildStateFromSettings(all, DEFAULT_STATE)
    const result = await this.runWithAbort(context?.signal, (signal) =>
      this.adapter.testVoice({
        voiceDir,
        stateDir,
        signal,
        timeoutMs: 25_000
      })
    )
    if (result.kind === 'aborted' && !this.disposed) {
      // Stop active child playback (ffplay) with a fresh unaborted signal after test cancellation.
      const stopRes = await this.adapter.stop({
        voiceDir,
        stateDir,
        timeoutMs: 5_000
      })
      if (!stopRes.ok) {
        this.orca.log(stopRes.message)
      }
    }
    if (!result.ok) {
      this.orca.log(result.message)
      return result.message
    }
    return `Playing test line (${state.voice} @ ${state.rate})`
  }

  async activate(): Promise<void> {
    // Sync Orca settings to .voice-state on activation; log without blocking command registration.
    try {
      await this.enqueueSync()
    } catch (err) {
      this.orca.log(`initial settings sync error: ${String(err)}`)
    }

    this.trackDisposable(
      this.orca.settings.onDidChange(() => {
        if (this.disposed) return
        void this.enqueueSync().catch((err) =>
          this.orca.log(`settings sync error: ${String(err)}`)
        )
      })
    )

    this.trackDisposable(
      this.orca.commands.register('nem-voice.toggle', (_args, context) =>
        this.handleToggle(context)
      )
    )

    this.trackDisposable(
      this.orca.commands.register('nem-voice.stop', (_args, context) => this.handleStop(context))
    )

    this.trackDisposable(
      this.orca.commands.register('nem-voice.test', (_args, context) => this.handleTest(context))
    )
  }

  async dispose(): Promise<void> {
    if (this.disposed) return
    this.disposed = true
    this.queuedSyncPromise = null

    for (const d of this.disposables.splice(0, this.disposables.length)) {
      try {
        d.dispose()
      } catch {
        // ignore disposable errors during teardown
      }
    }

    this.abortAllActive()
    await this.flushSync().catch(() => undefined)

    if (this.lastStateDir) {
      try {
        const stopRes = await this.adapter.stop({
          voiceDir: this.lastVoiceDir ?? BUNDLED_VOICE_DIR,
          stateDir: this.lastStateDir,
          timeoutMs: 5_000
        })
        if (!stopRes.ok) {
          this.orca.log(stopRes.message)
        }
      } catch (err) {
        this.orca.log(`deactivate stop error: ${String(err)}`)
      }
    }
  }
}

let activeController: VoicePluginController | null = null

export default async function activate(
  orca: OrcaWorkerApi,
  adapter: VoiceControlAdapter = DEFAULT_VOICE_CONTROL_ADAPTER
): Promise<void> {
  if (activeController) {
    await activeController.dispose()
    activeController = null
  }
  const controller = new VoicePluginController(orca, adapter)
  activeController = controller
  await controller.activate()
}

export async function deactivate(): Promise<void> {
  const controller = activeController
  activeController = null
  if (controller) {
    await controller.dispose()
  }
}
