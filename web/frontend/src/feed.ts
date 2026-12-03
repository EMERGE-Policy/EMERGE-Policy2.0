// The tab's WebSocket (web/feed.py): every open conversation as the server sends it, kept live side by side, so
// going from one to another shows it at once and as it stands; and the transcript of the node the tab looks at.

import { useCallback, useEffect, useReducer, useRef, useState } from 'react'
import type { CatalogEntry, ConversationState, Entry, GraphMessage, Pulse, RobotView, SessionEntry } from './types'

export interface Transcript {
  order: number[]
  entries: Map<number, Entry>
}

export const emptyTranscript = (): Transcript => ({ order: [], entries: new Map() })

export function transcriptOf(sent: { order: number[]; entries: Record<string, Entry> }): Transcript {
  return { order: sent.order, entries: new Map(Object.entries(sent.entries).map(([key, entry]) => [Number(key), entry])) }
}

// One open conversation as the tab holds it. A new `epoch` is the conversation closed and opened again: it starts over.
export interface ConversationData {
  epoch: number
  conversation: ConversationState | null
  catalog: CatalogEntry[]
  graph: GraphMessage | null
  robot: RobotView | null
  main: Transcript
}

// A pulse as the page keeps it, while it is shown.
export interface LivePulse extends Pulse {
  id: number
  at: number
}

export interface FeedState {
  connected: boolean
  workspace: string
  limit: number
  // Server clock minus the tab's, in seconds: timers count from the server's timestamps.
  offset: number
  sessions: SessionEntry[]
  openCount: number
  services: Record<string, { phase: string; detail: string }>
  conversations: Record<string, ConversationData>
  // The transcript of the node looked at, with its "<session>/<run>/<node>".
  node: { key: string; transcript: Transcript } | null
  pulses: LivePulse[]
}

// The conversation on screen, and the node looked at: [session_id, run_id, node_id].
export interface Watch {
  focus: string | null
  node: [string, string, string] | null
}

type Message = Record<string, any> & { type: string }
type Action =
  | { type: 'connected'; connected: boolean }
  | { type: 'message'; message: Message }
  | { type: 'node'; key: string | null }
  | { type: 'prune'; before: number }

const initial: FeedState = {
  connected: false,
  workspace: '',
  limit: 10,
  offset: 0,
  sessions: [],
  openCount: 0,
  services: {},
  conversations: {},
  node: null,
  pulses: [],
}

let pulseId = 0

function merge(transcript: Transcript, order: number[], entries: Record<string, Entry>): Transcript {
  const next = new Map(transcript.entries)
  for (const [key, entry] of Object.entries(entries)) next.set(Number(key), entry)
  return { order, entries: next }
}

function conversationOf(state: FeedState, message: Message): ConversationData {
  const known = state.conversations[message.session_id]
  if (known && known.epoch === message.epoch) return known
  return { epoch: message.epoch, conversation: null, catalog: [], graph: null, robot: null, main: emptyTranscript() }
}

function reducer(state: FeedState, action: Action): FeedState {
  switch (action.type) {
    case 'connected':
      return { ...state, connected: action.connected }
    case 'node':
      return { ...state, node: action.key ? { key: action.key, transcript: emptyTranscript() } : null }
    case 'prune':
      return { ...state, pulses: state.pulses.filter((pulse) => pulse.at >= action.before) }
    case 'message': {
      const message = action.message
      const withConversation = (data: Partial<ConversationData>) => ({
        ...state,
        conversations: { ...state.conversations, [message.session_id]: { ...conversationOf(state, message), ...data } },
      })
      switch (message.type) {
        case 'hello':
          return { ...state, workspace: message.workspace, limit: message.limit, offset: message.server_time - Date.now() / 1000 }
        case 'sessions':
          return { ...state, sessions: message.sessions, openCount: message.open }
        case 'services':
          return { ...state, services: message.services }
        case 'conversation':
          return withConversation({ conversation: message as unknown as ConversationState })
        case 'catalog':
          return withConversation({ catalog: message.catalog })
        case 'graph':
          return withConversation({ graph: message as unknown as GraphMessage })
        case 'robot':
          return withConversation({ robot: message.robot })
        case 'transcript': {
          if (message.target === 'main') {
            const data = conversationOf(state, message)
            return withConversation({ main: merge(data.main, message.order, message.entries) })
          }
          const key = `${message.session_id}/${message.run_id}/${message.node_id}`
          if (state.node?.key !== key) return state
          return { ...state, node: { key, transcript: merge(state.node.transcript, message.order, message.entries) } }
        }
        case 'gone': {
          const conversations = { ...state.conversations }
          delete conversations[message.session_id]
          return { ...state, conversations }
        }
        case 'pulse':
          return { ...state, pulses: [...state.pulses, { ...(message as unknown as Pulse), id: ++pulseId, at: performance.now() }] }
      }
      return state
    }
  }
}

export function useFeed(onAlert: (pulse: Pulse) => void) {
  const [state, dispatch] = useReducer(reducer, initial)
  const socket = useRef<WebSocket | null>(null)
  const watching = useRef<Watch>({ focus: null, node: null })
  const alert = useRef(onAlert)
  alert.current = onAlert

  useEffect(() => {
    let closed = false
    let retry = 500
    let timer: number | undefined
    const connect = () => {
      const scheme = location.protocol === 'https:' ? 'wss' : 'ws'
      const ws = new WebSocket(`${scheme}://${location.host}/api/ws`)
      socket.current = ws
      ws.onopen = () => {
        retry = 500
        dispatch({ type: 'connected', connected: true })
        ws.send(JSON.stringify(watching.current))
      }
      ws.onmessage = (event) => {
        const message = JSON.parse(event.data)
        if (message.type === 'pulse' && message.alert) {
          alert.current(message)
          return
        }
        dispatch({ type: 'message', message })
      }
      ws.onclose = () => {
        dispatch({ type: 'connected', connected: false })
        if (closed) return
        timer = window.setTimeout(connect, retry)
        retry = Math.min(retry * 2, 5000)
      }
    }
    connect()
    const pruning = window.setInterval(() => dispatch({ type: 'prune', before: performance.now() - 2500 }), 1000)
    return () => {
      closed = true
      window.clearTimeout(timer)
      window.clearInterval(pruning)
      socket.current?.close()
    }
  }, [])

  // Look at another conversation, or another node: what the tab has of the others stays as it is.
  const watch = useCallback((focus: string | null, node: [string, string, string] | null) => {
    const previous = watching.current
    const key = node ? node.join('/') : null
    if (previous.focus === focus && (previous.node ? previous.node.join('/') : null) === key) return
    if ((previous.node ? previous.node.join('/') : null) !== key) dispatch({ type: 'node', key })
    watching.current = { focus, node }
    const ws = socket.current
    if (ws && ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify(watching.current))
  }, [])

  return { state, watch }
}

// The server's clock now, in seconds, read again every `interval` milliseconds while `active`.
export function useNow(offset: number, interval = 500, active = true): number {
  const [now, setNow] = useState(() => Date.now() / 1000 + offset)
  useEffect(() => {
    if (!active) return
    setNow(Date.now() / 1000 + offset)
    const timer = window.setInterval(() => setNow(Date.now() / 1000 + offset), interval)
    return () => window.clearInterval(timer)
  }, [offset, interval, active])
  return now
}
