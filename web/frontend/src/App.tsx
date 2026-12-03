// The workspace, laid out as the 1.0 web workspace: conversations on the left; the open one's header, its graph or
// scene beside its conversation, and the composer under both. Every open conversation stays live in the tab, so
// going to another and back finds each as it stands, with its node, panel and framing as they were left.

import { useCallback, useEffect, useRef, useState, type CSSProperties } from 'react'
import {
  ArrowUpRight,
  Box,
  ChevronDown,
  CircleHelp,
  Download,
  FileText,
  FolderOpen,
  LoaderCircle,
  Monitor,
  Pause,
  Play,
  Plus,
  Power,
  RotateCcw,
  Settings2,
  Square,
  Trash2,
  X,
} from 'lucide-react'
import { api } from './api'
import { emptyTranscript, transcriptOf, useFeed, useNow, type Transcript as TranscriptData } from './feed'
import { launchText } from './format'
import { displayTitle, standing } from './presentation'
import type { Entry, HistoryMessage, Launch, Pulse, RobotChoice, SessionEntry, Status } from './types'
import Composer, { type ComposerHandle } from './components/Composer'
import Dialog, { Lightbox, type Shown } from './components/Dialog'
import { Files, FileView } from './components/Files'
import { type NodeAction } from './components/graph/GraphView'
import NewConversation from './components/NewConversation'
import NodePanel from './components/NodePanel'
import RobotDetails from './components/RobotDetails'
import ScenePanel, { type LeftView } from './components/ScenePanel'
import Sidebar, { type SessionCommand } from './components/Sidebar'
import { Transcript } from './components/Transcript'

type Tab = 'conversation' | 'node' | 'robot'

interface Preferences {
  selectedId: string | null
  collapsed: boolean
  ratio: number
  theme: 'system' | 'light' | 'dark'
  notify: boolean
  // Each conversation's left panel and camera.
  views: Record<string, { left?: LeftView; camera?: string }>
}

interface Confirmation {
  title: string
  subject?: string
  text: string
  action: string
  destructive?: boolean
  run: () => void
}

type Modal =
  | { type: 'picker' }
  | { type: 'confirm'; confirmation: Confirmation }
  | { type: 'rename'; sessionId: string; title: string }
  | { type: 'settings' }
  | { type: 'files'; folder: string; sessionId: string }
  | { type: 'node'; nodeId: string }
  | null

interface Notice {
  id: number
  text: string
  warn?: boolean
  action?: { label: string; run: () => void }
}

const PREFERENCES = 'emerge.web.preferences.v2'
let noticeId = 0

function readPreferences(): Preferences {
  const defaults: Preferences = { selectedId: null, collapsed: false, ratio: 64, theme: 'system', notify: false, views: {} }
  try {
    return { ...defaults, ...JSON.parse(localStorage.getItem(PREFERENCES) || '{}') }
  } catch {
    return defaults
  }
}

