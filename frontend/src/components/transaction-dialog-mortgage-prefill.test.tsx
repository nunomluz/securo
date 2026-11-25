import { screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { TransactionDialog } from '@/components/transaction-dialog'
import { accounts as accountsApi, assets, currencies, groups, mortgagePayments, payees } from '@/lib/api'
import { formatCurrency } from '@/lib/format'
import { renderWithProviders, t } from '@/test/utils'
import type { Account, SuggestedPaymentSplit, Transaction } from '@/types'

vi.mock('@/contexts/auth-context', () => ({
  useAuth: () => ({ user: { preferences: { currency_display: 'USD' } } }),
}))
const display = vi.hoisted(() => ({ locale: 'en-US' }))
vi.mock('@/hooks/use-display-locale', () => ({
  useDateLocale: () => 'en-US',
  useDisplayLocale: () => display.locale,
}))

afterEach(() => {
  vi.restoreAllMocks()
  display.locale = 'en-US'
})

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


function suggestion(overrides: Partial<SuggestedPaymentSplit> = {}): SuggestedPaymentSplit {
  return {
    principal: '170.00',
    interest: '80.00',
    rate: '3.500000',
    rate_period: 'yearly_nominal',
    balance: '27428.57',
    due_date: '2026-10-20',
    rate_confirmed: true,
    ...overrides,
  }
}

function render({
  loans = [loanOne],
  suggested = suggestion() as SuggestedPaymentSplit | null,
  allocations = [] as never[],
}: { loans?: Account[]; suggested?: SuggestedPaymentSplit | null; allocations?: never[] } = {}) {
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
  const suggestedPaymentSplit = vi.spyOn(accountsApi, 'suggestedPaymentSplit').mockResolvedValue(suggested)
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
  return { ...rendered, replace, suggestedPaymentSplit }
}

const hint = () => t('transactions.mortgageBalanceFill', { balance: '$27,428.57', rate: '3.5' })
const estimateNote = () => t('transactions.mortgageRateEstimated')

async function open(user: ReturnType<typeof render>['user']) {
  await user.click(await screen.findByRole('button', { name: t('transactions.mortgageAllocation') }))
}

describe('mortgage split filled in from the loan balance', () => {
  it('asks the backend for the payment date and amount, and fills interest and principal', async () => {
    const { user, suggestedPaymentSplit } = render()
    await open(user)
    await waitFor(() => expect(screen.getByLabelText(t('transactions.mortgageInterest'))).toHaveValue(80))
    expect(suggestedPaymentSplit).toHaveBeenCalledWith('loan-1', '2026-10-15', 250)
    expect(screen.getByLabelText(t('transactions.mortgagePrincipal'))).toHaveValue(170)
    expect(screen.getByText(hint())).toBeInTheDocument()
    expect(screen.queryByText(new RegExp(estimateNote()))).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: t('transactions.saveMortgageAllocation') })).toBeEnabled()
  })

  it('says the rate is an estimate when it is not confirmed', async () => {
    const { user } = render({ suggested: suggestion({ rate_confirmed: false }) })
    await open(user)
    expect(await screen.findByText(`${hint()} ${estimateNote()}`)).toBeInTheDocument()
  })

  it('writes the rate in the display locale', async () => {
    display.locale = 'pt-PT'
    const { user } = render()
    await open(user)
    const balance = formatCurrency(27428.57, 'USD', 'pt-PT')
    // The matcher folds the currency's no-break spaces into plain ones.
    const expected = t('transactions.mortgageBalanceFill', { balance, rate: '3,5' }).replace(/\s+/g, ' ')
    expect(await screen.findByText(/Filled in from the loan/)).toHaveTextContent(expected)
  })

  it('does not ask until the editor is open', async () => {
    const { suggestedPaymentSplit } = render()
    await screen.findByRole('button', { name: t('transactions.mortgageAllocation') })
    expect(suggestedPaymentSplit).not.toHaveBeenCalled()
  })

  it('fills nothing, and shows no error, when there is no suggestion', async () => {
    const { user, suggestedPaymentSplit } = render({ suggested: null })
    await open(user)
    await waitFor(() => expect(suggestedPaymentSplit).toHaveBeenCalled())
    expect(screen.getByLabelText(t('transactions.mortgageInterest'))).toHaveValue(null)
    expect(screen.queryByText(/Filled in from the loan/)).not.toBeInTheDocument()
    expect(screen.queryByText(t('transactions.mortgageSaveError'))).not.toBeInTheDocument()
  })

  it('shows a saved breakdown as it is', async () => {
    // A saved breakdown opens expanded already.
    const { suggestedPaymentSplit } = render({
      allocations: [{ loan_account_id: 'loan-1', principal_amount: 200, interest_amount: 50, kind: 'regular' }] as never[],
    })
    expect(await screen.findByLabelText(t('transactions.mortgageInterest'))).toHaveValue(50)
    expect(screen.getByLabelText(t('transactions.mortgagePrincipal'))).toHaveValue(200)
    expect(screen.queryByText(/Filled in from the loan/)).not.toBeInTheDocument()
    expect(suggestedPaymentSplit).not.toHaveBeenCalled()
  })

  it('fills nothing across two candidate loans', async () => {
    const { user, suggestedPaymentSplit } = render({ loans: [loanOne, loanTwo] })
    await open(user)
    const interests = await screen.findAllByLabelText(t('transactions.mortgageInterest'))
    expect(interests.map(input => (input as HTMLInputElement).value)).toEqual(['', ''])
    expect(screen.queryByText(/Filled in from the loan/)).not.toBeInTheDocument()
    expect(suggestedPaymentSplit).not.toHaveBeenCalled()
  })

  it('fills nothing when the request fails', async () => {
    const { user, suggestedPaymentSplit } = render()
    suggestedPaymentSplit.mockRejectedValue(new Error('boom'))
    await open(user)
    await waitFor(() => expect(suggestedPaymentSplit).toHaveBeenCalled())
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
