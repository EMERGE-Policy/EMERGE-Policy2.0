// The current run in time, grouped as the graph is: a group for each body, then the nodes bound to none, a row for
// each node in the order they started, a bar for each instance from its start to its end (or now); the main
// agent's turns in a row above, and each commit of the graph marked on the axis. A helper has no row: each time a
// node asked it is a mark on that node's bar, as long as the answer took.

import { useNow } from '../../feed'
import { clock, duration, sinceStart } from '../../format'
import type { CatalogEntry, GraphMessage, RobotView } from '../../types'
import { Mark } from './NodeCard'
import { SHARED, bodyOf } from './stages'

interface Props {
  graph: GraphMessage | null
  catalog: CatalogEntry[]
  robot: RobotView | null
  offset: number
  live: boolean
  selected: string | null
  onSelect: (nodeId: string | null) => void
}

// Tick spacings, in seconds, from which the one giving about six ticks is chosen.
const STEPS = [1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600, 7200]

export function Timeline({ graph, catalog, robot, offset, live, selected, onSelect }: Props) {
  const running = live && graph?.run_status === 'running'
  const now = useNow(offset, 1000, running || !!graph?.turns.some((turn) => turn[1] === null))
  const states = graph?.values?.nodes ?? {}
  const specs = graph?.values?.graph.nodes ?? {}
  const nodes = graph?.nodes ?? {}
  const messages = graph?.messages ?? []
  const helperTypes = new Set(catalog.filter((entry) => entry.request_schema != null).map((entry) => entry.name))
  const helpers = new Set(Object.keys(specs).filter((id) => helperTypes.has(specs[id].type)))

  // The groups: the robot's bodies in its order, others the graph names, then the nodes bound to none; in each,
  // the nodes in the order they started.
  const first = (id: string) => Math.min(Infinity, ...(nodes[id]?.instances ?? []).map((instance) => instance.started_at ?? Infinity))
  const byLane = new Map<string, string[]>()
  for (const id of Object.keys(specs)) if (!helpers.has(id)) byLane.set(bodyOf(specs[id]), [...(byLane.get(bodyOf(specs[id])) ?? []), id])
  for (const ids of byLane.values()) ids.sort((a, b) => first(a) - first(b))
  const known = Object.keys(robot?.bodies ?? {})
  const rank = (name: string) => (name === SHARED ? Infinity : known.includes(name) ? known.indexOf(name) : known.length)
  const groups = [...byLane.keys()].sort((a, b) => rank(a) - rank(b) || a.localeCompare(b)).map((name) => ({ name, ids: byLane.get(name)! }))

  // Each time a node asked a helper: when, which, and when the answer came.
  const asks = new Map<string, { at: number; helper: string; answered: number | null }[]>()
  for (const [index, [time, sender, receiver]] of messages.entries()) {
    if (!helpers.has(receiver)) continue
    const answer = messages.slice(index + 1).find(([, from, to]) => from === receiver && to === sender)
    asks.set(sender, [...(asks.get(sender) ?? []), { at: time, helper: receiver, answered: answer ? answer[0] : null }])
  }

  const starts = [
    ...(graph?.run_started_at ? [graph.run_started_at] : []),
    ...Object.values(nodes).flatMap((node) => node.instances.map((instance) => instance.started_at ?? Infinity)),
    ...(graph?.turns ?? []).map((turn) => turn[0] ?? Infinity),
  ].filter((value) => isFinite(value))
  const ends = [
    ...Object.values(nodes).flatMap((node) => node.instances.map((instance) => instance.ended_at ?? (instance.started_at && live ? now : 0))),
    ...(graph?.turns ?? []).map((turn) => turn[1] ?? (live ? now : 0)),
  ]
  if (!graph?.run_id || !starts.length) {
    return (
      <div className="scene-overlay graph-empty">
        <div className="scene-overlay-content">
          <h2>Nothing has run yet</h2>
          <p>Once the main agent commits a graph, each node shows here as a bar from its start to its end.</p>
        </div>
      </div>
    )
  }
  const start = Math.min(...starts)
  const end = Math.max(start + 1, ...ends, running ? now : 0)
  const span = end - start
  const at = (time: number) => `${((time - start) / span) * 100}%`
  const width = (from: number, to: number) => `${Math.max(0.4, ((to - from) / span) * 100)}%`
  const step = STEPS.find((value) => span / value <= 7) ?? 7200
  const ticks = Array.from({ length: Math.floor(span / step) + 1 }, (_, index) => index * step)
  const commits = graph.commits.filter((commit) => commit.time >= start)

  return (
    <div className="timeline">
      <div className="timeline-row timeline-axis">
        <span className="timeline-label">{clock(start)}</span>
        <div className="timeline-track">
          {ticks.map((tick) => (
            <span key={tick} className="timeline-tick" style={{ left: at(start + tick) }}>
              {sinceStart(tick)}
            </span>
          ))}
        </div>
      </div>
      <div className="timeline-body">
        <div className="timeline-grid">
          <span className="timeline-label" />
          <div className="timeline-track">
            {ticks.map((tick) => (
              <i key={tick} style={{ left: at(start + tick) }} />
            ))}
            {commits.map((commit) => (
              <b key={commit.version} className="timeline-commit" style={{ left: at(commit.time) }} />
            ))}
            {running && <b className="timeline-now" style={{ left: at(now) }} />}
          </div>
        </div>
        <div className="timeline-row main">
          <span className="timeline-label">
            <img src="/emerge-logo.png" alt="" />
            Main agent
          </span>
          <div className="timeline-track">
            {graph.turns.map(([from, to], index) =>
              from ? (
                <span
                  key={index}
                  className={`timeline-bar turn ${to ? '' : 'running'}`}
                  style={{ left: at(from), width: width(from, to ?? now) }}
                  title={`turn ${clock(from)} – ${to ? clock(to) : 'now'} · ${duration((to ?? now) - from)}`}
                />
              ) : null,
            )}
            {commits.map((commit) => (
              <span
                key={commit.version}
                className="timeline-version"
                style={{ left: at(commit.time) }}
                title={`v${commit.version}, committed at ${sinceStart(commit.time - start)}${commit.said ? `:\n${commit.said}` : ''}`}
              >
                v{commit.version}
              </span>
            ))}
          </div>
        </div>
        {groups.map((group) => (
          <div key={group.name || 'shared'} className="timeline-group">
            <div className="timeline-group-name">
              {group.name === SHARED ? 'No body' : group.name}
              {group.name !== SHARED && robot?.bodies[group.name] && <small>{Object.keys(robot.bodies[group.name].arms).join(', ')}</small>}
            </div>
            {group.ids.map((id) => {
              const state = states[id]?.state ?? 'pending'
              const instances = nodes[id]?.instances.filter((instance) => instance.started_at) ?? []
              return (
                <button key={id} className={`timeline-row ${selected === id ? 'selected' : ''}`} onClick={() => onSelect(id)}>
                  <span className="timeline-label" title={id}>
                    <Mark state={state} size={13} />
                    <span className="timeline-name">{id}</span>
                  </span>
                  <div className="timeline-track">
                    {instances.map((instance) => {
                      const to = instance.ended_at ?? (live ? now : instance.started_at!)
                      const ended = instance.ended_at !== null
                      // An instance stopped, or failed before it chose an outcome, has none: how it ended says it.
                      const outcome = instance.outcome ?? (ended && instance.state !== 'finished' ? instance.state : null)
                      return (
                        <span
                          key={instance.instance_id}
                          className={`timeline-bar ${ended ? instance.state : 'running'} ${instance.outcome === 'failure' ? 'failed' : ''}`}
                          style={{ left: at(instance.started_at!), width: width(instance.started_at!, to) }}
                          title={`${instance.instance_id} · ${clock(instance.started_at)} – ${ended ? clock(instance.ended_at) : 'now'} · ${duration(to - instance.started_at!)}${outcome ? ` · ${outcome}` : ''}`}
                        >
                          <span className="timeline-note">
                            {outcome && <strong>{outcome}</strong>}
                            <em>{duration(to - instance.started_at!)}</em>
                          </span>
                        </span>
                      )
                    })}
                    {(asks.get(id) ?? []).map((ask, index) => (
                      <span
                        key={index}
                        className={`timeline-ask ${ask.answered ? '' : 'waiting'}`}
                        style={{ left: at(ask.at), width: width(ask.at, ask.answered ?? (live ? now : ask.at)) }}
                        title={`asked ${ask.helper} at ${clock(ask.at)}${ask.answered ? `, answered in ${duration(ask.answered - ask.at)}` : ', no answer yet'}`}
                      />
                    ))}
                    {!instances.length && <span className="timeline-waiting">{state === 'skipped' ? 'skipped' : 'waiting to start'}</span>}
                  </div>
                </button>
              )
            })}
          </div>
        ))}
      </div>
    </div>
  )
}
