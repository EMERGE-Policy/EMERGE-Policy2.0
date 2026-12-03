// How conversations read in the list and the header, in the words of the 1.0 workspace.

import type { SessionEntry } from './types'

// A conversation's name as the list shows it, its first letter up: its title, else the first line of what the user
// first asked in it.
export function displayTitle(title: string, request?: string | null) {
  const text = title.trim() || (request ?? '').trim().split('\n')[0]
  return text ? text.charAt(0).toUpperCase() + text.slice(1) : 'Untitled conversation'
}

// How a conversation stands, in a few words, with the dot beside them: '' (green, live), busy (green, blinking),
// waiting (amber: it wants the user), off (grey), failed (red).
export function standing(session: SessionEntry): { label: string; dot: '' | 'busy' | 'waiting' | 'off' | 'failed' } {
  if (session.phase === 'opening') return { label: 'Starting', dot: 'busy' }
  if (session.phase === 'closing') return { label: 'Closing', dot: 'off' }
  if (!session.open) return session.error ? { label: 'Stopped unexpectedly', dot: 'failed' } : { label: 'Closed', dot: 'off' }
  if (session.approvals) return { label: 'Waiting for approval', dot: 'waiting' }
  if (session.agent_status === 'working') return { label: 'Agent working', dot: 'busy' }
  if (session.running) return { label: `Task running · ${session.running} node${session.running > 1 ? 's' : ''}`, dot: 'busy' }
  const phase = session.simulation?.phase
  if (phase === 'starting' || phase === 'resetting') return { label: 'Starting scene', dot: 'busy' }
  if (phase === 'exited') return { label: 'Scene stopped', dot: 'off' }
  return { label: session.launch ? 'Scene ready' : 'Ready', dot: '' }
}
