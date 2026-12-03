// A folder of a conversation and the file chosen in it: images and videos shown, text read from its end.

import { useCallback, useEffect, useState } from 'react'
import { ChevronRight, Download, File, FileImage, FileText, FileVideo, Folder, RefreshCw } from 'lucide-react'
import { api, fileUrl } from '../api'
import { ago, bytes } from '../format'
import type { FileEntry } from '../types'

const IMAGE = /\.(png|jpe?g|gif|webp|svg)$/i
const VIDEO = /\.(mp4|webm|mov)$/i

function kindOf(name: string): 'image' | 'video' | 'text' {
  return IMAGE.test(name) ? 'image' : VIDEO.test(name) ? 'video' : 'text'
}

export function Files({
  folder,
  root,
  initial = null,
  now,
  onImage,
}: {
  // The conversation's folder under sessions/.
  folder: string
  root: string
  // A file to show at once, relative to the conversation's folder.
  initial?: string | null
  now: number
  onImage: (url: string, caption: string) => void
}) {
  const [dir, setDir] = useState(root)
  const [entries, setEntries] = useState<FileEntry[]>([])
  const [error, setError] = useState('')
  const [chosen, setChosen] = useState<string | null>(initial)

  useEffect(() => {
    setDir(root)
    setChosen(initial)
  }, [root, initial, folder])

  const load = useCallback(() => {
    api
      .files(folder, dir)
      .then((listing) => {
        setEntries(listing.entries)
        setError('')
      })
      .catch((reason: Error) => setError(reason.message))
  }, [folder, dir])

  useEffect(load, [load])

  const parts = dir ? dir.split('/') : []
  return (
    <div>
      <div className="files-crumbs">
        <button onClick={() => setDir('')}>conversation</button>
        {parts.map((part, index) => (
          <span key={index} style={{ display: 'inline-flex', alignItems: 'center' }}>
            <ChevronRight size={13} className="muted" />
            <button onClick={() => setDir(parts.slice(0, index + 1).join('/'))}>{part}</button>
          </span>
        ))}
        <span style={{ flex: 1 }} />
        <button className="icon-button" aria-label="Read the folder again" onClick={load}>
          <RefreshCw size={15} />
        </button>
      </div>
      {error && <p className="error-text">{error}</p>}
      <div className="file-list">
        {entries.length === 0 && !error && <div className="empty-small">Empty folder.</div>}
        {entries.map((entry) => (
          <button
            key={entry.path}
            className={`file-row ${chosen === entry.path ? 'active' : ''}`}
            onClick={() => (entry.dir ? setDir(entry.path) : setChosen(entry.path))}
          >
            {entry.dir ? (
              <Folder size={15} />
            ) : kindOf(entry.name) === 'image' ? (
              <FileImage size={15} />
            ) : kindOf(entry.name) === 'video' ? (
              <FileVideo size={15} />
            ) : /\.(log|jsonl|json|md|txt)$/.test(entry.name) ? (
              <FileText size={15} />
            ) : (
              <File size={15} />
            )}
            <span>{entry.name}</span>
            <small>{entry.dir ? '' : bytes(entry.size)}</small>
            <small>{ago(entry.modified, now)}</small>
          </button>
        ))}
      </div>
      {chosen && <FileView folder={folder} path={chosen} onImage={onImage} />}
    </div>
  )
}

export function FileView({
  folder,
  path,
  onImage,
  live = false,
}: {
  folder: string
  path: string
  onImage: (url: string, caption: string) => void
  // Read again every two seconds: a log still being written.
  live?: boolean
}) {
  const kind = kindOf(path)
  const [text, setText] = useState<{ text: string; cut: boolean; size: number } | null>(null)
  const [error, setError] = useState('')
  const [round, setRound] = useState(0)

  useEffect(() => {
    if (kind !== 'text') return
    let cancelled = false
    api
      .text(folder, path)
      .then((value) => !cancelled && (setText(value), setError('')))
      .catch((reason: Error) => !cancelled && setError(reason.message))
    return () => {
      cancelled = true
    }
  }, [folder, path, kind, round])

  useEffect(() => {
    if (!live || kind !== 'text') return
    const timer = window.setInterval(() => setRound((value) => value + 1), 2000)
    return () => window.clearInterval(timer)
  }, [live, kind])

  const url = fileUrl(folder, path)
  let shown = text?.text ?? ''
  if (path.endsWith('.json') && text && !text.cut) {
    try {
      shown = JSON.stringify(JSON.parse(text.text), null, 2)
    } catch {
      // Not whole JSON (being written): shown as it is.
    }
  }
  return (
    <div className="file-view">
      <header>
        <span title={path}>{path}</span>
        {kind === 'text' && (
          <button className="icon-button" aria-label="Read it again" onClick={() => setRound(round + 1)}>
            <RefreshCw size={15} />
          </button>
        )}
        <a className="icon-button" href={fileUrl(folder, path, { download: true })} aria-label="Download">
          <Download size={15} />
        </a>
      </header>
      {kind === 'image' && (
        <button style={{ padding: 0 }} onClick={() => onImage(url, path)}>
          <img src={url} alt={path} />
        </button>
      )}
      {kind === 'video' && <video src={url} controls preload="metadata" />}
      {kind === 'text' && (
        <>
          {error && <p className="error-text">{error}</p>}
          {text?.cut && <p className="muted">The file is {bytes(text.size)}; its end is shown.</p>}
          <pre className="log-view">{shown}</pre>
        </>
      )}
    </div>
  )
}
