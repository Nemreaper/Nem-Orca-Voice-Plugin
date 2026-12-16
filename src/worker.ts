import { spawn } from 'node:child_process'
import { existsSync, readFileSync, renameSync, unlinkSync, writeFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'
import type { OrcaWorkerApi } from 'orca/worker'

type VoiceState = {
  enabled: boolean
  voice: string
  rate: string
  mute_background: boolean
  last_hash: string
}

// Bundled voice scripts ship in <plugin root>/voice. Orca imports this worker from the
// installed plugin folder, so the path resolves for any user and install location.
export const BUNDLED_VOICE_DIR = join(dirname(fileURLToPath(import.meta.url)), '..', 'voice')
const DEFAULT_STATE: VoiceState = {
  enabled: true,
  voice: 'en-US-AndrewNeural',
  rate: '-10%',
  mute_background: true,
  last_hash: ''
}

function statePath(voiceDir: string): string {
  return join(voiceDir, '.voice-state')
}

function pidPath(voiceDir: string): string {
  return join(voiceDir, '.voice-play.pid')
}

export function readVoiceState(voiceDir: string): VoiceState {
  try {
    const raw = JSON.parse(readFileSync(statePath(voiceDir), 'utf8')) as Partial<VoiceState>
    return { ...DEFAULT_STATE, ...raw }
  } catch {
    return { ...DEFAULT_STATE }
  }
}

export function writeVoiceState(voiceDir: string, state: VoiceState): void {
  const target = statePath(voiceDir)
  const tmp = `${target}.tmp`
  const payload = JSON.stringify(state, null, 2)
  try {
    writeFileSync(tmp, payload, 'utf8')
    renameSync(tmp, target)
  } catch {
    writeFileSync(target, payload, 'utf8')
  }
}

export function stopPlayback(voiceDir: string): boolean {
  const pf = pidPath(voiceDir)
  if (!existsSync(pf)) return false
  let killed = false
  try {
    const pid = Number.parseInt(readFileSync(pf, 'utf8').trim(), 10)
    if (Number.isInteger(pid) && pid > 0) {
      if (process.platform === 'win32') {
        spawn('taskkill', ['/F', '/PID', String(pid)], {
          stdio: 'ignore',
          windowsHide: true
        })
      } else {
        try {
          process.kill(pid, 'SIGKILL')
        } catch {
          // already exited
        }
      }
      killed = true
    }
  } catch {
    // ignore malformed pid
  }
  try {
    unlinkSync(pf)
  } catch {
    // ignore
  }
  return killed
}

function shortVoiceLabel(voice: string): string {
  const last = voice.split('-').pop() ?? voice
  return last.replace(/Neural$/i, '')
}

async function getVoiceDir(orca: OrcaWorkerApi): Promise<string> {
  const configured = await orca.settings.get('voiceDir')
  return typeof configured === 'string' && configured.trim() ? configured.trim() : BUNDLED_VOICE_DIR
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

async function syncFromSettings(orca: OrcaWorkerApi): Promise<VoiceState> {
  const voiceDir = await getVoiceDir(orca)
  const disk = readVoiceState(voiceDir)
  const all = await orca.settings.get()
  const next: VoiceState = {
    enabled: typeof all.enabled === 'boolean' ? all.enabled : disk.enabled,
    voice: typeof all.voice === 'string' && all.voice ? all.voice : disk.voice,
    rate: typeof all.rate === 'string' && all.rate ? all.rate : disk.rate,
    mute_background:
      typeof all.muteBackground === 'boolean' ? all.muteBackground : disk.mute_background,
    last_hash: disk.last_hash
  }
  writeVoiceState(voiceDir, next)
  if (!next.enabled) stopPlayback(voiceDir)
  await refreshStatusBar(orca, next)
  return next
}

export default async function activate(orca: OrcaWorkerApi): Promise<void> {
  let syncing = false

  // On startup, honor .voice-state on disk and keep status bar accurate.
  const voiceDir = await getVoiceDir(orca)
  const initial = readVoiceState(voiceDir)
  await refreshStatusBar(orca, initial)

  orca.settings.onDidChange(() => {
    if (syncing) return
    void syncFromSettings(orca).catch((err) => orca.log(`settings sync error: ${String(err)}`))
  })

  orca.commands.register('nem-voice.toggle', async () => {
    const dir = await getVoiceDir(orca)
    const current = readVoiceState(dir)
    const next: VoiceState = { ...current, enabled: !current.enabled }
    writeVoiceState(dir, next)
    if (!next.enabled) stopPlayback(dir)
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
    const dir = await getVoiceDir(orca)
    const stopped = stopPlayback(dir)
    return stopped ? 'Stopped voice playback.' : 'No active voice playback.'
  })

  orca.commands.register('nem-voice.test', async () => {
    const dir = await getVoiceDir(orca)
    const state = readVoiceState(dir)
    const script = join(dir, 'voice.py')
    if (!existsSync(script)) {
      return `voice.py not found at ${script}`
    }
    spawn('python', [script, 'test'], {
      detached: true,
      stdio: 'ignore',
      windowsHide: true
    }).unref()
    return `Playing test line (${state.voice} @ ${state.rate})`
  })
}
