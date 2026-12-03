// The current run's graph, live, as the main agent made it (stages.ts): its stages left to right under the main
// agent's track, each headed by what the main agent said when it committed it; each body's band across, the nodes
// bound to it in it; the checks on the shared line between; helpers hung on the nodes they work for. The bands' and
// the main agent's names stay at the left edge however the graph is moved. A message crossing the graph shows as a
// dot travelling. A node opens with a click (in the column beside) or a double click (large).

import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { MiniMap, ReactFlow, ReactFlowProvider, useReactFlow, useViewport, type Node, type Viewport } from '@xyflow/react'
import '@xyflow/react/dist/style.css'
import { AtSign, Cable, Crosshair, LoaderCircle, Map as MapIcon, Maximize, MessagesSquare, Pause, Play, Search, Square, Workflow } from 'lucide-react'
import { useNow, type LivePulse } from '../../feed'
import { duration, sinceStart } from '../../format'
import { ENDED } from '../../states'
import type { CatalogEntry, ConversationState, GraphDiff, GraphMessage, NodeState, Ref, RobotView, SpecNode } from '../../types'
import { Backdrop, type BackdropData, type Heading, type Travel } from './Backdrop'
import { CheckCard, HelperMark, StepCard, type CardData, type DraftMark, type HelperData } from './NodeCard'
import { BAND_MARGIN, HELPER_HEIGHT, HELPER_LABEL, SHARED, STAGE_GAP, TRACK_Y, bodyOf, layout, pairKey, wantsOf, type Layout } from './stages'

const nodeTypes = { card: StepCard, check: CheckCard, helper: HelperMark, backdrop: Backdrop }
const MAIN = 'main_agent'
const BACKDROP = '__backdrop'
// A helper hung in a second band is a second flow node: "<id>#<band>".
const ELSEWHERE = '#'
// Stable empties: a new {} at every render would make every memo below new, and the nodes with it.
const NO_SPECS: Record<string, SpecNode> = {}
const NO_STATES: Record<string, NodeState> = {}
const NO_MESSAGES: GraphMessage['messages'] = []
// How each conversation's graph was framed when it was last on screen, by conversation.
const viewports = new Map<string, Viewport>()
// The smallest the graph is shown at while it follows the work: smaller, its cards cannot be read.
const READABLE = 0.6
// The frame's left edge the main agent's and the bands' names take, kept clear when the graph is framed.
const MARGIN = 48

export type NodeAction = 'pause' | 'resume' | 'stop' | 'mention' | 'open'

interface Props {
  sessionId: string
  folder: string
  graph: GraphMessage | null
  catalog: CatalogEntry[]
  conversation: ConversationState | null
  robot: RobotView | null
  pulses: LivePulse[]
  offset: number
  selected: string | null
  // Nothing can be done to the nodes of a conversation that is not open.
  live: boolean
  onSelect: (nodeId: string | null) => void
  onAction: (nodeId: string, action: NodeAction) => void
  onDecide: (callId: string, decision: 'once' | 'always' | 'deny') => void
  onImage: (url: string, caption: string) => void
}

export function GraphView(props: Props) {
  return (
    <ReactFlowProvider>
      <Canvas {...props} />
    </ReactFlowProvider>
  )
}

