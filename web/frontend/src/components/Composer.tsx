// The composer of the 1.0 workspace, under both panels: how the work stands above it, the calls waiting for approval,
// the message box (Enter sends, Shift+Enter breaks the line, @ names a node), the permissions where 1.0 chose the
// model, and what the main agent has spent below.

import { forwardRef, useEffect, useImperativeHandle, useMemo, useRef, useState } from 'react'
import { ArrowUp, LoaderCircle, ShieldQuestion, Square } from 'lucide-react'
import { useNow } from '../feed'
import { duration } from '../format'
import type { Approval, GraphMessage, Usage } from '../types'
import { Mark } from './graph/NodeCard'

export interface ComposerHandle {
  mention: (nodeId: string) => void
  focus: () => void
}

interface Props {
  sessionId: string
  // Open: messages can be sent. A closed conversation is shown, not talked to.
  open: boolean
  working: boolean
  turnStartedAt: number | null
  permission: 'ask' | 'full'
  approvals: Record<string, Approval>
  graph: GraphMessage | null
  usage: Usage | null
  model: string
  offset: number
  onSend: (text: string) => Promise<boolean>
  onInterrupt: () => void
  onPermissions: (mode: 'ask' | 'full') => void
  onDecide: (callId: string, decision: 'once' | 'always' | 'deny') => void
  // A closed conversation can be opened from here, unless its folder was renamed.
  canOpen: boolean
  onOpen: () => void
}

const DRAFTS = 'emerge.web.drafts.v2'

function drafts(): Record<string, string> {
  try {
    return JSON.parse(localStorage.getItem(DRAFTS) ?? '{}')
  } catch {
    return {}
  }
}

function keep(sessionId: string, text: string) {
  try {
    const all = drafts()
    if (text) all[sessionId] = text
    else delete all[sessionId]
    localStorage.setItem(DRAFTS, JSON.stringify(all))
  } catch {
    // Browser storage unavailable: the draft lasts as long as the tab.
  }
}

