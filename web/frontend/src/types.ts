// What the server sends (web/feed.py) and answers (web/app.py), as the page reads it.

export interface Launch {
  driver: string
  config: Record<string, unknown>
}

export interface Run {
  run_id: string
  graph_version: number
  status: string
  paused: boolean
  started_at: number
  finished_at: number | null
}

export type SimulationPhase = 'starting' | 'running' | 'exited' | 'resetting'

export interface Simulation {
  driver: string
  config: Record<string, unknown>
  phase: SimulationPhase
  exit_code: number | null
  tick: number | null
}

export interface Status {
  title: string
  agent_status: string
  permission_mode: 'ask' | 'full'
  run_id: string | null
  run: Run | null
  simulation: Simulation | null
  launch: Launch | null
}

export interface SessionEntry {
  session_id: string | null
  // Its folder under sessions/: its id, unless the folder was renamed by hand.
  folder?: string
  title: string
  status?: string
  created_at?: number
  updated_at?: number
  runs?: { run_id: string; status: string }[]
  current_run_id?: string | null
  launch: Launch | null
  open: boolean
  error?: string | null
  phase?: 'opening' | 'open' | 'closing'
  agent_status?: string
  run?: Run | null
  simulation?: Simulation | null
  approvals?: number
  questions?: number
  // Nodes of its current run running now.
  running?: number
  // What the user first asked in it: its name while it has no title.
  request?: string | null
}

export interface Usage {
  input: number
  output: number
  total: number
  cached: number
}

export interface Approval {
  tool: string
  text: string
  time: number
}

export interface Question {
  ask_id: string
  node_id: string
  question: string
}

export interface ConversationState {
  session_id: string
  title: string
  model: string
  phase: string
  status: Status
  turn_started_at: number | null
  approvals: Record<string, Approval>
  questions: Question[]
  usage: Usage
  recent: string[]
  log: string
}

export interface StartCondition {
  all_of: Record<string, string>
}

export interface SpecNode {
  type: string
  code?: string
  description?: string
  params?: Record<string, unknown>
  connected?: string[]
  start_when?: { any_of: StartCondition[] }
}

export interface GraphSpec {
  format?: string
  graph_version?: number
  nodes: Record<string, SpecNode>
}

export interface NodeState {
  instance_id: string
  state: string
  outcome: string | null
  reason: string
  error: string | null
}

export interface NodeActivity {
  instance_id: string | null
  started_at: number | null
  ended_at: number | null
  doing: { kind: 'model' | 'tool'; tool?: string; arguments?: string; since: number } | null
  last: { tool: string; is_error: boolean; time: number } | null
  waiting: number
  // Every instance it had, oldest first.
  instances: { instance_id: string; started_at: number | null; ended_at: number | null; state: string; outcome: string | null }[]
}

export interface GraphDiff {
  nodes: {
    added: string[]
    removed: string[]
    modified: { node: string; fields: string[] }[]
    replaced: { node: string }[]
  }
  connections: {
    added: { node: string; peer: string }[]
    removed: { node: string; peer: string }[]
  }
}

export interface GraphFileStatus {
  path: string
  exists: boolean
  current_version: number
  file_version: number | null
  has_changes: boolean
  stale: boolean
  error?: string | null
  diff?: GraphDiff | null
}

export interface Draft {
  run_id: string
  status: GraphFileStatus
  draft: GraphSpec | null
}

export interface GraphValues {
  graph_version: number
  graph: GraphSpec
  nodes: Record<string, NodeState>
}

// One piece of content a node wrote, as a message carries it: under runs/<run>/nodes/<producer>/<producer_instance>/
// <folder>/<key>/ in the conversation's folder.
export interface Ref {
  producer: string
  producer_instance: string
  folder: string
  key: string
}

export interface Commit {
  version: number
  time: number
  // What the main agent said last before it: what it meant the stage to do.
  said: string | null
}

