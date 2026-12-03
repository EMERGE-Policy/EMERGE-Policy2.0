// The calls that act (web/app.py), and where the conversation's files are served.

import type { Entry, FileEntry, HistoryMessage, Launch, NodeDetail, RobotChoice } from './types'

async function call<T>(method: string, path: string, body?: unknown): Promise<T> {
  const response = await fetch(path, {
    method,
    headers: body === undefined ? undefined : { 'Content-Type': 'application/json' },
    body: body === undefined ? undefined : JSON.stringify(body),
  })
  if (!response.ok) {
    let detail = response.statusText
    try {
      const value = await response.json()
      detail = typeof value.detail === 'string' ? value.detail : JSON.stringify(value.detail)
    } catch {
      // Not JSON: the status says enough.
    }
    throw new Error(detail || `${response.status}`)
  }
  return (await response.json()) as T
}

const conversation = (id: string) => `/api/conversations/${encodeURIComponent(id)}`
const session = (id: string) => `/api/sessions/${encodeURIComponent(id)}`

export const api = {
  robots: () => call<RobotChoice[]>('GET', '/api/robots'),
  create: (launch: Launch | null) => call<{ session_id: string }>('POST', '/api/conversations', { launch }),
  open: (id: string, startRobot = true) =>
    call<{ session_id: string }>('POST', `${conversation(id)}/open`, { start_robot: startRobot }),
  close: (id: string) => call<null>('POST', `${conversation(id)}/close`),
  remove: (id: string) => call<null>('DELETE', conversation(id)),
  send: (id: string, text: string) => call<null>('POST', `${conversation(id)}/messages`, { text }),
  control: (id: string, action: 'interrupt' | 'pause' | 'resume' | 'stop', nodeId?: string) =>
    call<{ done: boolean; text: string }>('POST', `${conversation(id)}/control`, { action, node_id: nodeId ?? null }),
  permissions: (id: string, mode: 'ask' | 'full') => call<null>('POST', `${conversation(id)}/permissions`, { mode }),
  approve: (id: string, callId: string, decision: 'once' | 'always' | 'deny') =>
    call<null>('POST', `${conversation(id)}/approvals/${encodeURIComponent(callId)}`, { decision }),
  rename: (id: string, title: string) => call<null>('POST', `${conversation(id)}/rename`, { title }),
  robot: (id: string, action: 'start' | 'reset') => call<null>('POST', `${conversation(id)}/robot`, { action }),
  nodeDetail: (id: string, runId: string, nodeId: string) =>
    call<NodeDetail>('GET', `${conversation(id)}/runs/${encodeURIComponent(runId)}/nodes/${encodeURIComponent(nodeId)}`),
  files: (id: string, dir: string) =>
    call<{ dir: string; entries: FileEntry[] }>('GET', `${session(id)}/files?dir=${encodeURIComponent(dir)}`),
  text: (id: string, path: string) =>
    call<{ text: string; size: number; cut: boolean }>('GET', `${session(id)}/text?path=${encodeURIComponent(path)}`),
  history: (folder: string) => call<HistoryMessage>('GET', `${session(folder)}/history`),
  historyNode: (folder: string, runId: string, nodeId: string) =>
    call<{ order: number[]; entries: Record<string, Entry> }>(
      'GET',
      `${session(folder)}/history/node?run_id=${encodeURIComponent(runId)}&node_id=${encodeURIComponent(nodeId)}`,
    ),
  workerLog: (id: string) => call<{ text: string; size: number; cut: boolean }>('GET', `${session(id)}/worker-log`),
}

// A file of the conversation, relative to its folder (or absolute inside it); `version` makes a new URL when the
// file changed, so a live camera image is fetched again.
export function fileUrl(sessionId: string, path: string, options: { version?: number | string; download?: boolean } = {}) {
  let url = `${session(sessionId)}/file?path=${encodeURIComponent(path)}`
  if (options.version !== undefined) url += `&v=${options.version}`
  if (options.download) url += '&download=true'
  return url
}
