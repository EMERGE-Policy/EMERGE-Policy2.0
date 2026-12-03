// A transcript as the 1.0 workspace reads a conversation: the user's words in a bubble, the agent's replies under its
// name, every tool call with its arguments and result, notes of the system in grey. The entries are what
// emerge/runtime/transcript.py and tui/state.py make, the main agent's or one node's.

import { memo, useEffect, useLayoutEffect, useRef, useState, type ReactNode } from 'react'
import Markdown from 'react-markdown'
import remarkGfm from 'remark-gfm'
import { ArrowDown, ArrowDownLeft, ArrowUpRight, Check, CircleHelp, LoaderCircle, Terminal, Waypoints, X } from 'lucide-react'
import { fileUrl } from '../api'
import type { Transcript as TranscriptData } from '../feed'
import { clock, duration, oneLine } from '../format'
import { useRefImages } from '../refs'
import type { Entry, Ref, ResultEntry } from '../types'

interface Props {
  transcript: TranscriptData
  folder: string
  // The run whose node this is: what its messages refer to is under it.
  runId?: string | null
  // Whose transcript: the main agent's (labelled EMERGE, with the logo) or a node's.
  speaker: string | null
  welcome: ReactNode
  footer?: ReactNode
  onNode?: (nodeId: string) => void
  onImage: (url: string, caption: string) => void
  // Inside a scrolling panel of its own: no scroller here.
  embedded?: boolean
}

export function Transcript({ transcript, folder, runId = null, speaker, welcome, footer, onNode, onImage, embedded = false }: Props) {
  const scroll = useRef<HTMLDivElement>(null)
  const follow = useRef(true)
  const [atBottom, setAtBottom] = useState(true)
  const entries = transcript.order.map((key) => transcript.entries.get(key)).filter((entry): entry is Entry => !!entry)

  useLayoutEffect(() => {
    if (follow.current && !embedded) scroll.current?.scrollTo({ top: scroll.current.scrollHeight })
  })
  useEffect(() => {
    follow.current = true
    setAtBottom(true)
  }, [folder, speaker])

  const body = (
    <>
      {entries.length === 0 ? welcome : null}
      {entries.map((entry) => (
        <Message key={entry.key} entry={entry} folder={folder} runId={runId} speaker={speaker} onNode={onNode} onImage={onImage} />
      ))}
      {footer}
    </>
  )
  if (embedded) return <div className="messages">{body}</div>
  return (
    <>
      <div
        className="messages"
        ref={scroll}
        onScroll={() => {
          const element = scroll.current!
          follow.current = element.scrollHeight - element.scrollTop - element.clientHeight < 48
          setAtBottom(follow.current)
        }}
      >
        {body}
      </div>
      {!atBottom && (
        <button
          className="back-latest"
          onClick={() => {
            follow.current = true
            setAtBottom(true)
            scroll.current?.scrollTo({ top: scroll.current.scrollHeight, behavior: 'smooth' })
          }}
        >
          <ArrowDown size={15} />
          Jump to latest
        </button>
      )}
    </>
  )
}

interface MessageProps {
  entry: Entry
  folder: string
  runId: string | null
  speaker: string | null
  onNode?: (nodeId: string) => void
  onImage: (url: string, caption: string) => void
}

