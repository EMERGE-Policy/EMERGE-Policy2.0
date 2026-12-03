// The lifecycle states a node no longer leaves (emerge/runtime/state.py's terminal states).

export const ENDED = new Set(['finished', 'failed', 'stopped', 'skipped'])
