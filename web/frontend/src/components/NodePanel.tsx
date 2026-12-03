// One node of the current run, in the conversation column. It opens on its conversation: what it was given, what
// its agent thought, said and did, and the messages it exchanged, as the TUI's /view shows them. Beside that, what
// the main agent asked of it and how it stands, its node.log and its folder.

import { useEffect, useMemo, useState } from 'react'
import { AtSign, Check, CircleDashed, Hand, Maximize2, Pause, Play, Square, X } from 'lucide-react'
import Markdown from 'react-markdown'
import remarkGfm from 'remark-gfm'
import { api } from '../api'
import type { Transcript as TranscriptData } from '../feed'
import { useNow } from '../feed'
import { clock, duration, tokens } from '../format'
import { ENDED } from '../states'
import type { CatalogEntry, GraphMessage, NodeDetail } from '../types'
import { FileView, Files } from './Files'
import { sourcesOf } from './graph/stages'
import { Mark } from './graph/NodeCard'
import { Transcript } from './Transcript'

type Tab = 'conversation' | 'details' | 'log' | 'folder'

export default function NodePanel({
  sessionId,
  folder,
  nodeId,
  live,
  graph,
  catalog,
  transcript,
  question,
  offset,
  onAction,
  onNode,
  onExpand,
  onImage,
}: {
  sessionId: string
  folder: string
  nodeId: string
  // The conversation is open: the node can be paused or stopped.
  live: boolean
  graph: GraphMessage | null
  catalog: CatalogEntry[]
  transcript: TranscriptData
  question: string | null
  offset: number
  onAction: (action: 'pause' | 'resume' | 'stop' | 'mention') => void
  onNode: (nodeId: string) => void
  // Its conversation, large.
  onExpand: () => void
  onImage: (url: string, caption: string) => void
}) {
  const started = (graph?.values?.nodes[nodeId]?.state ?? 'pending') !== 'pending' || transcript.order.length > 0
  const [tab, setTab] = useState<Tab>(started ? 'conversation' : 'details')
  useEffect(() => setTab(started ? 'conversation' : 'details'), [nodeId])
  const [detail, setDetail] = useState<NodeDetail | null>(null)
  const runId = graph?.run_id ?? null
  const committed = graph?.values?.graph.nodes[nodeId]
  const spec = committed ?? graph?.draft?.draft?.nodes[nodeId] ?? null
  const state = graph?.values?.nodes[nodeId] ?? null
  const activity = graph?.nodes[nodeId] ?? null
  const usage = graph?.usage[nodeId] ?? null
  const lifecycle = committed ? (state?.state ?? 'pending') : 'draft'
  const entry = catalog.find((item) => item.name === spec?.type) ?? null
  const running = lifecycle === 'running' || lifecycle === 'starting'
  const now = useNow(offset, 1000, running)
  const nodeFolder = graph?.folders[nodeId] ?? null

  // Its instances as the runtime has them, read again whenever it changes state. A run the runtime does not hold
  // (ended before the conversation was opened, or the conversation closed) has none to give.
  useEffect(() => {
    setDetail(null)
    if (!runId || !committed || !live) return
    let cancelled = false
    api
      .nodeDetail(sessionId, runId, nodeId)
      .then((value) => !cancelled && setDetail(value))
      .catch(() => undefined)
    return () => {
      cancelled = true
    }
  }, [sessionId, runId, nodeId, !!committed, live, state?.state, state?.instance_id])

  const peers = useMemo(() => {
    const all = graph?.values?.graph.nodes ?? {}
    const connected = new Set(spec?.connected ?? [])
    for (const [other, otherSpec] of Object.entries(all)) if (otherSpec.connected?.includes(nodeId)) connected.add(other)
    return [...connected]
  }, [graph?.values, spec, nodeId])
  const followers = useMemo(
    () => Object.entries(graph?.values?.graph.nodes ?? {}).filter(([, other]) => sourcesOf(other).includes(nodeId)).map(([id]) => id),
    [graph?.values, nodeId],
  )

  if (!spec) {
    return (
      <div className="detail">
        <p className="muted">Node {nodeId} is not in the current graph.</p>
      </div>
    )
  }

  const params = { ...(spec.params ?? {}) }
  const task = typeof params.task === 'string' ? (params.task as string) : null
  delete params.task
  const ended = ENDED.has(lifecycle)

  return (
    <div className="detail">
      <div className="detail-title">
        <Mark state={lifecycle} size={16} />
        <h2 title={nodeId}>{nodeId}</h2>
        <span className="grow" />
        {live && committed && (
          <>
            {lifecycle === 'paused' ? (
              <button className="icon-button" aria-label="Resume" title="Resume" onClick={() => onAction('resume')}>
                <Play size={16} />
              </button>
            ) : (
              <button className="icon-button" aria-label="Pause" title="Pause" disabled={ended} onClick={() => onAction('pause')}>
                <Pause size={16} />
              </button>
            )}
            <button className="icon-button" aria-label="Stop" title="Stop" disabled={ended} onClick={() => onAction('stop')}>
              <Square size={15} />
            </button>
            <button className="icon-button" aria-label="Mention in a message" title="Mention in a message" onClick={() => onAction('mention')}>
              <AtSign size={16} />
            </button>
          </>
        )}
        <button className="icon-button" aria-label="Open its conversation large" title="Open its conversation large" onClick={onExpand}>
          <Maximize2 size={16} />
        </button>
      </div>
      <div className="detail-meta">
        <span>{spec.type}</span>
        <span>{lifecycle}</span>
        {state?.instance_id && <span>{state.instance_id}</span>}
        {entry?.acts_on_environment && (
          <span>
            <Hand size={12} style={{ verticalAlign: -2 }} /> acts on the environment
          </span>
        )}
      </div>
      <nav className="segmented">
        {(['conversation', 'details', 'log', 'folder'] as Tab[]).map((name) => (
          <button key={name} className={tab === name ? 'active' : ''} disabled={(name === 'log' || name === 'folder') && !nodeFolder} onClick={() => setTab(name)}>
            {name === 'conversation' ? 'Conversation' : name === 'details' ? 'Details' : name === 'log' ? 'node.log' : 'Folder'}
          </button>
        ))}
      </nav>

      {tab === 'details' && (
        <>
          {spec.description && <p className="lead">{spec.description}</p>}
          {question && (
            <p className="warning-note">
              <strong>Asks the main agent:</strong> {question}
            </p>
          )}
          {ended && (
            <div className={`outcome-box ${lifecycle === 'finished' ? 'finished' : 'failed'}`}>
              <strong>
                {lifecycle === 'finished' ? <Check size={15} /> : <X size={15} />}
                {state?.outcome ?? lifecycle}
              </strong>
              {state?.reason && <p>{state.reason}</p>}
              {state?.error && <pre style={{ marginTop: 8 }}>{state.error}</pre>}
            </div>
          )}
          <dl className="facts">
            <dt>Ran</dt>
            <dd>
              {activity?.started_at
                ? `${clock(activity.started_at)} · ${duration((activity.ended_at ?? now) - activity.started_at)}${activity.ended_at ? '' : ' so far'}`
                : 'Not started'}
            </dd>
            {usage && usage.total > 0 && (
              <>
                <dt>Tokens</dt>
                <dd>
                  {tokens(usage.total)} · {tokens(usage.input)} in, {tokens(usage.output)} out, {tokens(usage.cached)} cached
                </dd>
              </>
            )}
            {activity && activity.waiting > 0 && !activity.started_at && (
              <>
                <dt>Waiting</dt>
                <dd>{activity.waiting} message(s) kept for when it starts</dd>
              </>
            )}
          </dl>
          {task && (
            <section>
              <span className="tool-section-label">Task</span>
              <div className="task-text markdown-message">
                <Markdown remarkPlugins={[remarkGfm]}>{task}</Markdown>
              </div>
            </section>
          )}
          {Object.keys(params).length > 0 && (
            <section>
              <span className="tool-section-label">Params</span>
              <pre>{JSON.stringify(params, null, 2)}</pre>
            </section>
          )}
          <section>
            <span className="tool-section-label">Starts</span>
            {spec.start_when?.any_of?.length ? (
              spec.start_when.any_of.map((condition, index) => (
                <div key={index} className="condition">
                  {index > 0 && <span className="or">OR</span>}
                  {Object.entries(condition.all_of).map(([source, want], position) => {
                    const sourceState = graph?.values?.nodes[source]
                    const met = sourceState?.state === 'finished' && (want === '*' || sourceState.outcome === want)
                    const missed = !met && !!sourceState && ENDED.has(sourceState.state)
                    return (
                      <span key={source} className="condition">
                        {position > 0 && <span className="and">AND</span>}
                        <button className="chip" onClick={() => onNode(source)}>
                          {met ? <Check size={13} /> : missed ? <X size={13} /> : <CircleDashed size={13} />}
                          {source}
                        </button>
                        <small>{want === '*' ? 'ends any way' : `ends ${want}`}</small>
                      </span>
                    )
                  })}
                </div>
              ))
            ) : (
              <p className="muted">As soon as it is committed.</p>
            )}
          </section>
          {followers.length > 0 && (
            <section>
              <span className="tool-section-label">Then starts</span>
              <div className="chips">
                {followers.map((id) => (
                  <button key={id} className="chip" onClick={() => onNode(id)}>
                    {id}
                  </button>
                ))}
              </div>
            </section>
          )}
          <section>
            <span className="tool-section-label">Connected with</span>
            {peers.length ? (
              <div className="chips">
                {peers.map((id) => (
                  <button key={id} className="chip" onClick={() => onNode(id)}>
                    {id}
                  </button>
                ))}
              </div>
            ) : (
              <p className="muted">No connections: it exchanges messages with the main agent only.</p>
            )}
          </section>
          {entry && (
            <section>
              <span className="tool-section-label">Type {entry.name}</span>
              <p className="muted">{entry.description}</p>
              <div className="chips" style={{ marginTop: 8 }}>
                {entry.outcomes.map((outcome) => (
                  <span key={outcome} className={`chip ${state?.outcome === outcome ? 'on' : ''}`}>
                    {outcome}
                  </span>
                ))}
              </div>
              {entry.request_schema != null && (
                <details style={{ marginTop: 10 }}>
                  <summary className="muted" style={{ cursor: 'pointer' }}>
                    Requests it takes
                  </summary>
                  <pre style={{ marginTop: 8 }}>{JSON.stringify(entry.request_schema, null, 2)}</pre>
                </details>
              )}
            </section>
          )}
          {detail && (detail.instances.length > 1 || detail.replacements.length > 0) && (
            <section>
              <span className="tool-section-label">Instances</span>
              {detail.instances.map((instance) => (
                <p key={instance.instance_id} className="muted">
                  <strong>{instance.instance_id}</strong> · {instance.state}
                  {instance.outcome ? ` · ${instance.outcome}` : ''}
                  {instance.error || instance.reason ? ` · ${instance.error ?? instance.reason}` : ''}
                </p>
              ))}
            </section>
          )}
        </>
      )}
      {tab === 'conversation' && (
        <Transcript
          transcript={transcript}
          folder={folder}
          runId={runId}
          speaker={nodeId}
          welcome={<p className="empty-small">{started ? 'Reading its conversation…' : `${nodeId} has not started: its conversation begins with the task it is given.`}</p>}
          onNode={onNode}
          onImage={onImage}
          embedded
        />
      )}
      {tab === 'log' && nodeFolder && (
        <div style={{ marginTop: 16 }}>
          <FileView folder={folder} path={`${nodeFolder}/node.log`} onImage={onImage} live={running} />
        </div>
      )}
      {tab === 'folder' && nodeFolder && (
        <div style={{ marginTop: 16 }}>
          <Files folder={folder} root={nodeFolder} now={now} onImage={onImage} />
        </div>
      )}
    </div>
  )
}
