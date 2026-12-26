import { webClient } from './client'

export type NotTradedStatus = 'DECLINED' | 'TIMEOUT' | 'REJECTED' | 'ERROR'

/** One row of the page: a single signal, or a group of genuine duplicates. */
export interface NotTradedRow {
  strategy: string
  symbol: string
  direction: string
  entry: number | null
  sl: number | null
  tp: number | null
  status: NotTradedStatus
  /** Mode the engine was in: 'live', 'analyze' (Sandbox), 'unknown', or '' when not stored. */
  trade_mode?: string
  /** Short category for the filter, from the server's reason table. */
  category: string
  /** Plain reason for a trader. */
  reason: string
  /** The stored text, kept so nothing is hidden. */
  detail: string
  count: number
  /** Received times as stored, naive IST (YYYY-MM-DDTHH:MM:SS...). */
  first_at: string | null
  last_at: string | null
  ids: number[]
  sig_ids: string[]
}

export interface NotTradedTotals {
  not_traded_rows: number
  rows_shown: number
  groups: number
  by_status: Partial<Record<NotTradedStatus, number>>
  success_rows: number
  signals_total: number
}

export interface NotTradedDay {
  day: string
  available: boolean
  unavailable_reason: 'missing_file' | 'missing_table' | 'unreadable' | null
  rows: NotTradedRow[]
  strategies: string[]
  truncated: boolean
  row_limit: number
  totals: NotTradedTotals
}

interface NotTradedResponse {
  status: string
  data?: NotTradedDay
  message?: string
}

export interface NotTradedQuery {
  day?: string
  strategy?: string
  status?: string
}

function errorMessage(error: unknown, fallback: string): string {
  const axiosError = error as { response?: { data?: { message?: string } } }
  return axiosError.response?.data?.message ?? fallback
}

export const notTradedApi = {
  get: async (query: NotTradedQuery): Promise<NotTradedDay> => {
    try {
      const params: Record<string, string> = {}
      if (query.day) params.day = query.day
      if (query.strategy) params.strategy = query.strategy
      if (query.status) params.status = query.status
      const res = await webClient.get<NotTradedResponse>('/api/ops/not-traded', { params })
      if (!res.data.data) throw new Error('empty')
      return res.data.data
    } catch (error) {
      throw new Error(errorMessage(error, 'The signals could not be loaded.'))
    }
  },
}