const Message = memo(function Message({ entry, folder, runId, speaker, onNode, onImage }: MessageProps) {
  switch (entry.role) {
    case 'user':
      return (
        <article className="message user">
          <span className="message-label">
            You{entry.queued && <span className="queued">· queued, the agent reads it at its next step</span>}
          </span>
          <p>{entry.text}</p>
        </article>
      )
    case 'assistant':
      return (
        <article className="message assistant">
          <Label speaker={speaker} time={entry.time} />
          <div className="markdown-message">
            {entry.text ? (
              <Markdown remarkPlugins={[remarkGfm]}>{entry.text}</Markdown>
            ) : (
              <span className="thinking">
                Thinking<span>···</span>
              </span>
            )}
          </div>
        </article>
      )
    case 'thinking':
      return (
        <article className="message">
          {entry.streaming ? (
            <div className="thought">
              <span className="thinking">
                Thinking<span>···</span>
              </span>
              <p>{entry.text}</p>
            </div>
          ) : (
            <details className="thought">
              <summary>
                <Terminal size={14} />
                Thought · {oneLine(entry.text ?? '', 80)}
              </summary>
              <p>{entry.text}</p>
            </details>
          )}
        </article>
      )
    case 'call':
      return <ToolCall entry={entry} folder={folder} onImage={onImage} />
    case 'notice':
      return <Notice text={entry.text ?? ''} />
    case 'fork':
      return (
        <article className="message tool">
          <div className="tool-heading">
            {entry.answer == null ? <LoaderCircle className="spin" size={15} /> : <CircleHelp size={15} />}
            <span>
              <button className="link-button" onClick={() => entry.node && onNode?.(entry.node)}>
                {entry.node}
              </button>{' '}
              asks the main agent
            </span>
            <small>{entry.answer == null ? 'Answering on the side' : 'Answered'}</small>
          </div>
          <span className="tool-section-label">Question</span>
          <p>{entry.question}</p>
          {entry.answer != null && (
            <>
              <span className="tool-section-label" style={{ marginTop: 12 }}>
                Answer
              </span>
              <p>{entry.answer}</p>
            </>
          )}
        </article>
      )
    case 'node': {
      const state = entry.state ?? ''
      const detail = entry.outcome || entry.error
      return (
        <article className="message">
          <p className="system-message node-line-message">
            <i className={`status-dot ${state === 'running' ? 'busy' : state === 'finished' ? '' : state === 'failed' ? 'failed' : 'off'}`} />
            <span>
              <button className="link-button" onClick={() => entry.node && onNode?.(entry.node)}>
                {entry.node}
              </button>{' '}
              {state === 'running' ? 'started' : state}
              {detail && <strong className={state === 'finished' ? 'finished' : 'failed'}> · {detail}</strong>}
              {entry.reason && <span className="muted"> · {entry.reason}</span>}
            </span>
          </p>
        </article>
      )
    }
    case 'system':
      return (
        <article className="message">
          <p className={`system-message ${entry.kind === 'error' ? 'error-text' : ''}`}>
            <Terminal size={14} />
            {entry.text}
          </p>
        </article>
      )
    case 'compacted':
      return (
        <article className="message">
          <p className="system-message">
            <Waypoints size={14} />
            {entry.heading}
            {entry.time ? ` · ${clock(entry.time)}` : ''}
          </p>
        </article>
      )
    case 'state': {
      // How the node stands from here on, a line across: started, finished with its outcome, stopped.
      const text = (entry.text ?? entry.heading ?? '').replace(/ · [\w.-]+@v\d+/g, '')
      return (
        <div className={`state-divider ${entry.state ?? ''}`}>
          <span title={text}>{text.charAt(0).toUpperCase() + text.slice(1)}</span>
          {entry.time ? <time>{clock(entry.time)}</time> : null}
        </div>
      )
    }
    case 'input': {
      // What its agent was given that is no message: its task, a note on the nodes connected to it. Each part is
      // named on a line of its own, as "[Task from the main agent]"; one that is data (the robot's bodies) folds.
      const [first, ...rest] = partsOf(entry.body ?? entry.text ?? '')
      return (
        <article className="message user given">
          <span className="message-label">
            <ArrowDownLeft size={14} />
            {first.name ?? 'Given to it'}
            <small>{clock(entry.time)}</small>
          </span>
          {first.text && <LongText text={first.text} />}
          {rest.map((part, index) => (
            <GivenPart key={index} name={part.name ?? ''} text={part.text} />
          ))}
        </article>
      )
    }
    case 'received': {
      const peer = entry.peer ?? ''
      return (
        <article className="message user given">
          <span className="message-label">
            <ArrowDownLeft size={14} />
            From{' '}
            {peer === 'main_agent' ? (
              'the main agent'
            ) : (
              <button className="link-button" onClick={() => onNode?.(peer)}>
                {peer}
              </button>
            )}
            <span className="muted">· {entry.what}</span>
            <small>{clock(entry.time)}</small>
          </span>
          {entry.text ? <LongText text={entry.text} /> : null}
          {entry.data != null && <pre className="given-data">{JSON.stringify(entry.data, null, 2)}</pre>}
          <RefImages refs={entry.refs ?? []} folder={folder} runId={runId} onImage={onImage} />
        </article>
      )
    }
    case 'sent': {
      const peer = entry.peer ?? ''
      return (
        <article className="message exchange outgoing">
          <span className="message-label">
            <ArrowUpRight size={15} />
            To{' '}
            {peer === 'main_agent' ? (
              'the main agent'
            ) : (
              <button className="link-button" onClick={() => onNode?.(peer)}>
                {peer}
              </button>
            )}
            <span className="muted">· {entry.what}</span>
            <small>{clock(entry.time)}</small>
          </span>
          {entry.text ? <p>{entry.text}</p> : null}
          {entry.data != null && <pre>{JSON.stringify(entry.data, null, 2)}</pre>}
          <RefImages refs={entry.refs ?? []} folder={folder} runId={runId} onImage={onImage} />
        </article>
      )
    }
    case 'log':
      return (
        <article className={`message log-line ${(entry.level ?? 'INFO').toLowerCase()}`}>
          {clock(entry.time)} {entry.heading}
          {entry.body ? '\n' + entry.body : ''}
        </article>
      )
    default:
      return (
        <article className="message">
          <p className="system-message">
            <Terminal size={14} />
            {entry.heading ?? entry.text ?? entry.role}
          </p>
        </article>
      )
  }
})

