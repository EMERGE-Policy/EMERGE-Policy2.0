// The nodes of the graph as they stand in it: a step in a body's band (`StepCard`), a step on the shared line
// (`CheckCard`), a helper hung on the steps it works for (`HelperMark`); and the icon each state is shown by.

import type { Node, NodeProps } from '@xyflow/react'
import { Check, Circle, CircleDashed, HelpCircle, LoaderCircle, Mail, Pause, ScanEye, Square, Wrench, X } from 'lucide-react'
import { useNow } from '../../feed'
import { duration, oneLine, tokens } from '../../format'
import { useRefImages } from '../../refs'
import { ENDED } from '../../states'
import type { NodeActivity, NodeState, Ref, SpecNode } from '../../types'

export type DraftMark = 'added' | 'modified' | 'removed' | 'replaced' | null

const DRAFT_WORDS: Record<Exclude<DraftMark, null>, string> = {
  added: 'Draft',
  modified: 'Draft · edited',
  removed: 'Draft · removing',
  replaced: 'Draft · runs again',
}

// The icon a state is shown by, and its colour family.
export function Mark({ state, size = 14 }: { state: string; size?: number }) {
  switch (state) {
    case 'running':
    case 'starting':
      return (
        <span className="node-mark running">
          <LoaderCircle size={size} className="spin" />
        </span>
      )
    case 'finished':
      return (
        <span className="node-mark finished">
          <Check size={size} />
        </span>
      )
    case 'failed':
      return (
        <span className="node-mark failed">
          <X size={size} />
        </span>
      )
    case 'paused':
    case 'stopping':
      return (
        <span className="node-mark paused">
          <Pause size={size} />
        </span>
      )
    case 'stopped':
      return (
        <span className="node-mark">
          <Square size={size - 2} />
        </span>
      )
    case 'draft':
      return (
        <span className="node-mark draft">
          <CircleDashed size={size} />
        </span>
      )
    default:
      return (
        <span className="node-mark">
          <Circle size={size - 1} />
        </span>
      )
  }
}

export interface CardData extends Record<string, unknown> {
  id: string
  spec: SpecNode
  state: NodeState | null
  activity: NodeActivity | null
  draft: DraftMark
  question: string | null
  offset: number
  match: boolean
  // The latest message to reach it: each new one flashes it.
  arrival: number
  // What it waits for, in words: "place_first", "check (unclear)".
  waits: string[]
  tokens: number
}

// How a node stands, in one line, and the colour of its first word.
function standing(data: CardData, lifecycle: string, now: number): { text: string; word?: string; tone: string } {
  const { state, activity, draft, waits } = data
  if (draft === 'added') return { word: 'Draft', text: waits.length ? `waits for ${waits.join(', ')}` : 'starts once committed', tone: 'draft' }
  switch (lifecycle) {
    case 'pending':
      return { text: waits.length ? `Waits for ${waits.join(', ')}` : 'Starts now', tone: '' }
    case 'starting':
      return { text: 'Starting', tone: 'running' }
    case 'running': {
      const doing = activity?.doing
      if (!doing) return { text: 'Running', tone: 'running' }
      const since = duration(now - doing.since)
      return doing.kind === 'tool'
        ? { word: doing.tool ?? 'tool', text: `${oneLine(doing.arguments ?? '', 60)} · ${since}`, tone: 'running' }
        : { text: `Thinking · ${since}`, tone: 'running' }
    }
    case 'paused':
    case 'stopping':
      return { text: lifecycle === 'paused' ? 'Paused' : 'Stopping', tone: 'paused' }
    case 'skipped':
      return { word: 'skipped', text: 'what it waited for can no longer happen', tone: 'skipped' }
    default: {
      const word = state?.outcome ?? lifecycle
      const tone = lifecycle === 'failed' || state?.outcome === 'failure' ? 'failed' : lifecycle === 'stopped' ? 'stopped' : state?.outcome === 'unclear' ? 'unclear' : 'finished'
      return { word, text: state?.error ?? state?.reason ?? '', tone }
    }
  }
}

function tip(data: CardData, lifecycle: string): string {
  const { id, spec, state, tokens: used } = data
  return [
    `${id} · ${spec.type} · ${lifecycle}`,
    spec.description ?? '',
    state && ENDED.has(state.state) ? [state.outcome, state.error ?? state.reason].filter(Boolean).join(': ') : '',
    used ? `${tokens(used)} tokens` : '',
  ]
    .filter(Boolean)
    .join('\n')
}

