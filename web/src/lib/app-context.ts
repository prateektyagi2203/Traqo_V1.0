import { createContext, useContext } from 'react'

import type { StatusView } from '@/lib/api'

interface AppContextValue {
  status: StatusView | null
  reloadStatus: () => void
  onUnauthenticated: () => void
}

export const AppContext = createContext<AppContextValue>({ status: null, reloadStatus: () => {}, onUnauthenticated: () => {} })
export const useApp = () => useContext(AppContext)
