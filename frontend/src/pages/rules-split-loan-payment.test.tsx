/** The rules list says which mortgage a "split as mortgage payment" rule files into. */
import { createContext } from 'react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { screen } from '@testing-library/react'

import RulesPage from '@/pages/rules'
import { renderWithProviders, t } from '@/test/utils'

const api = vi.hoisted(() => ({
  rules: { list: vi.fn(), packs: vi.fn() },
  categories: { list: vi.fn(), listIncludingHidden: vi.fn() },
  categoryGroups: { list: vi.fn() },
  accounts: { list: vi.fn() },
  payees: { list: vi.fn() },
  reconciliation: { suggestions: vi.fn(), rules: vi.fn() },
}))

vi.mock('@/lib/api', () => ({
  rules: api.rules,
  categories: api.categories,
  categoryGroups: api.categoryGroups,
  accounts: api.accounts,
  payees: api.payees,
  reconciliation: api.reconciliation,
}))

vi.mock('@/contexts/workspace-context', () => ({
  useWorkspace: () => ({ canWrite: true }),
  WorkspaceContext: createContext<{ canWrite: boolean } | undefined>({ canWrite: true }),
}))

beforeEach(() => {
  vi.clearAllMocks()
  api.rules.list.mockResolvedValue([
    {
      id: 'r1',
      user_id: 'u',
      name: 'Mortgage payment',
      conditions_op: 'and',
      conditions: [{ field: 'description', op: 'contains', value: 'MORTGAGE' }],
      actions: [{ op: 'split_loan_payment', value: 'loan-ok' }],
      priority: 0,
      is_active: true,
    },
  ])
  api.rules.packs.mockResolvedValue([])
  api.categories.list.mockResolvedValue([])
  api.categories.listIncludingHidden.mockResolvedValue([])
  api.categoryGroups.list.mockResolvedValue([])
  api.accounts.list.mockResolvedValue([
    { id: 'loan-ok', name: 'Home mortgage', type: 'loan', secured_asset_id: 'prop-1', connection_id: null },
  ])
  api.payees.list.mockResolvedValue([])
  api.reconciliation.suggestions.mockResolvedValue([])
  api.reconciliation.rules.mockResolvedValue([])
})

describe('the rules list', () => {
  it('names the mortgage a split rule files into', async () => {
    renderWithProviders(<RulesPage />)
    expect(await screen.findByText(`→ ${t('rules.splitLoanPayment')}: Home mortgage`)).toBeInTheDocument()
  })
})