export default function App() {
  const [preferences, setPreferences] = useState<Preferences>(readPreferences)
  const [modal, setModal] = useState<Modal>(null)
  const [notices, setNotices] = useState<Notice[]>([])
  const [shown, setShown] = useState<Shown | null>(null)
  const [creating, setCreating] = useState(false)
  const [opening, setOpening] = useState<string | null>(null)
  // What the conversation column shows of each conversation: the node looked at, and the tab.
  const [columnsOf, setColumnsOf] = useState<Record<string, { node: string | null; tab: Tab }>>({})
  // Conversations that are not open, as their traces and files tell them, by folder.
  const [histories, setHistories] = useState<Record<string, HistoryMessage>>({})
  const [historyNode, setHistoryNode] = useState<{ key: string; transcript: TranscriptData } | null>(null)
  // The environments and their scenes, to name a conversation's scene as its environment does.
  const [robots, setRobots] = useState<RobotChoice[]>([])
  const panels = useRef<HTMLDivElement>(null)
  const composer = useRef<ComposerHandle>(null)
  const selected = preferences.selectedId
  const selectedRef = useRef(selected)
  selectedRef.current = selected

  useEffect(() => {
    try {
      localStorage.setItem(PREFERENCES, JSON.stringify(preferences))
    } catch {
      // Browser storage unavailable: layout and choices last as long as the tab.
    }
  }, [preferences])
  useEffect(() => {
    if (preferences.theme === 'system') delete document.documentElement.dataset.theme
    else document.documentElement.dataset.theme = preferences.theme
  }, [preferences.theme])

  const notify = useCallback((text: string, extra: Omit<Notice, 'id' | 'text'> = {}) => {
    const id = ++noticeId
    setNotices((all) => [...all.filter((notice) => notice.text !== text).slice(-2), { id, text, ...extra }])
  }, [])
  const dismiss = (id: number) => setNotices((all) => all.filter((notice) => notice.id !== id))

  const select = useCallback((sessionId: string | null) => setPreferences((value) => ({ ...value, selectedId: sessionId })), [])

  const onAlert = useCallback(
    (pulse: Pulse) => {
      const elsewhere = pulse.session_id !== selectedRef.current
      // The conversation on screen shows its approvals and questions itself.
      if (!elsewhere && pulse.alert !== 'error' && !document.hidden) return
      const where = pulse.title ? displayTitle(pulse.title) : 'A conversation'
      const text =
        pulse.alert === 'approval'
          ? `${where}: the main agent waits for your approval.`
          : pulse.alert === 'question'
            ? `${where}: ${pulse.text}`
            : `${where} stopped. ${pulse.text ?? ''}`
      notify(text, { warn: pulse.alert !== 'error', action: elsewhere ? { label: 'Show', run: () => select(pulse.session_id) } : undefined })
      if (preferences.notify && (document.hidden || elsewhere) && 'Notification' in window && Notification.permission === 'granted') {
        const message = new Notification('EMERGE', { body: text, tag: `${pulse.session_id}:${pulse.alert}` })
        message.onclick = () => {
          window.focus()
          select(pulse.session_id)
        }
      }
    },
    [notify, select, preferences.notify],
  )

  const { state, watch } = useFeed(onAlert)
  const now = useNow(state.offset, 30000)

  useEffect(() => {
    if (state.connected && !robots.length) api.robots().then(setRobots).catch(() => undefined)
  }, [state.connected, robots.length])

  const entry = state.sessions.find((session) => session.session_id === selected) ?? null
  const open = !!entry?.open && entry.phase === 'open'
  const data = open && selected ? state.conversations[selected] : undefined
  const folder = entry?.folder ?? selected ?? ''
  const history = !open && entry ? histories[folder] : undefined
  const conversation = data?.conversation ?? null
  const graph = data?.graph ?? (history ? { session_id: history.session_id, ...history.graph } : null)
  const robot = data ? data.robot : (history?.robot ?? null)
  const catalog = data?.catalog ?? history?.catalog ?? []
  const runId = graph?.run_id ?? null
  const columns = (selected && columnsOf[selected]) || { node: null, tab: 'conversation' as Tab }
  const node = columns.node
  const view = (selected && preferences.views[selected]) || {}
  // A closed conversation stands as the list says: no main agent, no simulation.
  const status: Status | null =
    conversation?.status ??
    (entry ? { title: entry.title, agent_status: 'closed', permission_mode: 'ask', run_id: runId, run: null, simulation: null, launch: entry.launch } : null)
  const launch = status?.launch ?? null
  const sceneText = launchText(launch, robots)
  // A folder renamed by hand does not open (web/hub.py `open`); it can still be read.
  const canOpen = !!entry && folder === entry.session_id

  // The conversation on screen, and the node looked at in it, for the server to send more of.
  useEffect(() => {
    watch(open ? selected : null, open && node && runId && selected ? [selected, runId, node] : null)
  }, [watch, open, selected, node, runId])

  // A conversation that is not open is read from its traces and files whenever it is chosen.
  useEffect(() => {
    if (!entry || open || entry.phase === 'opening' || !folder) return
    let cancelled = false
    api
      .history(folder)
      .then((made) => !cancelled && setHistories((all) => ({ ...all, [folder]: made })))
      .catch((reason: Error) => !cancelled && notify(reason.message))
    return () => {
      cancelled = true
    }
  }, [folder, open, entry?.phase, entry?.updated_at, notify])

  useEffect(() => {
    if (open || !node || !runId || !folder) {
      setHistoryNode(null)
      return
    }
    let cancelled = false
    api
      .historyNode(folder, runId, node)
      .then((sent) => !cancelled && setHistoryNode({ key: `${folder}/${runId}/${node}`, transcript: transcriptOf(sent) }))
      .catch(() => undefined)
    return () => {
      cancelled = true
    }
  }, [open, node, runId, folder])

  const setColumns = (patch: Partial<{ node: string | null; tab: Tab }>) => {
    if (!selected) return
    setColumnsOf((all) => ({ ...all, [selected]: { ...(all[selected] ?? { node: null, tab: 'conversation' }), ...patch } }))
  }
  const setView = (patch: { left?: LeftView; camera?: string }) => {
    if (!selected) return
    setPreferences((value) => ({ ...value, views: { ...value.views, [selected]: { ...value.views[selected], ...patch } } }))
  }
  const selectNode = (nodeId: string | null) => setColumns(nodeId ? { node: nodeId, tab: 'node' } : { node: null, tab: 'conversation' })

  // -- what the user does ----------------------------------------------------------------------------------

  const act = async (work: Promise<unknown>): Promise<boolean> => {
    try {
      await work
      return true
    } catch (reason) {
      notify((reason as Error).message)
      return false
    }
  }

  const confirm = (confirmation: Confirmation) => setModal({ type: 'confirm', confirmation })

  const openConversation = async (sessionId: string, startRobot: boolean) => {
    setOpening(sessionId)
    select(sessionId)
    await act(api.open(sessionId, startRobot))
    setOpening(null)
  }

  const create = async (chosen: Launch | null) => {
    setModal(null)
    setCreating(true)
    select(null)
    try {
      const { session_id } = await api.create(chosen)
      select(session_id)
    } catch (reason) {
      notify((reason as Error).message)
    } finally {
      setCreating(false)
    }
  }

  const close = (session: SessionEntry) =>
    confirm({
      title: 'Close this conversation?',
      subject: displayTitle(session.title, session.request),
      text: 'Like quitting the TUI: its simulation stops and nothing more happens in it, but it is kept, and its open runs carry on when it is opened again.',
      action: 'Close conversation',
      run: () => void act(api.close(session.session_id!)),
    })

  const command = (session: SessionEntry, action: SessionCommand) => {
    const sessionId = session.session_id!
    if (action === 'rename') setModal({ type: 'rename', sessionId, title: session.title })
    else if (action === 'open') void openConversation(sessionId, true)
    else if (action === 'open-without-robot') void openConversation(sessionId, false)
    else if (action === 'close') close(session)
    else
      confirm({
        title: 'Delete this conversation?',
        subject: displayTitle(session.title, session.request),
        text: 'Its whole folder goes: the conversation, its runs and node logs, its robot recordings and images. This cannot be undone.',
        action: 'Confirm deletion',
        destructive: true,
        run: () => void act(api.remove(sessionId)).then((done) => done && selectedRef.current === sessionId && select(null)),
      })
  }

  const control = (action: 'interrupt' | 'pause' | 'resume' | 'stop', nodeId?: string) => {
    if (!selected) return
    const run = () =>
      void api
        .control(selected, action, nodeId)
        .then((result) => !result.done && notify(result.text, { warn: true }))
        .catch((reason: Error) => notify(reason.message))
    if (action !== 'stop') return run()
    confirm({
      title: nodeId ? `Stop ${nodeId}?` : 'Stop the run?',
      subject: nodeId,
      text: nodeId
        ? 'The node ends as stopped: nodes waiting for one of its outcomes will not start from it. The main agent hears of it.'
        : 'Every node stops and the run ends as stopped. A run does not start again; the main agent can start a new one.',
      action: 'Stop',
      destructive: true,
      run,
    })
  }

  const nodeAction = (nodeId: string, action: NodeAction) => {
    if (action === 'mention') {
      setColumns({ tab: 'conversation' })
      window.setTimeout(() => composer.current?.mention(nodeId), 30)
    } else if (action === 'open') {
      // Large, and in the column beside: the column's node is the one whose conversation comes live.
      setColumns({ node: nodeId, tab: 'node' })
      setModal({ type: 'node', nodeId })
    } else control(action, nodeId)
  }

  const permissions = (mode: 'ask' | 'full') => {
    if (!selected) return
    if (mode === 'ask') return void act(api.permissions(selected, mode))
    confirm({
      title: 'Give full access?',
      text: 'Every call then runs without asking you, robot actions and commits of nodes that act on the world included. A call waiting for your approval is allowed.',
      action: 'Full access',
      destructive: true,
      run: () => void act(api.permissions(selected, mode)),
    })
  }

  const decide = (callId: string, decision: 'once' | 'always' | 'deny') => {
    if (selected) void act(api.approve(selected, callId, decision))
  }

  const robotAction = (action: 'start' | 'reset') => {
    if (!selected) return
    if (action === 'start') return void act(api.robot(selected, 'start'))
    confirm({
      title: 'Reset the scene?',
      subject: sceneText,
      text: 'Its simulation stops and starts over from the scene this conversation began in. Unfinished actions fail, and nodes holding an arm must take it again.',
      action: 'Confirm reset',
      destructive: true,
      run: () => void act(api.robot(selected, 'reset')),
    })
  }

  // -- what is shown ----------------------------------------------------------------------------------------

  const main = data?.main ?? (history ? transcriptOf(history.transcript) : emptyTranscript())
  const working = status?.agent_status === 'working'
  const run = status?.run ?? null
  const runOpen = !!run && !['finished', 'stopped', 'closed'].includes(run.status)
  const simulation = status?.simulation ?? null
  const turns = main.order.filter((key) => main.entries.get(key)?.role === 'user').length
  const approvals = Object.keys(conversation?.approvals ?? {}).length
  const nodeTranscript = open
    ? state.node && state.node.key === `${selected}/${runId}/${node}`
      ? state.node.transcript
      : emptyTranscript()
    : historyNode && historyNode.key === `${folder}/${runId}/${node}`
      ? historyNode.transcript
      : emptyTranscript()
  const question = node ? (conversation?.questions.find((q) => q.node_id === node)?.question ?? null) : null
  const standingNow = entry ? standing(entry) : null
  const readable = entry && selected && entry.phase !== 'opening' && (open || history)

  const exportConversation = () => {
    const lines = main.order
      .map((key) => main.entries.get(key))
      .filter((item): item is Entry => !!item)
      .map((item) =>
        item.role === 'call'
          ? `TOOL · ${item.tool}\n${JSON.stringify(item.arguments, null, 2)}\n${item.result?.content ?? ''}`
          : `${item.role.toUpperCase()}\n${item.text ?? item.heading ?? ''}`,
      )
    const url = URL.createObjectURL(new Blob([lines.join('\n\n')], { type: 'text/markdown' }))
    const link = document.createElement('a')
    link.href = url
    link.download = `${folder}.md`
    link.click()
    window.setTimeout(() => URL.revokeObjectURL(url), 1000)
  }

  return (
    <div className="app-shell">
      <Sidebar
        sessions={state.sessions}
        selected={selected}
        connected={state.connected}
        collapsed={preferences.collapsed}
        onSelect={select}
        onNew={() => setModal({ type: 'picker' })}
        onCollapse={() => setPreferences((value) => ({ ...value, collapsed: !value.collapsed }))}
        onSettings={() => setModal({ type: 'settings' })}
        onCommand={command}
      />
      <main className="workspace">
        <header className="workspace-header">
          <div className="workspace-title">
            <h1 title={entry ? displayTitle(entry.title, entry.request) : undefined}>
              {entry ? displayTitle(entry.title, entry.request) : creating ? 'New conversation' : 'EMERGE Policy'}
            </h1>
            <div className="header-meta">
              {standingNow && (
                <span className="instance-status">
                  <i className={`status-dot ${standingNow.dot}`} />
                  {opening === selected ? 'Starting' : standingNow.label}
                </span>
              )}
              <span>{entry ? (launch ? `Robot workspace · ${sceneText}` : 'Workspace · no robot') : 'Your robot workspace'}</span>
            </div>
          </div>
          <div className="header-actions">
            <span className="active-count">
              {state.openCount} / {state.limit} conversations
            </span>
            {entry && selected && (
              <button className="icon-button" aria-label="Logs and files" title="Logs and files" onClick={() => setModal({ type: 'files', folder, sessionId: selected })}>
                <FileText size={17} />
              </button>
            )}
            {entry && !open && entry.phase !== 'opening' && (
              <button
                className="button primary"
                disabled={!!opening || !canOpen || !state.connected}
                onClick={() => void openConversation(entry.session_id!, true)}
              >
                {opening === entry.session_id ? <LoaderCircle size={15} className="spin" /> : <Play size={15} />}
                Open conversation
              </button>
            )}
            {entry && entry.session_id && entry.phase !== 'opening' && (
              <details className="menu scene-menu">
                <summary className="button secondary">
                  <Settings2 size={15} />
                  <span>Scene controls</span>
                  <ChevronDown size={13} />
                </summary>
                <div className="menu-popover" onClick={(event) => event.currentTarget.closest('details')?.removeAttribute('open')}>
                  {open ? (
                    <>
                      {run && (run.status === 'running' || run.paused) && (
                        <button disabled={!state.connected} onClick={() => control(run.paused ? 'resume' : 'pause')}>
                          {run.paused ? <Play size={15} /> : <Pause size={15} />}
                          {run.paused ? 'Resume run' : 'Pause run'}
                        </button>
                      )}
                      <button disabled={!runOpen || !state.connected} onClick={() => control('stop')}>
                        <Square size={14} />
                        Stop run
                      </button>
                      <hr />
                      <button disabled={!launch || !state.connected} onClick={() => robotAction('reset')}>
                        <RotateCcw size={15} />
                        Reset scene
                      </button>
                      {launch && (!simulation || simulation.phase === 'exited') && (
                        <button disabled={!state.connected} onClick={() => robotAction('start')}>
                          <Box size={15} />
                          Start scene
                        </button>
                      )}
                      <hr />
                      <button disabled={!state.connected} onClick={() => close(entry)}>
                        <Power size={15} />
                        Close conversation
                      </button>
                    </>
                  ) : (
                    <>
                      {entry.launch && (
                        <button
                          disabled={!state.connected || !canOpen}
                          onClick={() => void openConversation(entry.session_id!, false)}
                        >
                          <FolderOpen size={15} />
                          Open without its scene
                        </button>
                      )}
                      <hr />
                      <button className="danger" disabled={!state.connected} onClick={() => command(entry, 'delete')}>
                        <Trash2 size={15} />
                        Delete conversation
                      </button>
                    </>
                  )}
                </div>
              </details>
            )}
          </div>
        </header>
        {!state.connected && (
          <div className="notice" role="status">
            <LoaderCircle className="spin" size={15} />
            Connecting to the EMERGE server. Conversations continue on the server.
          </div>
        )}
        {entry?.error && !open && selected && (
          <div className="notice" role="status">
            <CircleHelp size={16} />
            <span>Its process stopped unexpectedly: {entry.error}</span>
            <button className="button" onClick={() => setModal({ type: 'files', folder, sessionId: selected })}>
              Read its output
            </button>
          </div>
        )}
        {entry && entry.session_id && folder !== entry.session_id && (
          <div className="notice" role="status">
            <CircleHelp size={16} />
            <span title={`A conversation opens from the folder named by its id, ${entry.session_id}.`}>
              Read only: its folder was renamed to sessions/{folder}. Rename it back to its id to open it.
            </span>
          </div>
        )}
        {notices.map((notice) => (
          <div key={notice.id} className={`notice ${notice.warn ? 'warn' : ''}`} role="status">
            <CircleHelp size={16} />
            <span>{notice.text}</span>
            {notice.action && (
              <button
                className="button"
                onClick={() => {
                  notice.action?.run()
                  dismiss(notice.id)
                }}
              >
                {notice.action.label}
              </button>
            )}
            <button className="icon-button" aria-label="Dismiss notice" onClick={() => dismiss(notice.id)}>
              <X size={15} />
            </button>
          </div>
        ))}
        {readable && selected && entry ? (
          <>
            <div className="workspace-panels" ref={panels} style={{ '--scene-ratio': `${preferences.ratio}%` } as CSSProperties}>
              <ScenePanel
                key={selected}
                sessionId={selected}
                folder={folder}
                sceneText={sceneText}
                view={view.left ?? 'graph'}
                onView={(left) => setView({ left })}
                open={open}
                conversation={conversation}
                status={status}
                graph={graph}
                catalog={catalog}
                robot={robot}
                pulses={state.pulses}
                offset={state.offset}
                selected={node}
                camera={view.camera}
                onCamera={(camera) => setView({ camera })}
                onSelect={selectNode}
                onAction={nodeAction}
                onDecide={decide}
                onStart={() => robotAction('start')}
                onOpen={() => void openConversation(selected, true)}
                onError={notify}
                onImage={(url, caption) => setShown({ kind: 'image', url, caption })}
              />
              <div
                className="panel-divider"
                role="separator"
                aria-label="Resize the graph and the conversation"
                aria-orientation="vertical"
                aria-valuemin={40}
                aria-valuemax={78}
                aria-valuenow={Math.round(preferences.ratio)}
                tabIndex={0}
                onPointerDown={(event) => {
                  event.currentTarget.setPointerCapture(event.pointerId)
                  event.currentTarget.dataset.dragging = 'true'
                }}
                onPointerMove={(event) => {
                  if (event.currentTarget.dataset.dragging !== 'true') return
                  const rect = panels.current!.getBoundingClientRect()
                  const ratio = Math.min(78, Math.max(40, ((event.clientX - rect.left) / rect.width) * 100))
                  setPreferences((value) => ({ ...value, ratio }))
                }}
                onPointerUp={(event) => event.currentTarget.releasePointerCapture(event.pointerId)}
                onLostPointerCapture={(event) => {
                  delete event.currentTarget.dataset.dragging
                }}
                onKeyDown={(event) => {
                  if (['ArrowLeft', 'ArrowRight'].includes(event.key)) {
                    event.preventDefault()
                    const step = event.key === 'ArrowLeft' ? -2 : 2
                    setPreferences((value) => ({ ...value, ratio: Math.min(78, Math.max(40, value.ratio + step)) }))
                  }
                }}
              >
                <span />
              </div>
              <section className="conversation" aria-label="Conversation, nodes and robot">
                <header className="conversation-header">
                  <nav className="panel-tabs">
                    <button className={columns.tab === 'conversation' ? 'active' : ''} onClick={() => setColumns({ tab: 'conversation' })}>
                      Conversation
                      {approvals > 0 && <span className="tab-count">{approvals}</span>}
                    </button>
                    {node && (
                      <button className={columns.tab === 'node' ? 'active' : ''} onClick={() => setColumns({ tab: 'node' })} title={node}>
                        {node}
                      </button>
                    )}
                    {launch && (
                      <button className={columns.tab === 'robot' ? 'active' : ''} onClick={() => setColumns({ tab: 'robot' })}>
                        Robot
                      </button>
                    )}
                  </nav>
                  <span className="muted">
                    {turns} turn{turns === 1 ? '' : 's'}
                  </span>
                </header>
                <div className="panel-body">
                  {columns.tab === 'conversation' && (
                    <Transcript
                      transcript={main}
                      folder={folder}
                      speaker={null}
                      welcome={
                        <div className="chat-welcome">
                          <span className="brand-mark">
                            <img src="/emerge-logo.png" alt="" />
                          </span>
                          <h2>What should the robots do?</h2>
                          <p>Send a message below. The main agent draws the work as a graph beside it, and runs it node by node.</p>
                        </div>
                      }
                      footer={
                        working ? (
                          <p className="working-line">
                            <LoaderCircle size={14} className="spin" />
                            The main agent is working…
                          </p>
                        ) : null
                      }
                      onNode={selectNode}
                      onImage={(url, caption) => setShown({ kind: 'image', url, caption })}
                    />
                  )}
                  {columns.tab === 'node' && node && (
                    <NodePanel
                      sessionId={selected}
                      folder={folder}
                      nodeId={node}
                      live={open}
                      graph={graph}
                      catalog={catalog}
                      transcript={nodeTranscript}
                      question={question}
                      offset={state.offset}
                      onAction={(action) => nodeAction(node, action)}
                      onNode={selectNode}
                      onExpand={() => setModal({ type: 'node', nodeId: node })}
                      onImage={(url, caption) => setShown({ kind: 'image', url, caption })}
                    />
                  )}
                  {columns.tab === 'robot' && (
                    <RobotDetails
                      folder={folder}
                      sceneText={sceneText}
                      robot={robot}
                      status={status}
                      open={open}
                      onNode={selectNode}
                      onVideo={(url, caption) => setShown({ kind: 'video', url, caption })}
                    />
                  )}
                </div>
              </section>
            </div>
            <Composer
              ref={composer}
              sessionId={selected}
              open={open}
              working={working}
              turnStartedAt={conversation?.turn_started_at ?? null}
              permission={status?.permission_mode ?? 'ask'}
              approvals={conversation?.approvals ?? {}}
              graph={graph}
              usage={conversation?.usage ?? null}
              model={conversation?.model ?? ''}
              offset={state.offset}
              onSend={(text) => act(api.send(selected, text))}
              onInterrupt={() => control('interrupt')}
              onPermissions={permissions}
              onDecide={decide}
              canOpen={canOpen}
              onOpen={() => void openConversation(selected, true)}
            />
          </>
        ) : creating || entry ? (
          <div className="workspace-empty">
            <LoaderCircle className="spin" size={28} />
            <h2>{creating ? 'Starting a conversation.' : 'Opening the conversation.'}</h2>
            <p>{creating ? 'Checking the model, then starting its own scene and workspace.' : 'Reading it back as it was left.'}</p>
          </div>
        ) : (
          <div className="workspace-empty">
            <img src="/emerge-logo.png" alt="" />
            <span className="eyebrow">A ROBOT MIND EMERGES</span>
            <h2>Start with a conversation.</h2>
            <p>Each conversation runs its own main agent, graph and scene, up to ten side by side, live while you look at another.</p>
            <button className="button primary" disabled={!state.connected} onClick={() => setModal({ type: 'picker' })}>
              <Plus size={17} />
              New conversation
              <ArrowUpRight size={16} />
            </button>
          </div>
        )}
      </main>

      {modal?.type === 'picker' && (
        <NewConversation atCapacity={state.openCount >= state.limit} onCreate={(chosen) => void create(chosen)} onClose={() => setModal(null)} />
      )}
      {modal?.type === 'confirm' && (
        <Dialog title={modal.confirmation.title} onClose={() => setModal(null)}>
          {modal.confirmation.subject && <p className="confirm-title">{modal.confirmation.subject}</p>}
          <p className="dialog-description">{modal.confirmation.text}</p>
          <footer className="dialog-footer">
            <button className="button secondary" onClick={() => setModal(null)}>
              Cancel
            </button>
            <button
              className={`button ${modal.confirmation.destructive ? 'destructive' : 'primary'}`}
              onClick={() => {
                modal.confirmation.run()
                setModal(null)
              }}
            >
              {modal.confirmation.action}
            </button>
          </footer>
        </Dialog>
      )}
      {modal?.type === 'rename' && (
        <Dialog title="Rename conversation" onClose={() => setModal(null)}>
          <form
            onSubmit={async (event) => {
              event.preventDefault()
              if (await act(api.rename(modal.sessionId, modal.title.trim()))) setModal(null)
            }}
          >
            <label className="form-label">
              Conversation name
              <input autoFocus maxLength={200} value={modal.title} onChange={(event) => setModal({ ...modal, title: event.target.value })} />
            </label>
            <footer className="dialog-footer">
              <button type="button" className="button secondary" onClick={() => setModal(null)}>
                Cancel
              </button>
              <button className="button primary" disabled={!modal.title.trim()}>
                Save
              </button>
            </footer>
          </form>
        </Dialog>
      )}
      {modal?.type === 'settings' && (
        <Dialog title="Settings" onClose={() => setModal(null)}>
          <section className="settings-section">
            <h3>
              <Monitor size={17} />
              Appearance
            </h3>
            <div className="settings-row">
              <span>Theme</span>
              <select
                value={preferences.theme}
                onChange={(event) => setPreferences((value) => ({ ...value, theme: event.target.value as Preferences['theme'] }))}
              >
                <option value="system">System</option>
                <option value="light">Light</option>
                <option value="dark">Dark</option>
              </select>
            </div>
            <div className="settings-row">
              <span>Notify me when a conversation needs me</span>
              <input
                type="checkbox"
                checked={preferences.notify}
                onChange={async (event) => {
                  const wanted = event.target.checked
                  if (wanted && 'Notification' in window && Notification.permission !== 'granted') await Notification.requestPermission()
                  setPreferences((value) => ({ ...value, notify: wanted && 'Notification' in window && Notification.permission === 'granted' }))
                }}
              />
            </div>
          </section>
          <section className="settings-section">
            <h3>Runtime</h3>
            <p className="muted">
              Workspace: {state.workspace}
              <br />
              Conversations open: {state.openCount} of {state.limit}
              {conversation && (
                <>
                  <br />
                  Model: {conversation.model}
                  <br />
                  Process output: {conversation.log}
                </>
              )}
            </p>
          </section>
          <section className="settings-section">
            <h3>Model services</h3>
            {!Object.keys(state.services).length && (
              <p className="muted">Not started by this server: it runs with --no-model-services, or none are configured.</p>
            )}
            {Object.entries(state.services).map(([name, service]) => (
              <div className="settings-row" key={name}>
                <span>
                  <i className={`status-dot ${service.phase === 'ready' ? '' : service.phase === 'starting' ? 'waiting' : 'failed'}`} /> {name}
                </span>
                <span className="muted">
                  {service.phase}
                  {service.detail ? ` · ${service.detail}` : ''}
                </span>
              </div>
            ))}
          </section>
        </Dialog>
      )}
      {modal?.type === 'files' && (
        <LogsAndFiles
          folder={modal.folder}
          sessionId={modal.sessionId}
          now={now}
          onExport={exportConversation}
          onImage={(url, caption) => setShown({ kind: 'image', url, caption })}
          onClose={() => setModal(null)}
        />
      )}
      {modal?.type === 'node' && selected && (
        <Dialog title={`${modal.nodeId} · conversation`} onClose={() => setModal(null)} wide className="node-conversation">
          <p className="dialog-description">
            {graph?.values?.graph.nodes[modal.nodeId]?.description ?? ''}
            {graph?.values?.nodes[modal.nodeId] ? ` · ${graph.values.nodes[modal.nodeId].state}` : ''}
          </p>
          <Transcript
            transcript={node === modal.nodeId ? nodeTranscript : emptyTranscript()}
            folder={folder}
            runId={runId}
            speaker={modal.nodeId}
            welcome={<p className="empty-small">Nothing from {modal.nodeId} yet.</p>}
            onNode={(nodeId) => {
              setColumns({ node: nodeId, tab: 'node' })
              setModal({ type: 'node', nodeId })
            }}
            onImage={(url, caption) => setShown({ kind: 'image', url, caption })}
            embedded
          />
        </Dialog>
      )}
      {shown && <Lightbox shown={shown} onClose={() => setShown(null)} />}
    </div>
  )
}

