// Every conversation of the workspace, as the 1.0 workspace lists its instances: today's and earlier ones, each with
// how it stands, open ones live.

import { useState } from 'react'
import {
  Box,
  Check,
  FolderOpen,
  MoreHorizontal,
  PanelLeftClose,
  PanelLeftOpen,
  Pencil,
  Play,
  Plus,
  Power,
  Search,
  Settings,
  Trash2,
} from 'lucide-react'
import { displayTitle, standing } from '../presentation'
import type { SessionEntry } from '../types'

export type SessionCommand = 'rename' | 'open' | 'open-without-robot' | 'close' | 'delete'

export default function Sidebar({
  sessions,
  selected,
  connected,
  collapsed,
  onSelect,
  onNew,
  onCollapse,
  onSettings,
  onCommand,
}: {
  sessions: SessionEntry[]
  selected: string | null
  connected: boolean
  collapsed: boolean
  onSelect: (sessionId: string) => void
  onNew: () => void
  onCollapse: () => void
  onSettings: () => void
  onCommand: (session: SessionEntry, command: SessionCommand) => void
}) {
  const [query, setQuery] = useState('')
  const [filter, setFilter] = useState('all')
  const today = new Date().toDateString()
  const lowered = query.trim().toLowerCase()
  const filtered = sessions.filter(
    (session) =>
      (!lowered || `${session.title} ${session.session_id ?? ''} ${session.folder ?? ''}`.toLowerCase().includes(lowered)) &&
      (filter === 'all' || (filter === 'open' ? session.open : !session.open)),
  )
  return (
    <aside className={`sidebar ${collapsed ? 'collapsed' : ''}`} aria-label="Conversations">
      <div className="sidebar-brand">
        <img src="/emerge-logo.png" alt="EMERGE" />
        {!collapsed && <span>EMERGE</span>}
        <button
          className="icon-button"
          onClick={onCollapse}
          title={collapsed ? 'Expand sidebar' : 'Collapse sidebar'}
          aria-label={collapsed ? 'Expand sidebar' : 'Collapse sidebar'}
        >
          {collapsed ? <PanelLeftOpen size={18} /> : <PanelLeftClose size={18} />}
        </button>
      </div>
      <button className="new-instance" title="New conversation" aria-label="New conversation" onClick={onNew} disabled={!connected}>
        <Plus size={19} />
        {!collapsed && (
          <>
            <span>New conversation</span>
            <kbd aria-hidden="true">＋</kbd>
          </>
        )}
      </button>
      {!collapsed && (
        <>
          <label className="search-field">
            <Search size={16} />
            <input placeholder="Search conversations" value={query} onChange={(event) => setQuery(event.target.value)} />
          </label>
          <div className="sidebar-section">
            <span>Your workspace</span>
            <select aria-label="Filter conversations" value={filter} onChange={(event) => setFilter(event.target.value)}>
              <option value="all">All</option>
              <option value="open">Open</option>
              <option value="closed">Closed</option>
            </select>
          </div>
          <div className="instance-list">
            {['Open', 'Today', 'Earlier'].map((group) => {
              const items = filtered.filter((session) =>
                group === 'Open'
                  ? session.open
                  : !session.open && (new Date((session.updated_at ?? 0) * 1000).toDateString() === today ? 'Today' : 'Earlier') === group,
              )
              return (
                items.length > 0 && (
                  <section key={group}>
                    <h3>{group}</h3>
                    {items.map((session) => (
                      <Row
                        key={session.session_id ?? 'opening'}
                        session={session}
                        active={!!session.session_id && session.session_id === selected}
                        connected={connected}
                        onSelect={onSelect}
                        onCommand={onCommand}
                      />
                    ))}
                  </section>
                )
              )
            })}
            {!filtered.length && <p className="empty-small">No matching conversations</p>}
          </div>
          <div className="sidebar-note">
            <Check size={13} />
            <span>Each conversation runs on its own</span>
          </div>
        </>
      )}
      <footer className="sidebar-footer">
        <button onClick={onSettings} title="Settings" aria-label="Settings">
          <Settings size={18} />
          {!collapsed && <span>Settings</span>}
        </button>
        {!collapsed && <span className="connection-badge">{connected ? 'Connected' : 'Reconnecting'}</span>}
      </footer>
    </aside>
  )
}

function Row({
  session,
  active,
  connected,
  onSelect,
  onCommand,
}: {
  session: SessionEntry
  active: boolean
  connected: boolean
  onSelect: (sessionId: string) => void
  onCommand: (session: SessionEntry, command: SessionCommand) => void
}) {
  const { label, dot } = standing(session)
  const busy = session.phase === 'opening' || session.phase === 'closing'
  return (
    <div className={`instance-row ${active ? 'active' : ''}`}>
      <button className="instance-select" disabled={!session.session_id} onClick={() => session.session_id && onSelect(session.session_id)}>
        <Box size={17} />
        <span>
          <strong title={displayTitle(session.title, session.request)}>
            {session.phase === 'opening' ? 'New conversation' : displayTitle(session.title, session.request)}
          </strong>
          <small>
            <i className={`status-dot ${dot}`} />
            <span className="instance-meta">{label}</span>
          </small>
        </span>
      </button>
      {session.session_id && !busy && (
        <details className="menu instance-menu">
          <summary className="icon-button" aria-label={`Actions for ${displayTitle(session.title, session.request)}`}>
            <MoreHorizontal size={17} />
          </summary>
          <div className="menu-popover" onClick={(event) => event.currentTarget.closest('details')?.removeAttribute('open')}>
            {session.open ? (
              <>
                <button onClick={() => onCommand(session, 'rename')}>
                  <Pencil size={15} />
                  Rename
                </button>
                <hr />
                <button disabled={!connected} onClick={() => onCommand(session, 'close')}>
                  <Power size={15} />
                  Close conversation
                </button>
              </>
            ) : (
              <>
                <button disabled={!connected} onClick={() => onCommand(session, 'open')}>
                  <Play size={15} />
                  Open
                </button>
                {session.launch && (
                  <button disabled={!connected} onClick={() => onCommand(session, 'open-without-robot')}>
                    <FolderOpen size={15} />
                    Open without its scene
                  </button>
                )}
                <hr />
                <button className="danger" disabled={!connected} onClick={() => onCommand(session, 'delete')}>
                  <Trash2 size={15} />
                  Delete
                </button>
              </>
            )}
          </div>
        </details>
      )}
    </div>
  )
}
