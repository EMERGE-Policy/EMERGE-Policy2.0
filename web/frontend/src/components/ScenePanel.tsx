// The left of the workspace: the graph, or the scene, in the 1.0 workspace's viewport frame, and under it a strip of
// how the work stands.

import { Box, ChartGantt, Workflow } from 'lucide-react'
import type { LivePulse } from '../feed'
import { useNow } from '../feed'
import { clock, duration, shortId } from '../format'
import type { CatalogEntry, ConversationState, GraphMessage, RobotView, Status } from '../types'
import { GraphView, type NodeAction } from './graph/GraphView'
import { Timeline } from './graph/Timeline'
import SceneViewport from './SceneViewport'

export type LeftView = 'graph' | 'timeline' | 'scene'

export default function ScenePanel({
  sessionId,
  folder,
  sceneText,
  view,
  onView,
  open,
  conversation,
  status,
  graph,
  catalog,
  robot,
  pulses,
  offset,
  selected,
  camera,
  onCamera,
  onSelect,
  onAction,
  onDecide,
  onStart,
  onOpen,
  onError,
  onImage,
}: {
  sessionId: string
  folder: string
  // The conversation's scene in its environment's words.
  sceneText: string
  view: LeftView
  onView: (view: LeftView) => void
  open: boolean
  conversation: ConversationState | null
  status: Status | null
  graph: GraphMessage | null
  catalog: CatalogEntry[]
  robot: RobotView | null
  pulses: LivePulse[]
  offset: number
  selected: string | null
  camera: string | undefined
  onCamera: (camera: string) => void
  onSelect: (nodeId: string | null) => void
  onAction: (nodeId: string, action: NodeAction) => void
  onDecide: (callId: string, decision: 'once' | 'always' | 'deny') => void
  onStart: () => void
  onOpen: () => void
  onError: (text: string) => void
  onImage: (url: string, caption: string) => void
}) {
  const launch = status?.launch ?? robot?.launch ?? null
  return (
    <div className="scene-panel">
      <div className="scene-heading">
        <span className="view-switch">
          <button className={view === 'graph' ? 'active' : ''} onClick={() => onView('graph')}>
            <Workflow size={14} />
            Graph
          </button>
          <button className={view === 'timeline' ? 'active' : ''} onClick={() => onView('timeline')}>
            <ChartGantt size={14} />
            Timeline
          </button>
          <button className={view === 'scene' ? 'active' : ''} onClick={() => onView('scene')}>
            <Box size={14} />
            Scene observation
          </button>
        </span>
        <span className="scene-source" title={view === 'scene' ? sceneText : (graph?.run_id ?? '')}>
          {view === 'scene' ? (launch ? sceneText : 'no robot') : graph?.run_id ? `run ${shortId(graph.run_id, 8)}` : 'no run'}
        </span>
      </div>
      <section className="scene-viewport" aria-label={view === 'graph' ? 'Graph' : view === 'timeline' ? 'Timeline' : 'Scene view'}>
        {view === 'timeline' ? (
          <>
            <div className="viewport-toolbar">
              <span className="timeline-legend">
                <i className="running" /> running <i className="finished" /> finished <i className="failed" /> failed
                <i className="stopped" /> stopped <i className="turn" /> main agent's turns <i className="ask" /> asked a helper
                <i className="version" /> a commit
              </span>
            </div>
            <div className="graph">
              <Timeline graph={graph} catalog={catalog} robot={robot} offset={offset} live={open} selected={selected} onSelect={onSelect} />
            </div>
            <footer className="viewport-footer">
              <span>
                <i className={`status-dot ${graph?.run_status === 'running' ? 'busy' : graph?.run_id ? '' : 'off'}`} />
                {graph?.run_id ? `Run ${graph.run_status || 'open'}` : 'No run'}
                <span className="footer-divider" />
                {graph?.run_started_at ? `started ${clock(graph.run_started_at)}` : '—'}
              </span>
              <span>Click a row to open its node</span>
            </footer>
          </>
        ) : view === 'graph' ? (
          <GraphView
            sessionId={sessionId}
            folder={folder}
            graph={graph}
            catalog={catalog}
            conversation={conversation}
            robot={robot}
            pulses={pulses}
            offset={offset}
            selected={selected}
            live={open}
            onSelect={onSelect}
            onAction={onAction}
            onDecide={onDecide}
            onImage={onImage}
          />
        ) : (
          <SceneViewport
            folder={folder}
            robot={robot}
            status={status}
            open={open}
            camera={camera}
            onCamera={onCamera}
            onStart={onStart}
            onOpen={onOpen}
            onError={onError}
          />
        )}
      </section>
      <Strip conversation={conversation} status={status} graph={graph} robot={robot} offset={offset} />
    </div>
  )
}

// How the work stands, in three readings: the task's episode, the simulation and the arms with a robot; the run,
// its nodes and the main agent without.
function Strip({
  conversation,
  status,
  graph,
  robot,
  offset,
}: {
  conversation: ConversationState | null
  status: Status | null
  graph: GraphMessage | null
  robot: RobotView | null
  offset: number
}) {
  const working = status?.agent_status === 'working'
  const now = useNow(offset, 1000, working)
  const nodes = Object.values(graph?.values?.nodes ?? {})
  const running = nodes.filter((node) => node.state === 'running').length
  const ended = nodes.filter((node) => ['finished', 'failed', 'stopped', 'skipped'].includes(node.state)).length
  if (robot) {
    const episode = robot.episode
    const arms = Object.values(robot.bodies).flatMap((body) =>
      Object.entries(body.actions).map(([arm, { holder }]) => `${arm} ${holder ? `held by ${holder.node}` : 'free'}`),
    )
    return (
      <div className="robot-strip">
        <span>
          <small>Task progress</small>
          <strong>
            {episode?.steps != null ? `${episode.steps}${episode.step_limit ? ` / ${episode.step_limit}` : ''} steps` : 'Unknown'}
            {episode?.score != null ? ` · score ${episode.score}` : ''}
            {episode?.success ? ' · success' : ''}
          </strong>
        </span>
        <span>
          <small>Simulation</small>
          <strong>
            {status?.simulation ? `${status.simulation.phase}${status.simulation.tick != null ? ` · tick ${status.simulation.tick}` : ''}` : 'Not running'}
          </strong>
        </span>
        <span title={arms.join('\n')}>
          <small>Arms</small>
          <strong>{arms.join(' · ') || 'Unknown'}</strong>
        </span>
      </div>
    )
  }
  return (
    <div className="robot-strip">
      <span>
        <small>Run</small>
        <strong>{graph?.run_id ? `${graph.run_status || 'open'} · graph v${graph.values?.graph_version ?? 0}` : 'No run yet'}</strong>
      </span>
      <span>
        <small>Nodes</small>
        <strong>{nodes.length ? `${running} running · ${ended} of ${nodes.length} ended` : 'None'}</strong>
      </span>
      <span>
        <small>Main agent</small>
        <strong>{conversation ? (working ? `working · ${duration(now - (conversation.turn_started_at ?? now))}` : 'waiting for you') : 'Closed'}</strong>
      </span>
    </div>
  )
}
