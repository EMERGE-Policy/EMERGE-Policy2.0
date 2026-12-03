// The images behind a ref a message carried (a grasp preview's picture): the files of its folder, listed once.

import { useEffect, useState } from 'react'
import { api, fileUrl } from './api'
import type { Ref } from './types'

const IMAGE = /\.(png|jpe?g|webp|gif)$/i
// What each ref's folder holds, by "<conversation folder>|<ref folder>": what a node wrote under a ref is not changed.
const listed = new Map<string, Promise<string[]>>()

export function refFolder(runId: string, ref: Ref) {
  return `runs/${runId}/nodes/${ref.producer}/${ref.producer_instance}/${ref.folder}/${ref.key}`
}

export function useRefImages(folder: string, runId: string | null, ref: Ref | null): string[] {
  const [urls, setUrls] = useState<string[]>([])
  const dir = runId && ref ? refFolder(runId, ref) : null
  useEffect(() => {
    setUrls([])
    if (!dir) return
    const key = `${folder}|${dir}`
    let images = listed.get(key)
    if (!images) {
      images = api
        .files(folder, dir)
        .then((listing) => listing.entries.filter((entry) => !entry.dir && IMAGE.test(entry.name)).map((entry) => entry.path))
        .catch(() => {
          // Not written yet, or gone: asked again next time.
          listed.delete(key)
          return []
        })
      listed.set(key, images)
    }
    let cancelled = false
    void images.then((paths) => !cancelled && setUrls(paths.map((path) => fileUrl(folder, path))))
    return () => {
      cancelled = true
    }
  }, [folder, dir])
  return urls
}
