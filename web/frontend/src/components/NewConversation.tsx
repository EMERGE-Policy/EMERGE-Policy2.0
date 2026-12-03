// A new conversation, chosen the way the 1.0 workspace chose a scene: search, a group (a task) on the left, its
// scenes on the right, or no robot at all.

import { useEffect, useMemo, useState } from 'react'
import { ArrowUpRight, Box, Check, MessagesSquare, Search } from 'lucide-react'
import { api } from '../api'
import type { Launch, RobotChoice } from '../types'
import Dialog from './Dialog'

const ALL = 'All scenes'
const NO_ROBOT = 'No robot'
// The most scenes listed at once: an environment can have thousands; a search or a task narrows them.
const SHOWN = 200

interface Choice {
  key: string
  group: string
  title: string
  detail: string
  launch: Launch | null
}

export default function NewConversation({
  atCapacity,
  onCreate,
  onClose,
}: {
  atCapacity: boolean
  onCreate: (launch: Launch | null) => void
  onClose: () => void
}) {
  const [robots, setRobots] = useState<RobotChoice[] | null>(null)
  const [error, setError] = useState('')
  const [group, setGroup] = useState(ALL)
  const [query, setQuery] = useState('')
  const [selected, setSelected] = useState('')

  useEffect(() => {
    api
      .robots()
      .then(setRobots)
      .catch((reason: Error) => setError(reason.message))
  }, [])

  const choices = useMemo<Choice[]>(() => {
    const scenes = (robots ?? []).flatMap((robot) =>
      robot.scenes.map((scene, index) => ({
        key: `${robot.driver}:${scene.group}:${index}`,
        group: scene.group,
        title: `${scene.group.replace(/_/g, ' ')} · ${scene.name}`,
        detail: Object.entries(scene.config)
          .map(([key, value]) => `${key} ${value}`)
          .join(' · '),
        launch: { driver: robot.driver, config: scene.config },
      })),
    )
    const alone = { key: NO_ROBOT, group: NO_ROBOT, title: 'The main agent alone', detail: 'No simulation: plan, talk and draw graphs.', launch: null }
    return [alone, ...scenes]
  }, [robots])

  const groups = useMemo(() => [ALL, NO_ROBOT, ...new Set(choices.filter((c) => c.launch).map((c) => c.group))], [choices])
  const lowered = query.trim().toLowerCase()
  const filtered = choices.filter(
    (choice) => (group === ALL || choice.group === group) && `${choice.title} ${choice.detail}`.toLowerCase().includes(lowered),
  )
  const chosen = choices.find((choice) => choice.key === selected)

  return (
    <Dialog title="Start a new conversation" onClose={onClose} wide>
      <p className="muted dialog-description">
        Each conversation has its own main agent, graph and workspace, and its own simulation when it has a robot.
      </p>
      <label className="search-field scene-search">
        <Search size={17} />
        <input autoFocus placeholder="Search by task or scene" value={query} onChange={(event) => setQuery(event.target.value)} />
      </label>
      <div className="scene-picker-body">
        <nav className="scene-groups" aria-label="Tasks">
          {groups.map((name) => (
            <button key={name} className={group === name ? 'selected' : ''} onClick={() => setGroup(name)}>
              {name === ALL || name === NO_ROBOT ? name : name.replace(/_/g, ' ')}
              <span>{name === ALL ? choices.length : choices.filter((choice) => choice.group === name).length}</span>
            </button>
          ))}
        </nav>
        <div className="scene-options">
          {!robots && !error && <div className="empty-small">Reading the environments…</div>}
          {filtered.slice(0, SHOWN).map((choice) => (
            <button
              key={choice.key}
              className={`scene-option ${selected === choice.key ? 'selected' : ''}`}
              onClick={() => setSelected(choice.key)}
              onDoubleClick={() => !atCapacity && onCreate(choice.launch)}
              aria-pressed={selected === choice.key}
            >
              <span className="scene-option-icon">{choice.launch ? <Box size={20} /> : <MessagesSquare size={20} />}</span>
              <span>
                <strong>{choice.title.charAt(0).toUpperCase() + choice.title.slice(1)}</strong>
                <small>{choice.detail}</small>
                <em>{choice.launch ? choice.launch.driver : 'no robot'}</em>
              </span>
              {selected === choice.key ? <Check size={18} /> : <ArrowUpRight size={16} />}
            </button>
          ))}
          {robots && !filtered.length && <div className="empty-small">No matching scenes. Try another search.</div>}
          {filtered.length > SHOWN && (
            <div className="empty-small">
              Showing {SHOWN} of {filtered.length}. Search, or pick a task on the left.
            </div>
          )}
        </div>
      </div>
      <div className="scene-selection">
        <span className="eyebrow">{chosen ? 'Selected' : 'Environments'}</span>
        <p>
          {chosen
            ? chosen.launch
              ? `${chosen.launch.driver} · ${JSON.stringify(chosen.launch.config)}`
              : 'A conversation without a robot.'
            : error || `${choices.length - 1} scenes available from the installed environments.`}
        </p>
      </div>
      {atCapacity && <p className="warning-note">All 10 conversation slots are taken. Close one before starting another.</p>}
      <footer className="dialog-footer">
        <button className="button secondary" onClick={onClose}>
          Cancel
        </button>
        <button className="button primary" disabled={!chosen || atCapacity} onClick={() => chosen && onCreate(chosen.launch)}>
          Create and start
          <ArrowUpRight size={16} />
        </button>
      </footer>
    </Dialog>
  )
}
