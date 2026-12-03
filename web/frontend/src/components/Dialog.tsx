// A dialog as the 1.0 workspace opens them: the browser's own, modal, closed by Esc or a click outside.

import { useEffect, useRef, type ReactNode } from 'react'
import { X } from 'lucide-react'

export default function Dialog({
  title,
  children,
  onClose,
  wide = false,
  className = '',
}: {
  title: string
  children: ReactNode
  onClose: () => void
  wide?: boolean
  className?: string
}) {
  const ref = useRef<HTMLDialogElement>(null)
  useEffect(() => {
    const dialog = ref.current!
    const previous = document.activeElement as HTMLElement | null
    dialog.showModal()
    return () => {
      dialog.close()
      previous?.focus()
    }
  }, [])
  return (
    <dialog
      ref={ref}
      className={`dialog ${wide ? 'wide' : ''} ${className}`}
      aria-labelledby="dialog-title"
      onCancel={(event) => {
        event.preventDefault()
        onClose()
      }}
      onClick={(event) => {
        if (event.target === event.currentTarget) onClose()
      }}
    >
      <div className="dialog-inner">
        <header className="dialog-header">
          <h2 id="dialog-title">{title}</h2>
          <button className="icon-button" aria-label="Close dialog" onClick={onClose}>
            <X size={19} />
          </button>
        </header>
        {children}
      </div>
    </dialog>
  )
}

// An image or a video of the conversation, large.
export interface Shown {
  kind: 'image' | 'video'
  url: string
  caption: string
}

export function Lightbox({ shown, onClose }: { shown: Shown; onClose: () => void }) {
  return (
    <Dialog title={shown.caption} onClose={onClose} className="lightbox">
      {shown.kind === 'image' ? <img src={shown.url} alt={shown.caption} /> : <video src={shown.url} controls autoPlay />}
    </Dialog>
  )
}
