import { useQueryClient } from '@tanstack/react-query'
import { createContext, useCallback, useContext, useEffect, useMemo, useState } from 'react'
import type { ReactNode } from 'react'

import type { Me, TokenResponse } from '../types/api'
import { api, onSessionExpired, refreshSession, setAccessToken } from './api'

type AuthState =
  | { status: 'loading' }
  | { status: 'anonymous'; reason?: 'expired' }
  | { status: 'authenticated'; me: Me }

interface AuthContextValue {
  state: AuthState
  login: (email: string, password: string) => Promise<void>
  logout: () => Promise<void>
  reloadMe: () => Promise<void>
}

const AuthContext = createContext<AuthContextValue | null>(null)

export function AuthProvider({ children }: { children: ReactNode }) {
  const [state, setState] = useState<AuthState>({ status: 'loading' })
  const queryClient = useQueryClient()

  const loadMe = useCallback(async () => {
    const me = await api.get<Me>('/admin/v1/auth/me')
    setState({ status: 'authenticated', me })
  }, [])

  // Restore the session from the refresh cookie on first load.
  useEffect(() => {
    let cancelled = false
    void (async () => {
      const ok = await refreshSession()
      if (cancelled) return
      if (!ok) {
        setState({ status: 'anonymous' })
        return
      }
      try {
        await loadMe()
      } catch {
        if (!cancelled) setState({ status: 'anonymous' })
      }
    })()
    return () => {
      cancelled = true
    }
  }, [loadMe])

  useEffect(
    () =>
      onSessionExpired(() => {
        setAccessToken(null)
        queryClient.clear()
        setState({ status: 'anonymous', reason: 'expired' })
      }),
    [queryClient],
  )

  const login = useCallback(
    async (email: string, password: string) => {
      const tokens = await api.post<TokenResponse>('/admin/v1/auth/login', { email, password })
      setAccessToken(tokens.access_token)
      await loadMe()
    },
    [loadMe],
  )

  const logout = useCallback(async () => {
    try {
      await api.post('/admin/v1/auth/logout')
    } finally {
      setAccessToken(null)
      queryClient.clear()
      setState({ status: 'anonymous' })
    }
  }, [queryClient])

  const value = useMemo(
    () => ({ state, login, logout, reloadMe: loadMe }),
    [state, login, logout, loadMe],
  )
  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>
}

export function useAuth(): AuthContextValue {
  const ctx = useContext(AuthContext)
  if (!ctx) throw new Error('useAuth must be used inside AuthProvider')
  return ctx
}

export function useMe(): Me {
  const { state } = useAuth()
  if (state.status !== 'authenticated') throw new Error('useMe needs an authenticated session')
  return state.me
}
