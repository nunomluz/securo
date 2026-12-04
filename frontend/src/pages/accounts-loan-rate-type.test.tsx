import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, screen, waitFor } from '@testing-library/react'

import AccountsPage from '@/pages/accounts'
import { renderWithProviders, t } from '@/test/utils'
import type { Account, LoanContractPeriod } from '@/types'

const api = vi.hoisted(() => ({
  list: vi.fn(),
  create: vi.fn(),
  update: vi.fn(),
  loanPeriods: vi.fn(),
  loanRateOverrides: vi.fn(),
  replaceLoanPeriods: vi.fn(),
}))

const toast = vi.hoisted(() => ({ success: vi.fn(), warning: vi.fn(), info: vi.fn(), error: vi.fn() }))

vi.mock('sonner', () => ({ toast }))

vi.mock('@/lib/api', () => ({
  accounts: {
    list: api.list,
    create: api.create,
    update: api.update,
    loanPeriods: api.loanPeriods,
    loanRateOverrides: api.loanRateOverrides,
    replaceLoanPeriods: api.replaceLoanPeriods,
  },
  assets: { list: vi.fn().mockResolvedValue([]) },
  connections: { list: vi.fn().mockResolvedValue([]), getProviders: vi.fn().mockResolvedValue([]) },
  currencies: { list: vi.fn().mockResolvedValue([{ code: 'EUR', symbol: '€', name: 'Euro', flag: '' }]) },
  info: { get: vi.fn().mockResolvedValue({ features: {} }) },
  plugins: {
    installed: vi.fn().mockResolvedValue([]),
    connections: vi.fn().mockResolvedValue([]),
    catalog: vi.fn().mockResolvedValue([]),
  },
}))

vi.mock('@/contexts/auth-context', () => ({
  useAuth: () => ({ user: { preferences: { currency_display: 'EUR' } } }),
}))
vi.mock('@/contexts/workspace-context', () => ({
  useWorkspace: () => ({ canWrite: true }),
  useHasModule: () => () => true,
}))
vi.mock('@/hooks/use-timezone', () => ({ useEffectiveTimezone: () => 'UTC' }))
vi.mock('@/contexts/collection-filter-context', () => ({ useCollectionFilter: () => ({ activeAccountIds: null }) }))
vi.mock('@/hooks/use-privacy-mode', () => ({
  usePrivacyMode: () => ({ privacyMode: false, mask: (value: string) => value, MASK: '••••' }),
}))
vi.mock('@/hooks/use-display-locale', () => ({ useDisplayLocale: () => 'en', useDateLocale: () => 'en-US' }))
vi.mock('@/components/account-page-actions', () => ({
  AccountPageActions: ({ onAddAccount }: { onAddAccount: () => void }) => (
    <button onClick={onAddAccount}>{t('accounts.addManual')}</button>
  ),
}))
vi.mock('@/components/account-row-actions', () => ({
  AccountRowActions: ({ onEdit }: { onEdit: () => void }) => <button onClick={onEdit}>edit-loan</button>,
}))
vi.mock('@/components/bank-connect-dialog', () => ({ BankConnectDialog: () => null }))
vi.mock('@/components/connector-select-dialog', () => ({ ConnectorSelectDialog: () => null }))
vi.mock('@/components/oauth-connect-dialog', () => ({ OAuthConnectDialog: () => null }))
vi.mock('@/components/token-connect-dialog', () => ({ TokenConnectDialog: () => null }))
vi.mock('@/components/connection-settings-dialog', () => ({ ConnectionSettingsDialog: () => null }))
// A plain input stands in for the calendar popover.
vi.mock('@/components/ui/date-picker-input', () => ({
  DatePickerInput: ({ id, value, onChange }: { id?: string; value: string; onChange: (v: string) => void }) => (
    <input id={id} value={value} onChange={(e) => onChange(e.target.value)} />
  ),
}))