function Label({ speaker, time }: { speaker: string | null; time: number | null }) {
  return (
    <span className="message-label">
      {speaker ? (
        <>
          <span className="node-icon">
            <Waypoints size={15} />
          </span>
          {speaker}
        </>
      ) : (
        <>
          <img src="/emerge-logo.png" alt="" />
          EMERGE
        </>
      )}
      {time ? <small>{clock(time)}</small> : null}
    </span>
  )
}

function Notice({ text }: { text: string }) {
  const [head, ...rest] = text.split('\n')
  return (
    <article className="message notice-message">
      <span>{head.replace(/^\[|\]$/g, '')}</span>
      {rest.length > 0 && (
        <ul>
          {rest.map((line, index) => (
            <li key={index}>{line.replace(/^- /, '')}</li>
          ))}
        </ul>
      )}
    </article>
  )
}

// What a tool call is about, in a few words beside its name.
function summaryOf(tool: string, args: Record<string, unknown>): string {
  switch (tool) {
    case 'read_file':
    case 'write_file':
    case 'edit_file':
      return String(args.path ?? '')
    case 'send_action': {
      const actions = (args.actions ?? {}) as Record<string, { action_type?: string }>
      return Object.entries(actions)
        .map(([arm, action]) => `${arm} ${action?.action_type ?? ''}`)
        .join(', ')
    }
    case 'send_to_node':
      return String(args.node ?? args.node_id ?? '')
    default:
      return ''
  }
}

function ToolCall({ entry, folder, onImage }: { entry: Entry; folder: string; onImage: (url: string, caption: string) => void }) {
  const result: ResultEntry | null | undefined = entry.result
  const tool = entry.tool ?? ''
  const args = entry.arguments ?? {}
  const failed = !!result?.is_error
  const took = result?.time && entry.time ? duration(result.time - entry.time) : null
  const argumentsText =
    tool === 'write_file'
      ? `${args.path}\n\n${String(args.content ?? '')}`
      : tool === 'edit_file'
        ? `${args.path}\n\n- ${String(args.old_text ?? '').replace(/\n/g, '\n- ')}\n+ ${String(args.new_text ?? '').replace(/\n/g, '\n+ ')}`
        : JSON.stringify(args, null, 2)
  return (
    <article className={`message tool ${failed ? 'failed' : ''}`}>
      <div className="tool-heading">
        {!result ? <LoaderCircle className="spin" size={15} /> : failed ? <X size={15} /> : <Check size={15} />}
        <span>{tool}</span>
        <span className="tool-summary">{summaryOf(tool, args)}</span>
        <small>{!result ? 'Running' : failed ? 'Failed' : (took ?? 'Done')}</small>
      </div>
      {argumentsText !== '{}' && (
        <>
          <span className="tool-section-label">{tool === 'edit_file' ? 'Edit' : tool === 'write_file' ? 'Content' : 'Arguments'}</span>
          <Clipped text={argumentsText} code />
        </>
      )}
      {result && result.content && (
        <>
          <span className="tool-section-label">{failed ? 'Error' : 'Result'}</span>
          <Clipped text={result.content} failed={failed} />
        </>
      )}
      {result && result.images.length > 0 && (
        <div className="message-images">
          {result.images.map((path) => {
            const url = fileUrl(folder, path)
            return (
              <button key={path} onClick={() => onImage(url, path)} title={path}>
                <img src={url} loading="lazy" alt={path} />
              </button>
            )
          })}
        </div>
      )}
    </article>
  )
}

