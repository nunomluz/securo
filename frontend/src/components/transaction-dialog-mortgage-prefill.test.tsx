import { screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { TransactionDialog } from '@/components/transaction-dialog'
import { accounts as accountsApi, assets, currencies, groups, mortgagePayments, payees } from '@/lib/api'
import { renderWithProviders, t } from '@/test/utils'
import type { Account, LoanInstallment, LoanSchedule, Transaction } from '@/types'

vi.mock('@/contexts/auth-context', () => ({
  useAuth: () => ({ user: { preferences: { currency_display: 'USD' } } }),
}))
vi.mock('@/hooks/use-display-locale', () => ({
  useDateLocale: () => 'en-US',
  useDisplayLocale: () => 'en-US',
}))

afterEach(() => vi.restoreAllMocks())

const payment = {
  id: 'tx-1',
  user_id: 'u',
  account_id: 'acc-a',
  category_id: null,
  category: null,
  external_id: null,
  description: 'Mortgage payment',
  original_description: null,
  amount: 250,
  currency: 'USD',
  date: '2026-10-15',
  type: 'debit',
  source: 'sync',
  status: 'posted',
  payee: null,
  payee_id: null,
  payee_name: null,
  notes: null,
  transfer_pair_id: null,
  amount_primary: null,
  fx_rate_used: null,
  fx_fallback: false,
  installment_number: null,
  total_installments: null,
  installment_total_amount: null,
  installment_purchase_date: null,
  installment_series_id: null,
  bill_id: null,
  effective_bill_date: null,
  splits: [],
  is_ignored: false,
  reporting_date_override: null,
} as Transaction

const bank = { id: 'acc-a', name: 'Alpha Bank', type: 'checking', currency: 'USD' } as Account
const loanOne = { id: 'loan-1', name: 'Mortgage', type: 'loan', currency: 'USD', secured_asset_id: 'property-1' } as Account
const loanTwo = { id: 'loan-2', name: 'Second loan', type: 'loan', currency: 'USD', secured_asset_id: 'property-2' } as Account

function installment(dueDate: string, interest: number): LoanInstallment {
  return { number: 1, due_date: dueDate, payment: 250, interest, principal: 250 - interest, balance: 1000 }
}

function schedule(installments: LoanInstallment[]): LoanSchedule {
  return { account_id: 'loan-1', currency: 'USD', configured: true, installments } as LoanSchedule
}

function render({
  loans = [loanOne],
  installments = [installment('2026-10-20', 80)],
  allocations = [] as never[],
}: { loans?: Account[]; installments?: LoanInstallment[]; allocations?: never[] } = {}) {
  vi.spyOn(currencies, 'list').mockResolvedValue([])
  vi.spyOn(payees, 'list').mockResolvedValue([])
  vi.spyOn(groups, 'list').mockResolvedValue([])
  vi.spyOn(assets, 'list').mockResolvedValue([])
  vi.spyOn(mortgagePayments, 'get').mockResolvedValue({
    payment_transaction_id: 'tx-1',
    payment_amount: 250,
    currency: 'USD',
    payment_account_name: 'Alpha Bank',
    allocations,
    principal_total: 0,
    interest_total: 0,
    principal_percentage: 0,
    interest_percentage: 0,
  })
  const loanSchedule = vi.spyOn(accountsApi, 'loanSchedule').mockResolvedValue(schedule(installments))
  const replace = vi.spyOn(mortgagePayments, 'replace').mockResolvedValue({} as never)
  const rendered = renderWithProviders(
    <TransactionDialog
      open
      onClose={vi.fn()}
      transaction={payment}
      categories={[]}
      categoryGroups={[]}
      accounts={[bank, ...loans]}
      onSave={vi.fn()}
      loading={false}
      error={null}
    />,
  )
  return { ...rendered, replace, loanSchedule }
}

const hint = () =>
  t('transactions.mortgageScheduleFill', { date: new Date('2026-10-20T00:00:00').toLocaleDateString('en-US'), interest: '$80.00' })

async function open(user: ReturnType<typeof render>['user']) {
  await user.click(await screen.findByRole('button', { name: t('transactions.mortgageAllocation') }))
}

describe('mortgage split filled in from the schedule', () => {
  it('fills the interest and the balancing principal from an instalment 5 days away', async () => {
    const { user } = render()
    await open(user)
    await waitFor(() => expect(screen.getByLabelText(t('transactions.mortgageInterest'))).toHaveValue(80))
    expect(screen.getByLabelText(t('transactions.mortgagePrincipal'))).toHaveValue(170)
    expect(screen.getByText(hint())).toBeInTheDocument()
    expect(screen.getByRole('button', { name: t('transactions.saveMortgageAllocation') })).toBeEnabled()
  })

  it('does not fetch the schedule until the editor is open', async () => {
    const { loanSchedule } = render()
    await screen.findByRole('button', { name: t('transactions.mortgageAllocation') })
    expect(loanSchedule).not.toHaveBeenCalled()
  })

  it('fills nothing when the nearest instalment is 30 days away', async () => {
    const { user, loanSchedule } = render({ installments: [installment('2026-11-14', 80)] })
    await open(user)
    await waitFor(() => expect(loanSchedule).toHaveBeenCalled())
    expect(screen.getByLabelText(t('transactions.mortgageInterest'))).toHaveValue(null)
    expect(screen.queryByText(/Filled in from the schedule/)).not.toBeInTheDocument()
  })

  it('fills nothing when the interest is more than the payment', async () => {
    const { user, loanSchedule } = render({ installments: [installment('2026-10-20', 300)] })
    await open(user)
    await waitFor(() => expect(loanSchedule).toHaveBeenCalled())
    expect(screen.getByLabelText(t('transactions.mortgageInterest'))).toHaveValue(null)
  })

  it('shows a saved breakdown as it is', async () => {
    // A saved breakdown opens expanded already.
    render({
      allocations: [{ loan_account_id: 'loan-1', principal_amount: 200, interest_amount: 50, kind: 'regular' }] as never[],
    })
    expect(await screen.findByLabelText(t('transactions.mortgageInterest'))).toHaveValue(50)
    expect(screen.getByLabelText(t('transactions.mortgagePrincipal'))).toHaveValue(200)
    expect(screen.queryByText(/Filled in from the schedule/)).not.toBeInTheDocument()
  })

  it('fills nothing across two candidate loans', async () => {
    const { user } = render({ loans: [loanOne, loanTwo] })
    await open(user)
    const interests = await screen.findAllByLabelText(t('transactions.mortgageInterest'))
    expect(interests.map(input => (input as HTMLInputElement).value)).toEqual(['', ''])
    expect(screen.queryByText(/Filled in from the schedule/)).not.toBeInTheDocument()
  })

  it('fills nothing when the loan has no schedule', async () => {
    const { user, loanSchedule } = render()
    loanSchedule.mockRejectedValue(new Error('boom'))
    await open(user)
    await waitFor(() => expect(loanSchedule).toHaveBeenCalled())
    expect(screen.getByLabelText(t('transactions.mortgageInterest'))).toHaveValue(null)
  })

  it('drops the hint once the person edits the loan', async () => {
    const { user } = render()
    await open(user)
    expect(await screen.findByText(hint())).toBeInTheDocument()
    await user.clear(screen.getByLabelText(t('transactions.mortgageInterest')))
    await user.type(screen.getByLabelText(t('transactions.mortgageInterest')), '90')
    expect(screen.queryByText(hint())).not.toBeInTheDocument()
    expect(screen.getByLabelText(t('transactions.mortgagePrincipal'))).toHaveValue(170)
  })

  it('saves the filled-in values only when asked', async () => {
    const { user, replace } = render()
    await open(user)
    await screen.findByText(hint())
    expect(replace).not.toHaveBeenCalled()
    await user.click(screen.getByRole('button', { name: t('transactions.saveMortgageAllocation') }))
    await waitFor(() =>
      expect(replace).toHaveBeenCalledWith('tx-1', [{ loan_account_id: 'loan-1', principal_amount: 170, interest_amount: 80 }]),
    )
  })
})