const loan = {
  id: 'loan-1',
  user_id: 'user-1',
  connection_id: null,
  name: 'Home loan',
  display_name: null,
  type: 'loan',
  balance: 100000,
  current_balance: 100000,
  balance_primary: -100000,
  currency: 'EUR',
  balance_date: '2026-01-01',
  credit_limit: null,
  statement_close_day: null,
  payment_due_day: null,
  secured_asset_id: null,
  loan_kind: 'mortgage',
  loan_original_amount: 100000,
  loan_interest_rate: null,
  loan_rate_period: 'yearly_nominal',
  loan_term_months: 360,
  loan_first_payment_date: '2026-02-10',
  loan_amortization: 'price',
  is_closed: false,
} as unknown as Account

const indexed = (overrides: Partial<LoanContractPeriod> = {}): LoanContractPeriod => ({
  start_date: '2026-02-10',
  rate_type: 'indexed',
  index_code: 'EURIBOR_12M',
  spread: 1.5,
  reset_months: null,
  lookback_months: 1,
  floor_at_zero: true,
  reset_anchor_date: null,
  term_end_date: null,
  amortization: null,
  ...overrides,
})

function field(label: string) {
  return screen.getByLabelText(label)
}

async function openNewLoan(user: ReturnType<typeof renderWithProviders>['user']) {
  await user.click(await screen.findByRole('button', { name: t('accounts.addManual') }))
  await user.type(screen.getAllByRole('textbox')[0], 'Home loan')
  const [accountType] = screen.getAllByRole('combobox')
  await user.selectOptions(accountType, 'loan')
  await user.click(screen.getByText(t('accounts.loanTerms')))
}

async function openEdit(user: ReturnType<typeof renderWithProviders>['user']) {
  await user.click(await screen.findByRole('button', { name: 'edit-loan' }))
}

const save = () => screen.getByRole('button', { name: t('common.save') })