function useCard(data: CardData) {
  const lifecycle = data.draft === 'added' ? 'draft' : (data.state?.state ?? 'pending')
  const running = lifecycle === 'running' || lifecycle === 'starting'
  const now = useNow(data.offset, 1000, running)
  const started = data.activity?.started_at ?? null
  const took = started !== null && lifecycle !== 'pending' ? duration((data.activity?.ended_at ?? now) - started) : ''
  return { lifecycle, running, took, line: standing(data, lifecycle, now) }
}

function classes(base: string, data: CardData, lifecycle: string, selected: boolean) {
  return [
    base,
    `is-${lifecycle}`,
    selected ? 'selected' : '',
    data.draft ? `draft draft-${data.draft}` : '',
    data.match ? 'match' : '',
    data.state?.outcome === 'failure' ? 'is-failure' : '',
  ].join(' ')
}

// A step bound to a body.
export function StepCard({ data, selected }: NodeProps<Node<CardData>>) {
  const { lifecycle, took, line } = useCard(data)
  return (
    <div className={classes('step-card', data, lifecycle, selected)} title={tip(data, lifecycle)}>
      {data.arrival > 0 && <span key={data.arrival} className="node-arrival" />}
      <div className="card-head">
        <Mark state={lifecycle} size={14} />
        <span className="card-name">{data.id}</span>
        {data.question && (
          <span className="card-badge question" title={data.question}>
            <HelpCircle size={11} />
            asks
          </span>
        )}
        {data.activity && data.activity.waiting > 0 && !data.activity.started_at && (
          <span className="card-badge" title={`${data.activity.waiting} message(s) waiting for it to start`}>
            <Mail size={11} />
            {data.activity.waiting}
          </span>
        )}
        {took && <time>{took}</time>}
      </div>
      <div className="card-description">{data.spec.description || data.spec.type}</div>
      <div className={`card-line ${line.tone}`}>
        {lifecycle === 'running' && data.activity?.doing?.kind === 'tool' && <Wrench size={12} />}
        {line.word && <strong>{line.word}</strong>}
        {line.word && line.text ? ' · ' : ''}
        {line.text}
        {data.draft && data.draft !== 'added' && <em> · {DRAFT_WORDS[data.draft]}</em>}
      </div>
    </div>
  )
}

// A step bound to no body, on the shared line: a check, code.
export function CheckCard({ data, selected }: NodeProps<Node<CardData>>) {
  const { lifecycle, took, line } = useCard(data)
  const detail = ENDED.has(lifecycle) && lifecycle !== 'skipped' ? [line.word, took].filter(Boolean).join(' · ') : [line.word, line.text].filter(Boolean).join(' · ')
  return (
    <div className={classes('check-card', data, lifecycle, selected)} title={tip(data, lifecycle)}>
      {data.arrival > 0 && <span key={data.arrival} className="node-arrival" />}
      <i className={`check-mark ${line.tone}`} />
      <span className="check-text">
        <strong>{data.id}</strong>
        <small className={line.tone}>{lifecycle === 'running' ? `Running · ${took}` : detail}</small>
      </span>
      {data.question && (
        <span className="card-badge question" title={data.question}>
          <HelpCircle size={11} />
        </span>
      )}
    </div>
  )
}

export interface HelperData extends Record<string, unknown> {
  id: string
  type: string
  state: NodeState | null
  // Asked by the nodes it hangs on here, answered, and whether an answer is still being worked out.
  asked: number
  busy: boolean
  // The other bands it hangs in: the same node.
  elsewhere: string[]
  // The picture of its latest answer.
  picture: Ref | null
  folder: string
  runId: string | null
  match: boolean
  onImage: (url: string, caption: string) => void
}

// A helper, hung on the steps it works for: a grasp preview, its latest picture beside it.
export function HelperMark({ data, selected }: NodeProps<Node<HelperData>>) {
  const [url] = useRefImages(data.folder, data.runId, data.picture)
  const words = data.busy ? 'working out an answer' : data.asked ? `asked ${data.asked}×` : 'not asked yet'
  return (
    <div className={`helper-mark ${data.busy ? 'busy' : ''} ${selected ? 'selected' : ''} ${data.match ? 'match' : ''}`} title={`${data.id} · ${data.type}`}>
      <span className="helper-dot">
        <ScanEye size={13} />
      </span>
      {url && (
        <button
          className="helper-picture"
          title="Its latest answer"
          onClick={(event) => {
            event.stopPropagation()
            data.onImage(url, `${data.id}: its latest answer`)
          }}
        >
          <img src={url} alt="" />
        </button>
      )}
      <span className="helper-text">
        <strong>{data.id}</strong>
        <small>
          {data.type.replace(/_/g, ' ')} · {words}
          {data.elsewhere.length > 0 && ` · also on ${data.elsewhere.join(', ')}`}
        </small>
      </span>
    </div>
  )
}