// The parts of what a node was given, each named on a line of its own ("[The robot's bodies]"); text before the
// first name is a part without one.
function partsOf(text: string): { name: string | null; text: string }[] {
  const parts: { name: string | null; lines: string[] }[] = [{ name: null, lines: [] }]
  for (const line of text.split('\n')) {
    const named = /^\[([^\]\n]+)\]$/.exec(line.trim())
    if (named) parts.push({ name: named[1], lines: [] })
    else parts[parts.length - 1].lines.push(line)
  }
  const made = parts.map((part) => ({ name: part.name, text: part.lines.join('\n').trim() }))
  return made[0].name === null && !made[0].text && made.length > 1 ? made.slice(1) : made
}

// A further part of what a node was given: data folded, with what it is about in a few words; text as it is.
function GivenPart({ name, text }: { name: string; text: string }) {
  let data: unknown = undefined
  try {
    data = JSON.parse(text)
  } catch {
    // Not data: text.
  }
  if (data !== undefined && typeof data === 'object' && data !== null) {
    const keys = Array.isArray(data) ? `${data.length} item${data.length === 1 ? '' : 's'}` : Object.keys(data).join(', ')
    return (
      <details className="given-part">
        <summary>
          {name}
          <small>{keys}</small>
        </summary>
        <pre>{JSON.stringify(data, null, 2)}</pre>
      </details>
    )
  }
  return (
    <div className="given-part">
      <span className="tool-section-label">{name}</span>
      <LongText text={text} />
    </div>
  )
}

// The pictures behind what a message refers to (a grasp preview's answer); a ref without one is named.
function RefImages({ refs, folder, runId, onImage }: { refs: Ref[]; folder: string; runId: string | null; onImage: (url: string, caption: string) => void }) {
  if (!refs.length) return null
  return (
    <div className="message-images">
      {refs.map((ref) => (
        <RefImage key={`${ref.producer_instance}/${ref.folder}/${ref.key}`} value={ref} folder={folder} runId={runId} onImage={onImage} />
      ))}
    </div>
  )
}

function RefImage({ value, folder, runId, onImage }: { value: Ref; folder: string; runId: string | null; onImage: (url: string, caption: string) => void }) {
  const urls = useRefImages(folder, runId, value)
  const caption = `${value.producer_instance} · ${value.folder}/${value.key}`
  if (!urls.length) return <span className="muted">{caption}</span>
  return (
    <>
      {urls.map((url) => (
        <button key={url} onClick={() => onImage(url, caption)} title={caption}>
          <img src={url} loading="lazy" alt={caption} />
        </button>
      ))}
    </>
  )
}

// Long text in a bubble: its first lines, and the rest on asking.
function LongText({ text }: { text: string }) {
  const [all, setAll] = useState(false)
  const long = text.length > 600 || text.split('\n').length > 8
  return (
    <>
      <div className={`markdown-message ${long && !all ? 'clipped' : ''}`}>
        <Markdown remarkPlugins={[remarkGfm]}>{text}</Markdown>
      </div>
      {long && (
        <p className="more">
          <button className="link-button" onClick={() => setAll(!all)}>
            {all ? 'Show less' : 'Show all'}
          </button>
        </p>
      )}
    </>
  )
}

function Clipped({ text, code = false, failed = false }: { text: string; code?: boolean; failed?: boolean }) {
  const [all, setAll] = useState(false)
  const long = text.length > 900 || text.split('\n').length > 12
  const clipped = long && !all ? 'clipped' : ''
  return (
    <>
      {code ? <pre className={clipped}>{text}</pre> : <p className={`${clipped} ${failed ? 'error-text' : ''}`}>{text}</p>}
      {long && (
        <p className="more">
          <button className="link-button" onClick={() => setAll(!all)}>
            {all ? 'Show less' : 'Show all'}
          </button>
        </p>
      )}
    </>
  )
}