export interface GraphMessage {
  session_id: string
  run_id: string | null
  run_status: string
  run_started_at: number | null
  // The main agent's turns in the run: [start, end], end null while one goes on.
  turns: [number | null, number | null][]
  // Each version of the graph as committed.
  commits: Commit[]
  // Each message a node sent another: [time, sender, receiver, refs].
  messages: [number, string, string, Ref[]][]
  values: GraphValues | null
  nodes: Record<string, NodeActivity>
  usage: Record<string, Usage>
  // Each node's current instance's folder, relative to the conversation's: its node.log and what it made.
  folders: Record<string, string>
  draft: Draft | null
}

export interface CatalogEntry {
  name: string
  description: string
  acts_on_environment: boolean
  outcomes: string[]
  params_schema: unknown
  request_schema: unknown
  locator: { version?: string | null } & Record<string, unknown>
}

// One entry of a transcript (emerge/runtime/transcript.py, tui/state.py), with its key.
export interface Entry {
  key: number
  role: string
  time: number | null
  text?: string
  streaming?: boolean
  queued?: boolean
  kind?: string
  // call
  call_id?: string
  tool?: string
  arguments?: Record<string, unknown>
  result?: ResultEntry | null
  // received, sent
  peer?: string
  what?: string
  data?: unknown
  refs?: Ref[]
  // log
  level?: string
  logger?: string
  message?: string
  // state, node
  state?: string
  node?: string
  outcome?: string | null
  reason?: string
  error?: string | null
  // fork
  question?: string
  answer?: string | null
  heading?: string
  body?: string
  payload?: unknown
}

export interface ResultEntry {
  call_id: string
  tool: string
  content: string
  images: string[]
  is_error: boolean
  time: number | null
}

// A conversation that is not open, as its traces and files tell it (web/app.py `history`).
export interface HistoryMessage {
  session_id: string
  transcript: { order: number[]; entries: Record<string, Entry> }
  graph: Omit<GraphMessage, 'session_id'>
  // The node types it is read with: those every conversation has.
  catalog: CatalogEntry[]
  robot: RobotView | null
}

export interface Pulse {
  session_id: string
  from?: string
  to?: string
  what?: string
  alert?: string
  text?: string
  title?: string
  time: number
}

export interface Camera {
  image: string
  tick: number
  live: boolean
  version?: number
}

export interface ArmAction {
  id: string
  run: string
  action_type: string
  parameters: Record<string, unknown>
  status: string
  started_at?: string | null
  finished_at?: string | null
  result?: string | null
  duration_ms?: number | null
}

export interface BodyView {
  arms: Record<string, string>
  cameras: Record<string, string>
  state: { tick: number; arms: Record<string, { joint_positions: number[]; ee_pose: number[]; gripper: number }> } | null
  actions: Record<string, { holder: { run: string; node: string } | null; action: ArmAction | null }>
  observation: { tick: number; images: Record<string, string> } | null
}

export interface RobotView {
  launch: Launch
  episode: {
    tick: number
    score: number | null
    success: boolean | null
    ended: boolean
    end_reason: string | null
    steps: number | null
    step_limit: number | null
  } | null
  bodies: Record<string, BodyView>
  cameras: Record<string, Camera>
  videos: { path: string; size: number }[]
  history: (ArmAction & { body: string; arm: string })[]
}

export interface RobotChoice {
  driver: string
  summary: string
  scenes: { group: string; name: string; config: Record<string, unknown> }[]
}

export interface FileEntry {
  name: string
  path: string
  dir: boolean
  size: number
  modified: number
}

export interface NodeDetail {
  node: {
    node_id: string
    instance_id: string
    type: string
    description: string
    state: string
    outcome: string | null
    reason: string
    error: string | null
    acts_on_environment: boolean
  }
  params: Record<string, unknown>
  code: string | null
  snapshot: unknown
  artifacts_dir: string
  replacements: { node: string; version: number; old_instance_id: string; new_instance_id: string; old_type: string; new_type: string }[]
  instances: {
    node_id: string
    instance_id: string
    state: string
    outcome: string | null
    reason: string
    error: string | null
    changed_at: number
  }[]
}