function Canvas({ sessionId, folder, graph, catalog, conversation, robot, pulses, offset, selected, live, onSelect, onAction, onDecide, onImage }: Props) {
  const flow = useReactFlow()
  const runId = graph?.run_id ?? null
  const [follow, setFollow] = useState(true)
  const [far, setFar] = useState(false)
  const [minimap, setMinimap] = useState(false)
  const [query, setQuery] = useState('')
  const [hovered, setHovered] = useState<string | null>(null)
  const [menu, setMenu] = useState<{ x: number; y: number; id: string } | null>(null)
  const frame = useRef<HTMLDivElement>(null)

  const committed = graph?.values?.graph.nodes ?? NO_SPECS
  const states = graph?.values?.nodes ?? NO_STATES
  const messages = graph?.messages ?? NO_MESSAGES
  const version = graph?.values?.graph_version ?? 0
  const draft = graph?.draft ?? null
  const diff = draft?.status.diff ?? null

  // The graph shown: the committed one, and the nodes the draft adds.
  const model = useMemo(() => {
    const specs: Record<string, SpecNode> = { ...committed }
    const marks = new Map<string, DraftMark>()
    for (const id of diff?.nodes.added ?? []) {
      specs[id] = draft?.draft?.nodes[id] ?? { type: '?' }
      marks.set(id, 'added')
    }
    for (const change of diff?.nodes.modified ?? []) marks.set(change.node, 'modified')
    for (const change of diff?.nodes.replaced ?? []) marks.set(change.node, 'replaced')
    for (const id of diff?.nodes.removed ?? []) marks.set(id, 'removed')
    return { ids: Object.keys(specs), specs, marks, drafted: new Set(diff?.nodes.added ?? []) }
  }, [committed, diff, draft])

  const helperTypes = useMemo(() => new Set(catalog.filter((entry) => entry.request_schema != null).map((entry) => entry.name)), [catalog])
  const bodyNames = Object.keys(robot?.bodies ?? {}).join('|')
  const bodies = useMemo(() => (bodyNames ? bodyNames.split('|') : []), [bodyNames])
  const talked = useMemo(() => {
    const counts = new Map<string, number>()
    for (const [, sender, receiver] of messages) counts.set(pairKey(sender, receiver), (counts.get(pairKey(sender, receiver)) ?? 0) + 1)
    return counts
  }, [messages])

  const placed: Layout = useMemo(
    () => layout({ ids: model.ids, specs: model.specs, states, drafted: model.drafted, version, helperTypes, bodies, talked }),
    [model, states, version, helperTypes, bodies, talked],
  )

  // Where a message starts or ends: a step's middle, a helper's circle, the main agent's track above the other end.
  const anchor = useCallback(
    (id: string) => {
      const box = placed.boxes.get(id)
      if (box) return { x: box.x + box.width / 2, y: box.y + box.height / 2 }
      const hang = placed.hangs.get(id)?.[0]
      return hang ? hang.at : null
    },
    [placed],
  )
  const { travels, arrivals } = useMemo(() => {
    const moving: Travel[] = []
    const latest = new Map<string, number>()
    for (const pulse of pulses) {
      if (!pulse.from || !pulse.to || pulse.session_id !== sessionId) continue
      const node = pulse.from === MAIN ? pulse.to : pulse.from
      const end = anchor(node)
      if (!end) continue
      const [a, b] = [pulse.from === MAIN ? { x: end.x, y: TRACK_Y } : anchor(pulse.from), pulse.to === MAIN ? { x: end.x, y: TRACK_Y } : anchor(pulse.to)]
      if (!a || !b) continue
      moving.push({ id: pulse.id, d: `M${a.x} ${a.y} L${b.x} ${b.y}`, what: pulse.what ?? 'message' })
      latest.set(pulse.to, pulse.id)
    }
    return { travels: moving, arrivals: latest }
  }, [pulses, sessionId, anchor])

  // Each helper's work, from the messages: asked by which node, the latest answer and its picture.
  const helpersAt = useMemo(() => {
    const work = new Map<string, { asked: Map<string, number>; lastAsked: number; lastAnswer: number; picture: Ref | null }>()
    for (const helper of placed.hangs.keys()) work.set(helper, { asked: new Map(), lastAsked: 0, lastAnswer: 0, picture: null })
    for (const [time, sender, receiver, refs] of messages) {
      const asking = work.get(receiver)
      if (asking) {
        asking.asked.set(sender, (asking.asked.get(sender) ?? 0) + 1)
        asking.lastAsked = Math.max(asking.lastAsked, time)
      }
      const answering = work.get(sender)
      if (answering) {
        answering.lastAnswer = Math.max(answering.lastAnswer, time)
        if (refs.length) answering.picture = refs[0]
      }
    }
    return work
  }, [placed.hangs, messages])

  const questions = useMemo(() => new Map((conversation?.questions ?? []).map((q) => [q.node_id, q.question])), [conversation?.questions])
  const lowered = query.trim().toLowerCase()
  const focus = useMemo(() => [selected, hovered].filter((id): id is string => !!id), [selected, hovered])

  const nodes = useMemo(() => {
    const shown: Node[] = []
    if (!runId || !model.ids.length) return shown
    const start = graph?.run_started_at ?? graph?.commits[0]?.time ?? 0
    const commits = new Map((graph?.commits ?? []).map((commit) => [commit.version, commit]))
    const headings: Heading[] = placed.stages.map((stage, index) => {
      const next = placed.stages[index + 1]
      const commit = commits.get(stage.version)
      return {
        version: stage.version,
        draft: stage.draft,
        when: commit ? sinceStart(commit.time - start) : null,
        // The main agent writes markdown; a heading reads it as plain words.
        said: stage.draft ? draftSummary(diff) : (commit?.said ?? '').replace(/\*\*|`/g, '').replace(/\s*\n\s*/g, ' '),
        left: stage.left,
        width: next ? next.left - STAGE_GAP / 2 - 16 - stage.left : Math.max(stage.right - stage.left, 360),
      }
    })
    const { bounds } = placed
    const backdrop: BackdropData = { layout: placed, headings, focus, far, travels }
    shown.push({
      id: BACKDROP,
      type: 'backdrop',
      position: { x: bounds.x, y: bounds.y },
      width: bounds.width,
      height: bounds.height,
      data: backdrop,
      draggable: false,
      selectable: false,
      focusable: false,
      zIndex: 0,
      className: 'backdrop-node',
    })
    const matches = (id: string, spec: SpecNode) => !!lowered && `${id} ${spec.description ?? ''}`.toLowerCase().includes(lowered)
    for (const [id, box] of placed.boxes) {
      const spec = model.specs[id]
      const waits = [...wantsOf(spec)].map(([source, want]) => (want === 'success' ? source : `${source} (${want === '*' ? 'any outcome' : want})`))
      const data: CardData = {
        id,
        spec,
        state: states[id] ?? null,
        activity: graph?.nodes[id] ?? null,
        draft: model.marks.get(id) ?? null,
        question: questions.get(id) ?? null,
        offset,
        match: matches(id, spec),
        arrival: arrivals.get(id) ?? 0,
        waits,
        tokens: graph?.usage[id]?.total ?? 0,
      }
      shown.push({
        id,
        type: bodyOf(spec) === SHARED ? 'check' : 'card',
        position: { x: box.x, y: box.y },
        width: box.width,
        height: box.height,
        data,
        selected: id === selected,
        draggable: false,
        zIndex: 2,
      })
    }
    for (const [helper, hangs] of placed.hangs) {
      const work = helpersAt.get(helper)!
      for (const [index, hang] of hangs.entries()) {
        const data: HelperData = {
          id: helper,
          type: model.specs[helper].type,
          state: states[helper] ?? null,
          asked: hang.hosts.reduce((sum, host) => sum + (work.asked.get(host) ?? 0), 0),
          busy: work.lastAsked > work.lastAnswer && !ENDED.has(states[helper]?.state ?? ''),
          elsewhere: hangs.filter((other) => other !== hang).map((other) => other.lane),
          picture: work.picture,
          folder,
          runId,
          match: matches(helper, model.specs[helper]),
          onImage,
        }
        // Sized here, as every node is: one React Flow had to measure would be hidden whenever it is redrawn.
        shown.push({
          id: index ? `${helper}${ELSEWHERE}${hang.lane}` : helper,
          type: 'helper',
          position: { x: hang.at.x - 12, y: hang.at.y - HELPER_HEIGHT / 2 },
          width: HELPER_LABEL,
          height: HELPER_HEIGHT,
          data,
          selected: helper === selected,
          draggable: false,
          zIndex: 3,
        })
      }
    }
    return shown
  }, [runId, model, placed, states, graph?.nodes, graph?.usage, graph?.commits, graph?.run_started_at, questions, offset, lowered, arrivals, selected, focus, far, travels, helpersAt, folder, diff, onImage])

  // Where the work is: the stage of the nodes running now, else the draft, else, in an open conversation, the last
  // stage. A closed conversation is read from its first stage (none here).
  const focusStage = useMemo(() => {
    const running = [...placed.boxes.keys()].filter((id) => ['running', 'starting'].includes(states[id]?.state ?? ''))
    if (running.length) {
      const version = Math.max(...running.map((id) => placed.stageOf.get(id)!))
      return placed.stages.find((stage) => stage.version === version) ?? null
    }
    return live ? (placed.stages[placed.stages.length - 1] ?? null) : null
  }, [placed, states, live])
  const focusRef = useRef(focusStage)
  focusRef.current = focusStage
  const boundsRef = useRef(placed.bounds)
  boundsRef.current = placed.bounds

  // The graph framed. Whole (`whole`), as small as it takes. Following, never so small its cards cannot be read:
  // as tall as the frame allows, and a graph wider than the frame shows the stage being worked on at its right, as
  // much of what came before as fits beside it.
  const fit = useCallback(
    (whole: boolean) =>
      window.requestAnimationFrame(() => {
        const box = frame.current?.getBoundingClientRect()
        const bounds = boundsRef.current
        if (!box || !bounds.width) return
        const pad = 20
        const room = box.width - MARGIN - pad
        const across = room / bounds.width
        const down = (box.height - 2 * pad) / bounds.height
        const zoom = whole ? Math.min(across, down, 1.1) : Math.max(READABLE, Math.min(down, 1))
        let x = MARGIN + (room - bounds.width * zoom) / 2 - bounds.x * zoom
        if (bounds.width * zoom > room) {
          const stage = focusRef.current
          const end = stage ? Math.min(bounds.x + bounds.width, stage.right + BAND_MARGIN + HELPER_LABEL / 2) : -Infinity
          x = Math.min(MARGIN - bounds.x * zoom, box.width - pad - end * zoom)
        }
        // From the top: the main agent's track first, new stages coming in to the right.
        const y = pad - bounds.y * zoom
        flow.setViewport({ x, y, zoom }, { duration: 300 })
      }),
    [flow],
  )

  // The framing the conversation had when it was last on screen is kept; else a new run fits the graph, and so does,
  // while following, a new stage or work moving to another stage.
  const stageCount = placed.stages.length
  const focusVersion = focusStage?.version ?? null
  const framed = useRef<{ run: string | null; stages: number; focus: number | null }>({
    run: viewports.has(sessionId) ? runId : null,
    stages: stageCount,
    focus: focusVersion,
  })
  useEffect(() => {
    const previous = framed.current
    framed.current = { run: runId, stages: stageCount, focus: focusVersion }
    if (!stageCount) return
    if (previous.run !== runId || (follow && (stageCount !== previous.stages || focusVersion !== previous.focus))) fit(false)
  }, [runId, stageCount, focusVersion, follow, fit])
  useEffect(() => () => void viewports.set(sessionId, flow.getViewport()), [sessionId, flow])

  // Following, a frame that grows or shrinks (an approval coming and going under it) is filled again.
  useEffect(() => {
    const element = frame.current
    if (!element || !follow) return
    let timer: number | undefined
    const observer = new ResizeObserver(() => {
      window.clearTimeout(timer)
      timer = window.setTimeout(() => fit(false), 120)
    })
    observer.observe(element)
    return () => {
      observer.disconnect()
      window.clearTimeout(timer)
    }
  }, [follow, fit])

  // A node chosen elsewhere (the conversation, a chip) is brought into view.
  useEffect(() => {
    if (!selected) return
    const box = placed.boxes.get(selected) ?? (placed.hangs.get(selected)?.[0] ? { ...placed.hangs.get(selected)![0].at, width: 0, height: 0 } : null)
    const bounds = frame.current?.getBoundingClientRect()
    if (!box || !bounds) return
    const { x, y, zoom } = flow.getViewport()
    const left = box.x * zoom + x
    const top = box.y * zoom + y
    if (left >= 0 && top >= 0 && left + box.width * zoom <= bounds.width && top + box.height * zoom <= bounds.height) return
    flow.setCenter(box.x + box.width / 2, box.y + box.height / 2, { zoom: Math.max(zoom, 0.75), duration: 350 })
    // Brought in when chosen, not again whenever the graph changes around it.
  }, [selected, flow])

  const idOf = (node: Node) => (node.type === 'card' || node.type === 'check' ? node.id : node.type === 'helper' ? (node.data as HelperData).id : null)
  const matched = [...placed.boxes].filter(([id]) => lowered && `${id} ${model.specs[id]?.description ?? ''}`.toLowerCase().includes(lowered))
  const commit = Object.entries(conversation?.approvals ?? {}).find(([, approval]) => approval.tool === 'commit_graph')
  const menuState = menu ? states[menu.id]?.state : undefined
  const counts: Record<string, number> = {}
  for (const id of placed.boxes.keys()) counts[states[id]?.state ?? 'pending'] = (counts[states[id]?.state ?? 'pending'] ?? 0) + 1
  const steps = placed.boxes.size
  const helpers = placed.hangs.size
  const shown = !!runId && model.ids.length > 0
  // The shared line's name: "Checks" while only checks stand on it.
  const sharedTypes = [...placed.boxes.keys()].filter((id) => bodyOf(model.specs[id]) === SHARED).map((id) => model.specs[id].type)
  const sharedName = !sharedTypes.length ? null : sharedTypes.every((type) => type === 'verify') ? 'Checks' : 'Shared'

  return (
    <>
      <div className="viewport-toolbar">
        <label className="viewport-search">
          <Search size={14} />
          <input
            value={query}
            placeholder="Find a node"
            onChange={(event) => setQuery(event.target.value)}
            onKeyDown={(event) => {
              if (event.key === 'Enter' && matched.length) {
                const xs = matched.map(([, box]) => box.x)
                const ys = matched.map(([, box]) => box.y)
                const x2 = matched.map(([, box]) => box.x + box.width)
                const y2 = matched.map(([, box]) => box.y + box.height)
                flow.fitBounds(
                  { x: Math.min(...xs), y: Math.min(...ys), width: Math.max(...x2) - Math.min(...xs), height: Math.max(...y2) - Math.min(...ys) },
                  { padding: 0.4, duration: 300 },
                )
              }
              if (event.key === 'Escape') setQuery('')
            }}
          />
          {lowered && <small>{matched.length}</small>}
        </label>
        <div className="viewport-tools">
          <button className="icon-button" aria-label="Show the whole graph" title="Show the whole graph" onClick={() => fit(true)}>
            <Maximize size={16} />
          </button>
          <button
            className={`icon-button ${far ? 'on' : ''}`}
            aria-label="Connections with earlier stages"
            title="Connections with earlier stages: a node reads what the node it is connected with ended with (a chosen node's are always shown)"
            onClick={() => setFar(!far)}
          >
            <Cable size={16} />
          </button>
          <button
            className={`icon-button ${follow ? 'on' : ''}`}
            aria-label="Follow the work"
            title="Follow: keep the stage being worked on in view"
            onClick={() => {
              setFollow(!follow)
              if (!follow) fit(false)
            }}
          >
            <Crosshair size={16} />
          </button>
          <button className={`icon-button ${minimap ? 'on' : ''}`} aria-label="Mini map" title="Mini map" onClick={() => setMinimap(!minimap)}>
            <MapIcon size={16} />
          </button>
        </div>
      </div>
      <div className="graph" ref={frame} onClick={() => setMenu(null)}>
        <ReactFlow
          nodes={nodes}
          nodeTypes={nodeTypes}
          onNodeClick={(_, node) => {
            const id = idOf(node)
            if (id) onSelect(id)
          }}
          onNodeDoubleClick={(_, node) => {
            const id = idOf(node)
            if (id && model.marks.get(id) !== 'added') onAction(id, 'open')
          }}
          onNodeMouseEnter={(_, node) => setHovered(idOf(node))}
          onNodeMouseLeave={() => setHovered(null)}
          onPaneClick={() => onSelect(null)}
          onMoveStart={(event) => event && follow && setFollow(false)}
          onNodeContextMenu={(event, node) => {
            const id = idOf(node)
            if (!id || model.marks.get(id) === 'added') return
            event.preventDefault()
            const bounds = frame.current!.getBoundingClientRect()
            setMenu({ x: event.clientX - bounds.left, y: event.clientY - bounds.top, id })
          }}
          defaultViewport={viewports.get(sessionId)}
          nodesDraggable={false}
          nodesConnectable={false}
          // A double click opens a node; the pane's own double click (zoom) would swallow it first.
          zoomOnDoubleClick={false}
          minZoom={0.15}
          maxZoom={2}
          proOptions={{ hideAttribution: true }}
        >
          {minimap && (
            <MiniMap
              pannable
              zoomable
              className="minimap"
              nodeClassName={(node) => {
                if (node.type === 'backdrop') return 'minimap-hidden'
                const state = (node.data as CardData).state?.state ?? 'pending'
                return state === 'running' ? 'tone-running' : state === 'finished' ? 'tone-finished' : state === 'failed' ? 'tone-failed' : ''
              }}
            />
          )}
        </ReactFlow>
        {shown && <Margin layout={placed} robot={robot} sharedName={sharedName} conversation={conversation} offset={offset} onMain={() => onSelect(null)} />}
        {draft && (
          <div className="draft-note">
            <Workflow size={15} />
            <span>
              {commit ? 'The main agent asks to commit: ' : 'Drawn, not committed yet: '}
              {draftSummary(diff)}
              {draft.status.stale && ' · written from an older version'}
              {draft.status.error && ` · ${draft.status.error}`}
            </span>
            {commit && (
              <>
                <button className="button primary small" onClick={() => onDecide(commit[0], 'once')}>
                  Allow
                </button>
                <button className="button secondary small" onClick={() => onDecide(commit[0], 'deny')}>
                  Deny
                </button>
              </>
            )}
          </div>
        )}
        {!shown && (
          <div className="scene-overlay graph-empty">
            <div className="scene-overlay-content">
              <Workflow size={26} />
              <h2>{runId ? 'The graph is empty' : 'No graph yet'}</h2>
              <p>
                {runId
                  ? 'The main agent has started a run and is drawing its first stage.'
                  : 'Tell the main agent what to do. It draws the work here a stage at a time, each body in a band of its own, and draws the next stage as results come in.'}
              </p>
            </div>
          </div>
        )}
        {menu && (
          <div className="menu-popover" style={{ left: menu.x, top: menu.y, right: 'auto' }} onClick={(event) => event.stopPropagation()}>
            <span className="menu-label">{menu.id}</span>
            <button onClick={() => (onAction(menu.id, 'open'), setMenu(null))}>
              <MessagesSquare size={15} />
              Open its conversation
            </button>
            {live && (
              <>
                {menuState === 'paused' ? (
                  <button onClick={() => (onAction(menu.id, 'resume'), setMenu(null))}>
                    <Play size={15} />
                    Resume node
                  </button>
                ) : (
                  <button disabled={!menuState || ENDED.has(menuState)} onClick={() => (onAction(menu.id, 'pause'), setMenu(null))}>
                    <Pause size={15} />
                    Pause node
                  </button>
                )}
                <button onClick={() => (onAction(menu.id, 'mention'), setMenu(null))}>
                  <AtSign size={15} />
                  Mention in a message
                </button>
                <hr />
                <button className="danger" disabled={!menuState || ENDED.has(menuState)} onClick={() => (onAction(menu.id, 'stop'), setMenu(null))}>
                  <Square size={15} />
                  Stop node
                </button>
              </>
            )}
          </div>
        )}
      </div>
      <footer className="viewport-footer">
        <span>
          <i className={`status-dot ${graph?.run_status === 'running' ? 'busy' : runId ? '' : 'off'}`} />
          {runId ? `Run ${graph?.run_status || 'open'}` : 'No run'}
          <span className="footer-divider" />
          {graph?.values ? `graph v${version}` : '—'}
        </span>
        <span>
          {steps} node{steps === 1 ? '' : 's'} in {stageCount} stage{stageCount === 1 ? '' : 's'}
          {helpers ? ` · ${helpers} helper${helpers === 1 ? '' : 's'}` : ''}
          {counts.running ? ` · ${counts.running} running` : ''}
          {counts.finished ? ` · ${counts.finished} finished` : ''}
          {counts.failed ? ` · ${counts.failed} failed` : ''}
        </span>
      </footer>
    </>
  )
}

// The left edge, wherever the graph is moved to: the main agent where its track begins, and down the edge a tab
// for each band with the body's name, as tall as the band.
function Margin({
  layout: placed,
  robot,
  sharedName,
  conversation,
  offset,
  onMain,
}: {
  layout: Layout
  robot: RobotView | null
  // The shared line's name; null when nothing stands on it.
  sharedName: string | null
  conversation: ConversationState | null
  offset: number
  onMain: () => void
}) {
  const { y, zoom } = useViewport()
  const working = conversation?.status.agent_status === 'working'
  const now = useNow(offset, 1000, working)
  const approvals = Object.keys(conversation?.approvals ?? {}).length
  const doing = approvals > 0 ? 'waits for your approval' : working ? `drawing · ${duration(now - (conversation?.turn_started_at ?? now))}` : null
  return (
    <div className="graph-margin">
      <button
        className={`margin-main ${working ? 'working' : ''} ${approvals ? 'asking' : ''}`}
        style={{ top: TRACK_Y * zoom + y }}
        onClick={onMain}
        title={`The main agent draws the graph a stage at a time${doing ? `: ${doing}` : ''}. Open its conversation.`}
      >
        <img src="/emerge-logo.png" alt="Main agent" />
        {doing && (
          <span>
            {working && !approvals && <LoaderCircle size={11} className="spin" />}
            {doing}
          </span>
        )}
      </button>
      {placed.lanes.map((lane) => {
        if (lane.name === SHARED && !sharedName) return null
        const arms = Object.keys(robot?.bodies[lane.name]?.arms ?? {})
        const name = lane.name === SHARED ? sharedName : lane.name
        return (
          <div
            key={lane.name || 'shared'}
            className={`margin-lane ${lane.name === SHARED ? 'shared' : ''}`}
            style={{ top: (lane.top + 4) * zoom + y, height: Math.max(0, (lane.bottom - lane.top - 8) * zoom) }}
            title={lane.name === SHARED ? `${name}: nodes bound to no body` : `Body ${lane.name}${arms.length ? `: ${arms.join(', ')}` : ''}`}
          >
            <span>{name}</span>
          </div>
        )
      })}
    </div>
  )
}

function draftSummary(diff: GraphDiff | null) {
  if (!diff) return 'the graph file has edits'
  const parts: string[] = []
  const { nodes, connections } = diff
  if (nodes.added.length) parts.push(`${nodes.added.length} new node${nodes.added.length > 1 ? 's' : ''}`)
  if (nodes.modified.length) parts.push(`${nodes.modified.length} edited`)
  if (nodes.replaced.length) parts.push(`${nodes.replaced.length} to run again`)
  if (nodes.removed.length) parts.push(`${nodes.removed.length} removed`)
  if (connections.added.length) parts.push(`${connections.added.length} new connection${connections.added.length > 1 ? 's' : ''}`)
  if (connections.removed.length) parts.push(`${connections.removed.length} disconnected`)
  return parts.join(' · ') || 'no change'
}
