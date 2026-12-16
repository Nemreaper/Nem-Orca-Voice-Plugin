import { existsSync, mkdtempSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { basename, join } from 'node:path'
import { assert, mockHost, mountWorker, test } from 'orca/testing'
import * as main from './worker'

test('toggles voice state, updates status bar, and syncs settings to .voice-state', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'nem-voice-test-'))
  try {
    const host = mockHost({
      settings: {
        enabled: true,
        voice: 'en-US-AndrewNeural',
        rate: '-10%',
        muteBackground: true,
        voiceDir: dir
      }
    })
    const worker = await mountWorker(main, { host })

    assert.equal(worker.refusals.length, 0)
    assert.ok(host.callsOf('statusBar.update').length >= 1)

    const offMsg = await worker.command('nem-voice.toggle')
    assert.equal(offMsg, 'Nem Voice OFF')
    assert.equal(main.readVoiceState(dir).enabled, false)

    const onMsg = await worker.command('nem-voice.toggle')
    assert.equal(onMsg, 'Nem Voice ON (en-US-AndrewNeural @ -10%)')
    assert.equal(main.readVoiceState(dir).enabled, true)

    const stopMsg = await worker.command('nem-voice.stop')
    assert.equal(stopMsg, 'No active voice playback.')

    assert.equal(worker.refusals.length, 0)
    await worker.deactivate()
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})

test('defaults the voice folder to the scripts bundled with the plugin', () => {
  assert.equal(basename(main.BUNDLED_VOICE_DIR), 'voice')
  assert.ok(existsSync(join(main.BUNDLED_VOICE_DIR, 'speak_response.py')))
  assert.ok(existsSync(join(main.BUNDLED_VOICE_DIR, 'voice.py')))
})