describe('loan rate type in the account dialog', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    api.list.mockResolvedValue([])
    api.create.mockResolvedValue({ ...loan, id: 'new-loan' })
    api.update.mockResolvedValue(loan)
    api.loanPeriods.mockResolvedValue([])
    api.loanRateOverrides.mockResolvedValue([])
    api.replaceLoanPeriods.mockResolvedValue([])
  })

  it("creating a fixed-rate loan sends today's payload and no periods", async () => {
    const { user } = renderWithProviders(<AccountsPage />)
    await openNewLoan(user)
    fireEvent.change(field(t('accounts.loanOriginalAmount')), { target: { value: '5000' } })
    fireEvent.change(field(t('accounts.loanInterestRate')), { target: { value: '4.5' } })
    await user.click(save())

    await waitFor(() => expect(api.create).toHaveBeenCalledTimes(1))
    const payload = api.create.mock.calls[0][0]
    expect(Object.keys(payload).sort()).toEqual([
      'balance', 'balance_date', 'currency', 'display_name', 'loan_amortization',
      'loan_first_payment_date', 'loan_interest_rate', 'loan_kind', 'loan_original_amount',
      'loan_rate_period', 'loan_term_months', 'name', 'secured_asset_id', 'type',
    ])
    expect(payload).toMatchObject({
      type: 'loan', loan_interest_rate: 4.5, loan_original_amount: 5000, loan_rate_period: 'yearly_nominal',
    })
    expect(api.replaceLoanPeriods).not.toHaveBeenCalled()
    expect(api.loanPeriods).not.toHaveBeenCalled()
  })

  it('creating a Euribor loan saves the loan without a rate and one indexed period from the first payment', async () => {
    const { user } = renderWithProviders(<AccountsPage />)
    await openNewLoan(user)
    await user.selectOptions(field(t('accounts.loanRateType')), 'euribor')
    expect(screen.queryByLabelText(t('accounts.loanInterestRate'))).not.toBeInTheDocument()
    fireEvent.change(field(t('accounts.loanFirstPayment')), { target: { value: '2026-03-05' } })
    await user.selectOptions(field(t('accounts.loanEuriborTenor')), 'EURIBOR_6M')
    fireEvent.change(field(t('loans.spread')), { target: { value: '-0.25' } })
    await user.click(save())

    await waitFor(() => expect(api.replaceLoanPeriods).toHaveBeenCalledTimes(1))
    expect(api.create.mock.calls[0][0]).toMatchObject({ type: 'loan', loan_interest_rate: null })
    expect(api.replaceLoanPeriods).toHaveBeenCalledWith('new-loan', [
      { start_date: '2026-03-05', rate_type: 'indexed', index_code: 'EURIBOR_6M', spread: -0.25 },
    ])
  })

  it('creating a mixed loan saves the fixed rate and an indexed period from the variable-from date', async () => {
    const { user } = renderWithProviders(<AccountsPage />)
    await openNewLoan(user)
    await user.selectOptions(field(t('accounts.loanRateType')), 'mixed')
    fireEvent.change(field(t('accounts.loanInterestRate')), { target: { value: '2' } })
    fireEvent.change(field(t('accounts.loanFirstPayment')), { target: { value: '2026-03-05' } })
    fireEvent.change(field(t('accounts.loanVariableFrom')), { target: { value: '2031-03-05' } })
    fireEvent.change(field(t('loans.spread')), { target: { value: '1.1' } })
    await user.click(save())

    await waitFor(() => expect(api.replaceLoanPeriods).toHaveBeenCalledTimes(1))
    expect(api.create.mock.calls[0][0]).toMatchObject({ type: 'loan', loan_interest_rate: 2 })
    expect(api.replaceLoanPeriods).toHaveBeenCalledWith('new-loan', [
      { start_date: '2031-03-05', rate_type: 'indexed', index_code: 'EURIBOR_12M', spread: 1.1 },
    ])
  })

  it('a Euribor loan needs a first payment date before it can be saved', async () => {
    const { user } = renderWithProviders(<AccountsPage />)
    await openNewLoan(user)
    await user.selectOptions(field(t('accounts.loanRateType')), 'euribor')
    fireEvent.change(field(t('loans.spread')), { target: { value: '1' } })

    expect(save()).toBeDisabled()
    expect(screen.getByText(t('accounts.loanRateHintEuribor'))).toBeInTheDocument()
    fireEvent.change(field(t('accounts.loanFirstPayment')), { target: { value: '2026-03-05' } })
    expect(save()).toBeEnabled()
  })

  it('editing a loan with a renegotiated history leaves its periods alone', async () => {
    api.list.mockResolvedValue([loan])
    api.loanPeriods.mockResolvedValue([indexed(), indexed({ start_date: '2030-01-01', spread: 2 })])
    const { user } = renderWithProviders(<AccountsPage />)
    await openEdit(user)

    expect(await screen.findByText(t('accounts.loanRateManaged'))).toBeInTheDocument()
    await user.click(save())

    await waitFor(() => expect(api.update).toHaveBeenCalledTimes(1))
    expect(api.replaceLoanPeriods).not.toHaveBeenCalled()
  })

  it('editing a Euribor loan with a rate the lender set leaves its periods alone', async () => {
    api.list.mockResolvedValue([loan])
    api.loanPeriods.mockResolvedValue([indexed()])
    api.loanRateOverrides.mockResolvedValue([{ effective_date: '2026-09-05', rate: 3.1 }])
    const { user } = renderWithProviders(<AccountsPage />)
    await openEdit(user)

    expect(await screen.findByText(t('accounts.loanRateManaged'))).toBeInTheDocument()
    await user.click(save())

    await waitFor(() => expect(api.update).toHaveBeenCalledTimes(1))
    expect(api.replaceLoanPeriods).not.toHaveBeenCalled()
  })

  it('switching an edited Euribor loan to fixed clears its periods', async () => {
    api.list.mockResolvedValue([loan])
    api.loanPeriods.mockResolvedValue([indexed()])
    const { user } = renderWithProviders(<AccountsPage />)
    await openEdit(user)

    await waitFor(() => expect(field(t('accounts.loanRateType'))).toHaveValue('euribor'))
    expect(field(t('loans.spread'))).toHaveValue(1.5)
    await user.selectOptions(field(t('accounts.loanRateType')), 'fixed')
    fireEvent.change(field(t('accounts.loanInterestRate')), { target: { value: '3' } })
    await user.click(save())

    await waitFor(() => expect(api.replaceLoanPeriods).toHaveBeenCalledWith('loan-1', []))
    expect(api.update).toHaveBeenCalledWith('loan-1', expect.objectContaining({ loan_interest_rate: 3 }))
  })

  it('a refused periods save tells the person where to set the rate terms', async () => {
    api.replaceLoanPeriods.mockRejectedValue({ response: { data: { detail: 'Periods are not valid.' } } })
    const { user } = renderWithProviders(<AccountsPage />)
    await openNewLoan(user)
    await user.selectOptions(field(t('accounts.loanRateType')), 'euribor')
    fireEvent.change(field(t('accounts.loanFirstPayment')), { target: { value: '2026-03-05' } })
    fireEvent.change(field(t('loans.spread')), { target: { value: '1' } })
    await user.click(save())

    await waitFor(() => expect(toast.error).toHaveBeenCalledTimes(1))
    const message = toast.error.mock.calls[0][0] as string
    expect(message).toContain(t('accounts.loanRatePeriodsFailed'))
    expect(message).toContain('Periods are not valid.')
  })

  it('a refused edit says what the API refused', async () => {
    api.list.mockResolvedValue([loan])
    api.update.mockRejectedValue({ response: { data: { detail: 'A loan with contract periods needs a first payment date' } } })
    const { user } = renderWithProviders(<AccountsPage />)
    await openEdit(user)
    await user.click(save())

    await waitFor(() => expect(toast.error).toHaveBeenCalledWith('A loan with contract periods needs a first payment date'))
  })

  it.each([
    ["Remove this loan's contract periods before changing its type", "Remove this loan's contract periods before changing its type"],
    ['An account with transactions cannot switch to or from a loan', t('accounts.loanRetypeBlocked')],
  ])('a loan refused another type says why: %s', async (detail, shown) => {
    api.list.mockResolvedValue([loan])
    api.update.mockRejectedValue({ response: { data: { detail } } })
    const { user } = renderWithProviders(<AccountsPage />)
    await openEdit(user)
    const [accountType] = screen.getAllByRole('combobox')
    await user.selectOptions(accountType, 'checking')
    await user.click(save())

    await waitFor(() => expect(toast.error).toHaveBeenCalledWith(shown))
  })

  it('creating a Euribor loan on the fixing saves the method', async () => {
    const { user } = renderWithProviders(<AccountsPage />)
    await openNewLoan(user)
    await user.selectOptions(field(t('accounts.loanRateType')), 'euribor')
    expect(field(t('loans.indexMethod'))).toHaveValue('monthly_average')
    await user.selectOptions(field(t('loans.indexMethod')), 'fixing')
    fireEvent.change(field(t('accounts.loanFirstPayment')), { target: { value: '2026-03-05' } })
    fireEvent.change(field(t('loans.spread')), { target: { value: '1' } })
    await user.click(save())

    await waitFor(() => expect(api.replaceLoanPeriods).toHaveBeenCalledTimes(1))
    expect(api.replaceLoanPeriods).toHaveBeenCalledWith('new-loan', [
      { start_date: '2026-03-05', rate_type: 'indexed', index_code: 'EURIBOR_12M', spread: 1, index_method: 'fixing' },
    ])
  })

  it('editing a fixing loan shows the fixing, leaves it alone and saves a change of method', async () => {
    api.list.mockResolvedValue([loan])
    api.loanPeriods.mockResolvedValue([indexed({ index_method: 'fixing' })])
    const { user } = renderWithProviders(<AccountsPage />)
    await openEdit(user)

    await waitFor(() => expect(field(t('loans.indexMethod'))).toHaveValue('fixing'))
    await user.selectOptions(field(t('loans.indexMethod')), 'monthly_average')
    await user.click(save())

    await waitFor(() => expect(api.replaceLoanPeriods).toHaveBeenCalledTimes(1))
    const [period] = api.replaceLoanPeriods.mock.calls[0][1]
    expect(period).toMatchObject({ index_code: 'EURIBOR_12M', rate_type: 'indexed' })
    expect(period.index_method).not.toBe('fixing')
  })

  it('saving an untouched fixing loan sends no periods', async () => {
    api.list.mockResolvedValue([loan])
    api.loanPeriods.mockResolvedValue([indexed({ index_method: 'fixing' })])
    const { user } = renderWithProviders(<AccountsPage />)
    await openEdit(user)

    await waitFor(() => expect(field(t('loans.indexMethod'))).toHaveValue('fixing'))
    await user.click(save())

    await waitFor(() => expect(api.update).toHaveBeenCalledTimes(1))
    expect(api.replaceLoanPeriods).not.toHaveBeenCalled()
  })
})
