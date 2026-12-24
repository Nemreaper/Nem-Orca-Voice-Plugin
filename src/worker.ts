import { spawn } from 'node:child_process'
import { randomBytes } from 'node:crypto'
import {
  closeSync,
  existsSync,
  mkdirSync,
  openSync,
  readFileSync,
  renameSync,
  statSync,
  unlinkSync,
  writeFileSync,
  writeSync
} from 'node:fs'
import { homedir } from 'node:os'
import { dirname, isAbsolute, join, relative, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'
import type { OrcaWorkerApi } from 'orca/worker'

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

export type PidRecord = {
  pid: number
  created_at: string
  image: string
  token: string
}

export type ProcessInfo = {
  pid: number
  created_at: string
  image: string
}

export type ProcessQueryStatus =
  | { status: 'alive'; info: ProcessInfo }
  | { status: 'not_found' }
  | { status: 'indeterminate'; reason: string }

export type StopPlaybackDeps = {
  getProcessInfo?: (pid: number) => Promise<ProcessInfo | null>
  queryProcessStatus?: (pid: number) => Promise<ProcessQueryStatus>
  killProcess?: (pid: number) => Promise<boolean>
  waitForExit?: (
    pid: number,
    expectedCreatedAt: string,
    queryStatus: (pid: number) => Promise<ProcessQueryStatus>
  ) => Promise<boolean>
}

// Bundled voice scripts ship in <plugin root>/voice. Orca imports this worker from the
// installed plugin folder, so the path resolves for any user and install location.
export const PLUGIN_ROOT = resolve(dirname(fileURLToPath(import.meta.url)), '..')
export const BUNDLED_VOICE_DIR = join(PLUGIN_ROOT, 'voice')

export const DEFAULT_VOICE = 'en-US-AndrewNeural'
export const DEFAULT_RATE = '-10%'
export const RATE_RE = /^[+-]\d+%$/

// Replaced/deprecated edge-tts voice IDs mapped to active Neural equivalents.
export const VOICE_ALIASES: Record<string, string> = {
  'en-GB-RyanNeural': 'en-GB-ThomasNeural',
  'en-GB-SoniaNeural': 'en-GB-LibbyNeural'
}

export const WORKER_ALLOWED_IMAGES = new Set(['python', 'pythonw', 'python3', 'py'])
export const PLAYER_ALLOWED_IMAGES = new Set(['ffplay'])

const LOCK_TIMEOUT_MS = 3_000
const LOCK_STALE_MS = 10_000
const KILL_WAIT_TIMEOUT_MS = 2_000

const DEFAULT_STATE: VoiceState = {
  enabled: true,
  voice: DEFAULT_VOICE,
  rate: DEFAULT_RATE,
  mute_background: true
}

export function resolveStateDir(
  env: NodeJS.ProcessEnv = process.env,
  platform: NodeJS.Platform = process.platform,
  home: string = homedir()
): string {
  const override = env.NEM_VOICE_STATE_DIR?.trim()
  if (override) return override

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
 * Resolve where runtime state, pidfiles, and lockfile live:
 * - If voiceDir is explicitly configured OUTSIDE the plugin root (e.g. a Hub or
 *   standalone scripts folder), keep state beside those external scripts so
 *   existing Stop hooks remain compatible.
 * - If voiceDir is empty or points inside the plugin root (bundled install),
 *   redirect state to the per-user state directory (%LOCALAPPDATA%/NemVoice) so
 *   the plugin tree is never mutated.
 */
export function resolveEffectiveStateDir(
  voiceDir: string,
  env: NodeJS.ProcessEnv = process.env,
  platform: NodeJS.Platform = process.platform,
  home: string = homedir(),
  pluginRoot: string = PLUGIN_ROOT
): string {
  const configured = voiceDir.trim()
  if (configured && !isPathInside(configured, pluginRoot, platform)) {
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

export function normalizeImageName(name: string): string {
  const trimmed = name.trim()
  if (!trimmed) return ''
  const base = trimmed.replace(/\\/g, '/').split('/').pop()?.toLowerCase() ?? ''
  return base.endsWith('.exe') ? base.slice(0, -4) : base
}

function statePath(stateDir: string): string {
  return join(stateDir, '.voice-state')
}

function pidPath(stateDir: string): string {
  return join(stateDir, '.voice-play.pid')
}

function workerPidPath(stateDir: string): string {
  return join(stateDir, '.voice-worker.pid')
}

function lockPath(stateDir: string): string {
  return join(stateDir, '.voice.lock')
}

function sleepMs(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms))
}

function sleepSync(ms: number): void {
  const end = Date.now() + ms
  while (Date.now() < end) {
    // brief spin for transient Windows replace races
  }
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

export function readVoiceStateStrict(stateDir: string, retries = 4): VoiceStateReadResult {
  const target = statePath(stateDir)
  if (!existsSync(target)) {
    return { state: { ...DEFAULT_STATE }, exists: false, readable: true }
  }

  for (let attempt = 0; attempt < Math.max(1, retries); attempt++) {
    try {
      const parsed = JSON.parse(readFileSync(target, 'utf8')) as unknown
      if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
        return { state: mergeVoiceState(parsed), exists: true, readable: true }
      }
    } catch {
      if (!existsSync(target)) {
        return { state: { ...DEFAULT_STATE }, exists: false, readable: true }
      }
    }
    if (attempt + 1 < retries) {
      sleepSync(20)
    }
  }

  // Fail-silent on unreadable/corrupt state file: report enabled=false.
  return {
    state: { ...DEFAULT_STATE, enabled: false },
    exists: existsSync(target),
    readable: false
  }
}

export function readVoiceState(stateDir: string): VoiceState {
  return readVoiceStateStrict(stateDir).state
}

export function writeVoiceState(stateDir: string, state: VoiceState): void {
  mkdirSync(stateDir, { recursive: true })
  const target = statePath(stateDir)
  const sanitized: VoiceState = {
    enabled: Boolean(state.enabled),
    voice: resolveVoice(state.voice),
    rate: sanitizeRate(state.rate),
    mute_background: Boolean(state.mute_background)
  }
  const tmp = `${target}.${process.pid}.${randomBytes(6).toString('hex')}.tmp`
  const payload = `${JSON.stringify(sanitized, null, 2)}\n`
  try {
    writeFileSync(tmp, payload, 'utf8')
    renameSync(tmp, target)
  } catch {
    try {
      unlinkSync(tmp)
    } catch {
      // ignore cleanup error
    }
    writeFileSync(target, payload, 'utf8')
  }
}

export async function withVoiceLock<T>(
  stateDir: string,
  fn: () => Promise<T>,
  timeoutMs = LOCK_TIMEOUT_MS,
  staleMs = LOCK_STALE_MS
): Promise<T> {
  mkdirSync(stateDir, { recursive: true })
  const lf = lockPath(stateDir)
  const owner = `${process.pid}-${randomBytes(6).toString('hex')}`
  let acquired = false
  const deadline = Date.now() + Math.max(50, timeoutMs)

  while (true) {
    try {
      const fd = openSync(lf, 'wx')
      try {
        const payload = JSON.stringify({
          pid: process.pid,
          owner,
          created_at_ms: Date.now()
        })
        writeSync(fd, payload, undefined, 'utf8')
      } finally {
        closeSync(fd)
      }
      acquired = true
      break
    } catch (err: unknown) {
      const code = (err as NodeJS.ErrnoException | undefined)?.code
      if (code === 'EEXIST') {
        let isStale = false
        try {
          const st = statSync(lf)
          if (Date.now() - st.mtimeMs >= staleMs) {
            isStale = true
          }
        } catch {
          // lock disappeared
          continue
        }
        if (isStale) {
          try {
            unlinkSync(lf)
          } catch {
            // another process beat us to it
          }
          continue
        }
        if (Date.now() >= deadline) {
          break
        }
        await sleepMs(25)
      } else {
        break
      }
    }
  }

  try {
    return await fn()
  } finally {
    if (acquired) {
      try {
        const raw = JSON.parse(readFileSync(lf, 'utf8')) as { owner?: string }
        if (raw?.owner === owner) {
          unlinkSync(lf)
        }
      } catch {
        try {
          unlinkSync(lf)
        } catch {
          // ignore
        }
      }
    }
  }
}

export function parsePidRecord(rawText: string): PidRecord | null {
  const trimmed = rawText.trim()
  if (!trimmed) return null
  try {
    const parsed = JSON.parse(trimmed) as unknown
    if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
      const obj = parsed as Record<string, unknown>
      const pid = typeof obj.pid === 'number' ? obj.pid : Number.NaN
      if (Number.isInteger(pid) && pid > 0) {
        return {
          pid,
          created_at: typeof obj.created_at === 'string' ? obj.created_at : String(obj.created_at ?? ''),
          image: typeof obj.image === 'string' ? normalizeImageName(obj.image) : '',
          token: typeof obj.token === 'string' ? obj.token : ''
        }
      }
    }
    if (typeof parsed === 'number' && Number.isInteger(parsed) && parsed > 0) {
      return { pid: parsed, created_at: '', image: '', token: '' }
    }
  } catch {
    // fallback to plain integer
  }
  const pid = Number.parseInt(trimmed, 10)
  if (Number.isInteger(pid) && pid > 0 && String(pid) === trimmed) {
    return { pid, created_at: '', image: '', token: '' }
  }
  return null
}

export function verifyProcessIdentity(
  record: PidRecord,
  liveInfo: ProcessInfo | null,
  allowedImages: Set<string>
): boolean {
  if (!liveInfo) return false
  const liveImage = normalizeImageName(liveInfo.image)
  if (!liveImage || !allowedImages.has(liveImage)) return false
  const expectedImage = normalizeImageName(record.image)
  if (expectedImage && liveImage !== expectedImage) return false
  if (record.created_at) {
    if (!liveInfo.created_at || liveInfo.created_at !== record.created_at) return false
  }
  return true
}

function runCommandCapture(
  cmd: string,
  args: string[],
  timeoutMs = 3_000
): Promise<{
  ok: boolean
  code: number | null
  stdout: string
  stderr: string
  timedOut?: boolean
  error?: string
}> {
  return new Promise((resolvePromise) => {
    let stdout = ''
    let stderr = ''
    let settled = false
    const finish = (res: {
      ok: boolean
      code: number | null
      stdout: string
      stderr: string
      timedOut?: boolean
      error?: string
    }): void => {
      if (settled) return
      settled = true
      clearTimeout(timer)
      resolvePromise(res)
    }

    let child
    try {
      child = spawn(cmd, args, {
        stdio: ['ignore', 'pipe', 'pipe'],
        windowsHide: true
      })
    } catch (err: unknown) {
      finish({
        ok: false,
        code: null,
        stdout: '',
        stderr: '',
        error: err instanceof Error ? err.message : String(err)
      })
      return
    }

    const timer = setTimeout(() => {
      try {
        child.kill()
      } catch {
        // ignore
      }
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
      stdout += chunk.toString()
    })
    child.stderr?.on('data', (chunk: Buffer | string) => {
      stderr += chunk.toString()
    })
    child.on('error', (err) => {
      finish({
        ok: false,
        code: null,
        stdout: stdout.trim(),
        stderr: stderr.trim(),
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

export async function queryProcessStatus(
  pid: number,
  timeoutMs = 3_000
): Promise<ProcessQueryStatus> {
  if (!Number.isInteger(pid) || pid <= 0) return { status: 'not_found' }
  if (process.platform === 'win32') {
    const psCmd =
      `try { $p=[System.Diagnostics.Process]::GetProcessById(${pid});` +
      `"ALIVE|$($p.StartTime.ToFileTimeUtc())|$($p.ProcessName)" } ` +
      `catch [System.ArgumentException] { "NOT_FOUND" } ` +
      `catch { "ERROR|$($_.Exception.Message)" }`
    const res = await runCommandCapture(
      'powershell.exe',
      ['-NoProfile', '-NonInteractive', '-Command', psCmd],
      timeoutMs
    )
    if (res.timedOut) {
      return { status: 'indeterminate', reason: res.error ?? `Timed out after ${timeoutMs}ms` }
    }
    if (!res.ok || !res.stdout) {
      return { status: 'indeterminate', reason: res.error || res.stderr || 'powershell query failed' }
    }
    const line = res.stdout.split(/\r?\n/).pop()?.trim() ?? ''
    if (line === 'NOT_FOUND') return { status: 'not_found' }
    if (line.startsWith('ALIVE|')) {
      const rest = line.slice('ALIVE|'.length)
      const sep = rest.indexOf('|')
      if (sep <= 0) return { status: 'indeterminate', reason: 'malformed process info' }
      const createdAt = rest.slice(0, sep).trim()
      const image = normalizeImageName(rest.slice(sep + 1))
      if (!createdAt || !image) return { status: 'indeterminate', reason: 'incomplete process info' }
      return { status: 'alive', info: { pid, created_at: createdAt, image } }
    }
    return { status: 'indeterminate', reason: line || 'unknown powershell query output' }
  }

  const res = await runCommandCapture('ps', ['-p', String(pid), '-o', 'lstart=,comm='], timeoutMs)
  if (res.timedOut) {
    return { status: 'indeterminate', reason: res.error ?? `Timed out after ${timeoutMs}ms` }
  }
  if (res.error) {
    return { status: 'indeterminate', reason: res.error }
  }
  if (!res.ok || !res.stdout) {
    try {
      process.kill(pid, 0)
      return { status: 'indeterminate', reason: 'process exists but ps failed' }
    } catch (err: unknown) {
      const code = (err as NodeJS.ErrnoException | undefined)?.code
      if (code === 'ESRCH') return { status: 'not_found' }
      return { status: 'indeterminate', reason: code ?? 'signal check failed' }
    }
  }
  const parts = res.stdout.trim().split(/\s+/)
  if (parts.length < 6) return { status: 'indeterminate', reason: 'malformed ps output' }
  return {
    status: 'alive',
    info: {
      pid,
      created_at: parts.slice(0, 5).join(' '),
      image: normalizeImageName(parts.slice(5).join(' '))
    }
  }
}

export async function getProcessInfo(pid: number): Promise<ProcessInfo | null> {
  const result = await queryProcessStatus(pid)
  return result.status === 'alive' ? result.info : null
}

export async function killProcessById(pid: number): Promise<boolean> {
  if (!Number.isInteger(pid) || pid <= 0) return false
  if (process.platform === 'win32') {
    const res = await runCommandCapture('taskkill', ['/F', '/PID', String(pid)], 5_000)
    return res.ok
  }
  try {
    process.kill(pid, 'SIGKILL')
    return true
  } catch {
    return false
  }
}

async function defaultWaitForExit(
  pid: number,
  expectedCreatedAt: string,
  queryStatus: (pid: number) => Promise<ProcessQueryStatus>
): Promise<boolean> {
  const deadline = Date.now() + KILL_WAIT_TIMEOUT_MS
  while (Date.now() < deadline) {
    const res = await queryStatus(pid)
    if (res.status === 'not_found') return true
    if (res.status === 'alive' && expectedCreatedAt && res.info.created_at !== expectedCreatedAt) {
      return true
    }
    await sleepMs(30)
  }
  const finalStatus = await queryStatus(pid)
  return finalStatus.status === 'not_found'
}

type ResolvedStopDeps = {
  queryProcessStatus: (pid: number) => Promise<ProcessQueryStatus>
  killProcess: (pid: number) => Promise<boolean>
  waitForExit: (
    pid: number,
    expectedCreatedAt: string,
    queryStatus: (pid: number) => Promise<ProcessQueryStatus>
  ) => Promise<boolean>
}

async function stopPidFile(
  pf: string,
  allowedImages: Set<string>,
  deps: ResolvedStopDeps
): Promise<boolean> {
  if (!existsSync(pf)) return false
  let record: PidRecord | null = null
  try {
    record = parsePidRecord(readFileSync(pf, 'utf8'))
  } catch {
    record = null
  }

  if (!record) {
    try {
      unlinkSync(pf)
    } catch {
      // ignore
    }
    return false
  }

  const query = await deps.queryProcessStatus(record.pid)
  if (query.status === 'not_found') {
    try {
      unlinkSync(pf)
    } catch {
      // ignore
    }
    return false
  }

  if (query.status === 'indeterminate') {
    // Process verification timed out or failed: do NOT kill blindly and do NOT
    // delete the pidfile so playback remains stoppable on retry.
    return false
  }

  if (!verifyProcessIdentity(record, query.info, allowedImages)) {
    // PID was reused by a different process; never kill blindly.
    try {
      unlinkSync(pf)
    } catch {
      // ignore
    }
    return false
  }

  const killed = await deps.killProcess(record.pid)
  if (!killed) {
    return false
  }

  const exited = await deps.waitForExit(record.pid, query.info.created_at, deps.queryProcessStatus)
  if (exited) {
    try {
      unlinkSync(pf)
    } catch {
      // ignore
    }
  }
  return killed
}

export async function stopPlayback(
  stateDir: string,
  deps?: StopPlaybackDeps
): Promise<boolean> {
  const resolvedQuery: (pid: number) => Promise<ProcessQueryStatus> =
    deps?.queryProcessStatus ??
    (deps?.getProcessInfo
      ? async (pid: number) => {
          const info = await deps.getProcessInfo!(pid)
          return info ? { status: 'alive', info } : { status: 'not_found' }
        }
      : queryProcessStatus)

  const resolvedDeps: ResolvedStopDeps = {
    queryProcessStatus: resolvedQuery,
    killProcess: deps?.killProcess ?? killProcessById,
    waitForExit: deps?.waitForExit ?? defaultWaitForExit
  }

  return withVoiceLock(stateDir, async () => {
    // Stop prefetch worker first so it cannot spawn another ffplay group mid-stop.
    const stoppedWorker = await stopPidFile(
      workerPidPath(stateDir),
      WORKER_ALLOWED_IMAGES,
      resolvedDeps
    )
    const stoppedPlayer = await stopPidFile(
      pidPath(stateDir),
      PLAYER_ALLOWED_IMAGES,
      resolvedDeps
    )
    return stoppedWorker || stoppedPlayer
  })
}

export function shortVoiceLabel(voice: string): string {
  const resolved = resolveVoice(voice)
  const last = resolved.split('-').pop() ?? resolved
  return last.replace(/(?:Multilingual)?Neural$/i, '')
}

type VoiceTestResult = {
  ok: boolean
  code: number | null
  stdout: string
  stderr: string
  error?: string
}

export function runVoiceTest(
  script: string,
  timeoutMs = 25_000,
  stateDir?: string
): Promise<VoiceTestResult> {
  return new Promise((resolve) => {
    let stdout = ''
    let stderr = ''
    let settled = false

    const pythonCmd = process.platform === 'win32' ? 'python' : 'python3'
    const env: NodeJS.ProcessEnv = {
      ...process.env,
      PYTHONDONTWRITEBYTECODE: '1'
    }
    if (stateDir) {
      env.NEM_VOICE_STATE_DIR = stateDir
    }

    const finish = (result: VoiceTestResult): void => {
      if (settled) return
      settled = true
      clearTimeout(timer)
      resolve(result)
    }

    let child
    try {
      child = spawn(pythonCmd, ['-B', script, 'test'], {
        stdio: ['ignore', 'pipe', 'pipe'],
        windowsHide: true,
        env
      })
    } catch (err: unknown) {
      finish({
        ok: false,
        code: null,
        stdout: '',
        stderr: '',
        error: err instanceof Error ? err.message : String(err)
      })
      return
    }

    const timer = setTimeout(() => {
      try {
        child.kill()
      } catch {
        // ignore
      }
      finish({
        ok: false,
        code: null,
        stdout: stdout.trim(),
        stderr: stderr.trim(),
        error: `Timed out after ${timeoutMs}ms`
      })
    }, timeoutMs)

    child.stdout?.on('data', (chunk: Buffer | string) => {
      stdout += chunk.toString()
    })
    child.stderr?.on('data', (chunk: Buffer | string) => {
      stderr += chunk.toString()
    })
    child.on('error', (err) => {
      finish({
        ok: false,
        code: null,
        stdout: stdout.trim(),
        stderr: stderr.trim(),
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

async function getVoiceDir(orca: OrcaWorkerApi): Promise<string> {
  const configured = await orca.settings.get('voiceDir')
  return typeof configured === 'string' && configured.trim() ? configured.trim() : BUNDLED_VOICE_DIR
}

async function getStateDir(orca: OrcaWorkerApi): Promise<string> {
  const configured = await orca.settings.get('voiceDir')
  return resolveEffectiveStateDir(typeof configured === 'string' ? configured.trim() : '')
}

async function refreshStatusBar(orca: OrcaWorkerApi, state: VoiceState): Promise<void> {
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

export async function syncFromSettings(orca: OrcaWorkerApi): Promise<VoiceState> {
  const stateDir = await getStateDir(orca)
  const diskResult = readVoiceStateStrict(stateDir)
  const disk = diskResult.readable ? diskResult.state : { ...DEFAULT_STATE }
  const all = await orca.settings.get()
  const next: VoiceState = {
    enabled: typeof all.enabled === 'boolean' ? all.enabled : disk.enabled,
    voice: typeof all.voice === 'string' && all.voice.trim() ? resolveVoice(all.voice) : disk.voice,
    rate: isValidRate(all.rate) ? all.rate.trim() : sanitizeRate(disk.rate),
    mute_background:
      typeof all.muteBackground === 'boolean' ? all.muteBackground : disk.mute_background
  }
  writeVoiceState(stateDir, next)
  if (!next.enabled) await stopPlayback(stateDir)
  await refreshStatusBar(orca, next)
  return next
}

export default async function activate(orca: OrcaWorkerApi): Promise<void> {
  let syncing = false

  // P1-7: Sync Orca settings to .voice-state immediately on activation.
  await syncFromSettings(orca)

  orca.settings.onDidChange(() => {
    if (syncing) return
    void syncFromSettings(orca).catch((err) => orca.log(`settings sync error: ${String(err)}`))
  })

  orca.commands.register('nem-voice.toggle', async () => {
    const stateDir = await getStateDir(orca)
    const current = readVoiceState(stateDir)
    const next: VoiceState = { ...current, enabled: !current.enabled }
    writeVoiceState(stateDir, next)
    if (!next.enabled) await stopPlayback(stateDir)
    syncing = true
    try {
      await orca.settings.set('enabled', next.enabled)
    } finally {
      syncing = false
    }
    await refreshStatusBar(orca, next)
    return next.enabled
      ? `Nem Voice ON (${next.voice} @ ${next.rate})`
      : 'Nem Voice OFF'
  })

  orca.commands.register('nem-voice.stop', async () => {
    const stateDir = await getStateDir(orca)
    const stopped = await stopPlayback(stateDir)
    return stopped ? 'Stopped voice playback.' : 'No active voice playback.'
  })

  orca.commands.register('nem-voice.test', async () => {
    const voiceDir = await getVoiceDir(orca)
    const stateDir = await getStateDir(orca)
    const state = readVoiceState(stateDir)
    const script = join(voiceDir, 'voice.py')
    if (!existsSync(script)) {
      const msg = `Voice test failed: voice.py not found at ${script}`
      orca.log(msg)
      return msg
    }
    const result = await runVoiceTest(script, 25_000, stateDir)
    if (!result.ok) {
      const detail =
        result.stderr ||
        result.error ||
        result.stdout ||
        `python exited with code ${result.code ?? 'unknown'}`
      const msg = `Voice test failed: ${detail}`
      orca.log(msg)
      return msg
    }
    return `Playing test line (${state.voice} @ ${state.rate})`
  })
}
