import { beforeEach, describe, expect, it, vi } from 'vitest'
import { screen, waitFor } from '@testing-library/react'
import { Link } from 'react-router-dom'

import AccountDetailPage from '@/pages/account-detail'
import { renderWithProviders } from '@/test/utils'

const api = vi.hoisted(() => ({
  accounts: { get: vi.fn(), bills: vi.fn(), summary: vi.fn(), list: vi.fn(), update: vi.fn(), runningBalance: vi.fn() },
  transactions: { list: vi.fn(), update: vi.fn(), delete: vi.fn(), create: vi.fn() },
  dashboard: { projectedTransactions: vi.fn() },
  categories: { list: vi.fn() },
  categoryGroups: { list: vi.fn() },
}))

vi.mock('@/lib/api', () => ({
  accounts: api.accounts,
  transactions: api.transactions,
  dashboard: api.dashboard,
  categories: api.categories,
  categoryGroups: api.categoryGroups,
}))
vi.mock('@/hooks/use-mobile', () => ({ useIsMobile: () => false }))
vi.mock('@/hooks/use-display-locale', () => ({ useDisplayLocale: () => 'en-US', useDateLocale: () => 'en-US' }))
vi.mock('@/hooks/use-privacy-mode', () => ({
  usePrivacyMode: () => ({ mask: (value: string) => value, privacyMode: false, MASK: '***' }),
}))
vi.mock('@/contexts/auth-context', () => ({ useAuth: () => ({ user: { preferences: { currency_display: 'EUR' } } }) }))
vi.mock('@/contexts/workspace-context', () => ({ useWorkspace: () => ({ canWrite: true }) }))
// The schedule asks for a rate; the terms section shows the request it was handed.
vi.mock('@/components/loan-schedule-card', () => ({
  LoanScheduleCard: ({ onEnterRate }: { onEnterRate: (date: string) => void }) => (
    <button onClick={() => onEnterRate('2026-04-15')}>enter-rate</button>
  ),
}))
vi.mock('@/components/loan-terms-section', () => ({
  LoanTermsSection: ({ accountId, enterRateFor }: { accountId: string; enterRateFor: { date: string } | null }) => (
    <div>
      <p>{`terms ${accountId}: ${enterRateFor?.date ?? 'none'}`}</p>
      <Link to="/accounts/loan-b">to-loan-b</Link>
      <Link to="/accounts/loan-a">to-loan-a</Link>
    </div>
  ),
}))

const loan = (id: string) => ({
  id, name: `Mortgage ${id}`, type: 'loan', currency: 'EUR', balance: 1000, current_balance: -1000, is_active: true,
})

beforeEach(() => {
  vi.clearAllMocks()
  api.accounts.get.mockImplementation(async (id: string) => loan(id))
  api.accounts.list.mockResolvedValue([loan('loan-a'), loan('loan-b')])
  api.accounts.summary.mockResolvedValue({
    opening_balance: 0, current_balance: -1000, monthly_income: 0, monthly_expenses: 0,
    projected_income: 0, projected_expenses: 0,
  })
  api.transactions.list.mockResolvedValue({ items: [], total: 0 })
  api.accounts.runningBalance.mockResolvedValue([])
  api.dashboard.projectedTransactions.mockResolvedValue([])
  api.categories.list.mockResolvedValue([])
  api.categoryGroups.list.mockResolvedValue([])
})

describe('entering a rate from the loan schedule', () => {
  it('hands the request to this loan only, not to the next loan opened', async () => {
    const { user } = renderWithProviders(<AccountDetailPage />, { route: '/accounts/loan-a', path: '/accounts/:id' })

    await user.click(await screen.findByRole('button', { name: 'enter-rate' }))
    expect(await screen.findByText('terms loan-a: 2026-04-15')).toBeInTheDocument()

    await user.click(screen.getByRole('link', { name: 'to-loan-b' }))

    expect(await screen.findByText('terms loan-b: none')).toBeInTheDocument()
    await waitFor(() => expect(api.accounts.get).toHaveBeenCalledWith('loan-b'))
  })

  it('does not ask again on coming back to the loan it was asked on', async () => {
    const { user } = renderWithProviders(<AccountDetailPage />, { route: '/accounts/loan-a', path: '/accounts/:id' })

    await user.click(await screen.findByRole('button', { name: 'enter-rate' }))
    expect(await screen.findByText('terms loan-a: 2026-04-15')).toBeInTheDocument()

    await user.click(screen.getByRole('link', { name: 'to-loan-b' }))
    expect(await screen.findByText('terms loan-b: none')).toBeInTheDocument()
    await user.click(screen.getByRole('link', { name: 'to-loan-a' }))

    expect(await screen.findByText('terms loan-a: none')).toBeInTheDocument()
  })
})