// The 1.0 workspace's "Logs and artifacts": the logs a conversation writes, its folder, and its conversation to keep.
function LogsAndFiles({
  folder,
  sessionId,
  now,
  onExport,
  onImage,
  onClose,
}: {
  folder: string
  sessionId: string
  now: number
  onExport: () => void
  onImage: (url: string, caption: string) => void
  onClose: () => void
}) {
  const [log, setLog] = useState<string | null>(null)
  const [path, setPath] = useState<string | null>(null)
  return (
    <Dialog title="Logs and files" onClose={onClose} wide>
      <div className="log-controls">
        <button
          className="button secondary"
          onClick={() => {
            setPath(null)
            api
              .workerLog(sessionId)
              .then((value) => setLog(value.text || 'No output yet.'))
              .catch((reason: Error) => setLog(reason.message))
          }}
        >
          Conversation process
        </button>
        <button className="button secondary" onClick={() => (setLog(null), setPath('robot/simulation.log'))}>
          Simulation log
        </button>
        <button className="button secondary" onClick={() => (setLog(null), setPath('trace.jsonl'))}>
          Conversation trace
        </button>
        <button className="button secondary" onClick={onExport}>
          <Download size={15} />
          Export conversation
        </button>
      </div>
      {log !== null && (
        <pre className="log-view" style={{ marginTop: 14 }}>
          {log}
        </pre>
      )}
      {path && <FileView folder={folder} path={path} onImage={onImage} />}
      <div style={{ marginTop: 18 }}>
        <Files folder={folder} root="" now={now} onImage={onImage} />
      </div>
    </Dialog>
  )
}
