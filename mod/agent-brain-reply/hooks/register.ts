// Delivers replies typed in Agent Brain's page into this session.
//
// The server (replies.py) and this module share one folder, <Claude config>/agent-brain-replies:
//   enabled               kept fresh by a server running with --replies; otherwise nothing happens here
//   listening/<session>   written here, so the page offers a reply box only where it can be delivered
//   inbox/<session>/*.json  one reply each: {"text": ..., "at": ms}
//
// A reply is submitted under this plugin's name, never as the person's own typed words, and the engine
// is not told it carries their consent.
import type { Register } from 'claude-code'

const EVERY = 1500 // ms between looks at the inbox
const BEAT = 5000 // ms between "I am listening" writes
const STALE = 5 * 60 * 1000 // a reply older than this is dropped, not delivered late
const MAX = 2000 // characters
const SERVER = 15 * 1000 // how fresh the server's "replies are on" has to be

export const register: Register = on => {
  let isBusy = false
  let isLooking = false
  let beatAt = 0
  let beatFor = ''
  let timer: { cancel: () => void } | undefined

  on('turn.start', ($, e, next) => {
    if (e.agentId === undefined) isBusy = true
    return next(e)
  })
  on('turn.complete', ($, e, next) => {
    if (e.agentId === undefined) isBusy = false
    return next(e)
  })

  on('session.start', async ($, e, next) => {
    const started = await next(e)
    const home = (await $.env.get('HOME')) ?? (await $.env.get('USERPROFILE'))
    const config = (await $.env.get('CLAUDE_CONFIG_DIR')) ?? `${home}/.claude`
    const root = `${config}/agent-brain-replies`

    const look = async () => {
      if (!(await $.fs.exists(`${root}/enabled`))) return
      const now = await $.clock.now()
      if (now - (await $.fs.stat(`${root}/enabled`)).mtimeMs > SERVER) return
      const id = await $.session.id()

      if (id !== beatFor || now - beatAt >= BEAT) {
        await $.fs.write(`${root}/listening/${id}`, String(now))
        beatFor = id
        beatAt = now
      }

      const inbox = `${root}/inbox/${id}`
      if (!(await $.fs.exists(inbox))) return
      const names = (await $.fs.list(inbox)).map(f => f.name).filter(n => n.endsWith('.json'))

      for (const name of names.sort()) {
        let reply: { text?: unknown; at?: unknown }
        try {
          reply = JSON.parse(await $.fs.read(`${inbox}/${name}`))
          await $.fs.remove(`${inbox}/${name}`) // first, so that it is delivered at most once
        } catch {
          continue
        }
        // "<" before a letter, "/" or "!" is parted, so that a reply cannot pose as the engine's own tags
        const text = typeof reply.text === 'string'
          ? reply.text.trim().slice(0, MAX).replace(/<(?=[A-Za-z\/!])/g, '< ')
          : ''
        const age = typeof reply.at === 'number' ? now - reply.at : NaN
        if (text === '' || !(age > -60 * 1000 && age <= STALE)) continue

        const framed = `Sent through Agent Brain's reply box: ${text}`
        void $.prompt.submit(isBusy ? { text: framed, wait: false } : { text: framed })
      }
    }

    timer?.cancel()
    timer = $.clock.every(EVERY, async () => {
      if (isLooking) return
      isLooking = true
      try {
        await look()
      } finally {
        isLooking = false
      }
    })

    return started
  })
}