const Composer = forwardRef<ComposerHandle, Props>(function Composer(props, ref) {
  const { sessionId, open, working, turnStartedAt, permission, approvals, graph, usage, model, offset } = props
  const [text, setText] = useState(() => drafts()[sessionId] ?? '')
  const [sending, setSending] = useState(false)
  // The @ being typed: where it starts and what follows it so far.
  const [mention, setMention] = useState<{ start: number; query: string } | null>(null)
  const [choice, setChoice] = useState(0)
  const area = useRef<HTMLTextAreaElement>(null)
  const now = useNow(offset, 500, working)

  useEffect(() => {
    setText(drafts()[sessionId] ?? '')
    setMention(null)
  }, [sessionId])

  const nodes = useMemo(
    () =>
      Object.entries(graph?.values?.graph.nodes ?? {}).map(([id, spec]) => ({
        id,
        state: graph?.values?.nodes[id]?.state ?? 'pending',
        description: spec.description ?? '',
      })),
    [graph?.values],
  )
  const matches = useMemo(() => {
    if (!mention) return []
    const query = mention.query.toLowerCase()
    return nodes.filter((node) => node.id.toLowerCase().includes(query) || node.description.toLowerCase().includes(query)).slice(0, 8)
  }, [mention, nodes])

  const insert = (nodeId: string, at?: { start: number; end: number }) => {
    const element = area.current
    const caret = element?.selectionStart ?? text.length
    const start = at?.start ?? caret
    const before = text.slice(0, start)
    const spacer = !at && before && !/\s$/.test(before) ? ' ' : ''
    const next = `${before}${spacer}@${nodeId} ${text.slice(at?.end ?? caret)}`
    setText(next)
    keep(sessionId, next)
    setMention(null)
    window.requestAnimationFrame(() => {
      const position = (before + spacer).length + nodeId.length + 2
      element?.focus()
      element?.setSelectionRange(position, position)
    })
  }

  useImperativeHandle(ref, () => ({ mention: (nodeId: string) => insert(nodeId), focus: () => area.current?.focus() }))

  const send = async () => {
    const message = text.trim()
    if (!message || !open || sending) return
    setSending(true)
    const sent = await props.onSend(message)
    setSending(false)
    if (sent) {
      setText('')
      keep(sessionId, '')
    }
  }

  const values = graph?.values
  const states = Object.entries(values?.nodes ?? {})
  const running = states.filter(([, node]) => node.state === 'running').map(([id]) => id)
  const ended = states.filter(([, node]) => ['finished', 'failed', 'stopped', 'skipped'].includes(node.state)).length
  const waiting = Object.entries(approvals)
  const strip = waiting.length
    ? 'Waiting for your approval'
    : working
      ? `Main agent working · ${duration(now - (turnStartedAt ?? now))}`
      : running.length
        ? `Task running · ${running.join(', ')}`
        : graph?.run_status === 'idle'
          ? 'Graph idle · every node has ended'
          : 'Ready for an instruction'

  // A closed conversation is read, not talked to: one line to open it from.
  if (!open) {
    return (
      <section className="composer-area" aria-label="Message composer">
        <div className="composer-closed">
          <span className="tiny-orbit" />
          <span>
            <strong>Closed</strong>
            {states.length > 0 && ` · ${ended} of ${states.length} nodes ended · graph v${values?.graph_version ?? 0}`}
          </span>
          <span className="grow" />
          <button
            className="button primary small"
            type="button"
            disabled={!props.canOpen}
            title={props.canOpen ? 'Open it to carry it on' : 'Its folder was renamed: it can be read, not opened'}
            onClick={props.onOpen}
          >
            Open conversation
          </button>
        </div>
      </section>
    )
  }

  return (
    <section className="composer-area" aria-label="Message composer">
      <div className="task-strip">
        <span>
          {working || running.length ? <LoaderCircle size={14} className="spin" /> : <span className="tiny-orbit" />}
          {strip}
        </span>
        {states.length > 0 && (
          <span className="task-summary">
            <span>
              {ended} / {states.length} nodes ended
            </span>
            <span>Graph v{values?.graph_version ?? 0}</span>
          </span>
        )}
      </div>
      {waiting.map(([callId, approval]) => (
        <div key={callId} className="approval">
          <div className="approval-heading">
            <ShieldQuestion size={17} />
            <span>The main agent asks to run {approval.tool}</span>
          </div>
          <pre>{approval.text}</pre>
          {approval.tool === 'commit_graph' && <p className="muted">The nodes it would commit are drawn on the graph, dashed.</p>}
          <div className="approval-actions">
            <button className="button primary small" onClick={() => props.onDecide(callId, 'once')}>
              Allow once
            </button>
            <button className="button secondary small" onClick={() => props.onDecide(callId, 'always')}>
              Always allow {approval.tool}
            </button>
            <span className="grow" />
            <button className="button destructive subtle small" onClick={() => props.onDecide(callId, 'deny')}>
              Deny
            </button>
          </div>
        </div>
      ))}
      <form
        className="composer"
        onSubmit={(event) => {
          event.preventDefault()
          void send()
        }}
      >
        {mention && matches.length > 0 && (
          <div className="menu-popover mentions">
            {matches.map((node, index) => (
              <button
                type="button"
                key={node.id}
                className={index === choice ? 'active' : ''}
                onMouseDown={(event) => {
                  event.preventDefault()
                  insert(node.id, { start: mention.start, end: mention.start + mention.query.length + 1 })
                }}
              >
                <Mark state={node.state} size={13} />
                <span>{node.id}</span>
                <small>{node.description}</small>
              </button>
            ))}
          </div>
        )}
        <textarea
          ref={area}
          rows={2}
          aria-label="Message"
          placeholder={working ? 'Draft your next message… it reaches the main agent at its next step' : 'Describe what you want the robots to do…'}
          value={text}
          onChange={(event) => {
            const value = event.target.value
            setText(value)
            keep(sessionId, value)
            const caret = event.target.selectionStart
            const typed = /(^|\s)@([\w.-]*)$/.exec(value.slice(0, caret))
            setMention(typed ? { start: caret - typed[2].length - 1, query: typed[2] } : null)
            setChoice(0)
          }}
          onKeyDown={(event) => {
            if (mention && matches.length) {
              if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
                event.preventDefault()
                setChoice((choice + (event.key === 'ArrowDown' ? 1 : matches.length - 1)) % matches.length)
                return
              }
              if (event.key === 'Enter' || event.key === 'Tab') {
                event.preventDefault()
                insert(matches[choice].id, { start: mention.start, end: mention.start + mention.query.length + 1 })
                return
              }
              if (event.key === 'Escape') {
                setMention(null)
                return
              }
            }
            if (event.key === 'Enter' && !event.shiftKey && !event.nativeEvent.isComposing) {
              event.preventDefault()
              void send()
            }
          }}
        />
        <div className="composer-toolbar">
          <label className="model-select" title="Ask before calls that act on the real world, or run every call without asking">
            <span className="model-orbit" />
            <select
              aria-label="Permissions"
              value={permission}
              onChange={(event) => props.onPermissions(event.target.value as 'ask' | 'full')}
            >
              <option value="ask">Ask before acting</option>
              <option value="full">Full access</option>
            </select>
          </label>
          <div className="composer-right">
            <span>{working ? (text.trim() ? 'Queued for its next step' : 'Stop the turn') : 'Enter to send'}</span>
            {working && !text.trim() ? (
              <button className="send-button" type="button" aria-label="Interrupt the main agent" onClick={props.onInterrupt}>
                <Square size={16} fill="currentColor" />
              </button>
            ) : (
              <button className="send-button" type="submit" aria-label="Send" disabled={sending || !text.trim()}>
                <ArrowUp size={20} />
              </button>
            )}
          </div>
        </div>
      </form>
      <div className="composer-caption">
        <span>
          {usage ? `${usage.total} main-agent tokens${usage.input ? ` · ${Math.round((usage.cached / usage.input) * 100)}% cached` : ''}` : ''}
          {model ? ` · ${model}` : ''}
        </span>
        <span>Shift + Enter for a new line · @ names a node</span>
      </div>
    </section>
  )
})

export default Composer
