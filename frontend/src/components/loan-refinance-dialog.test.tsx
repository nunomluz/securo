import { fireEvent, screen, waitFor } from '@testing-library/react'
import { Route, Routes } from 'react-router-dom'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { LoanRefinanceDialog } from '@/components/loan-refinance-dialog'
import { formatCurrency } from '@/lib/format'
import { renderWithProviders, t } from '@/test/utils'

const refinance = vi.fn()
const invalidateFinancialQueries = vi.fn()
const loanSchedule = vi.fn()

vi.mock('@/lib/api', () => ({
  accounts: {
    loanSchedule: (id: string) => loanSchedule(id),
    refinance: (id: string, body: unknown) => refinance(id, body),
  },
}))

vi.mock('@/lib/invalidate-queries', () => ({
  invalidateFinancialQueries: (client: unknown) => invalidateFinancialQueries(client),
}))

vi.mock('@/hooks/use-timezone', () => ({ useEffectiveTimezone: () => 'UTC' }))

const money = (value: number) => formatCurrency(value, 'EUR', 'en-US')

function renderDialog(onClose = vi.fn(), amortization: 'price' | 'sac' | null = null) {
  return renderWithProviders(
    <Routes>
      <Route
        path="/accounts/:id"
        element={
          <LoanRefinanceDialog
            accountId="old"
            amortization={amortization}
            currency="EUR"
            locale="en-US"
            dateLocale="en-GB"
            onClose={onClose}
          />
        }
      />
      <Route path="/accounts/new-loan" element={<div>new loan page</div>} />
    </Routes>,
    { route: '/accounts/old' },
  )
}

async function fillForm() {
  fireEvent.change(await screen.findByLabelText(t('loans.refinanceName')), { target: { value: 'New mortgage' } })
  fireEvent.change(screen.getByLabelText(t('loans.refinanceLender')), { target: { value: 'Other Bank' } })
  fireEvent.change(screen.getByLabelText(t('loans.refinanceDate')), { target: { value: '2024-11-01' } })
}

describe('LoanRefinanceDialog', () => {
  beforeEach(() => {
    refinance.mockReset().mockResolvedValue({ id: 'new-loan' })
    loanSchedule.mockReset().mockResolvedValue({ current_debt: 12345.67, currency: 'EUR' })
  })

  it('prefills the payoff with the current debt', async () => {
    renderDialog()

    await waitFor(() => expect(screen.getByLabelText(t('loans.refinancePayoff'))).toHaveValue(12345.67))
  })

  it('confirms that the old loan will be closed', async () => {
    renderDialog()
    await fillForm()
    await waitFor(() => expect(screen.getByLabelText(t('loans.refinancePayoff'))).toHaveValue(12345.67))

    fireEvent.click(screen.getByRole('button', { name: t('loans.refinanceContinue') }))

    expect(await screen.findByText(t('loans.refinanceConfirm', { payoff: money(12345.67), date: '01/11/2024' }))).toBeInTheDocument()
    expect(refinance).not.toHaveBeenCalled()
  })

  it('sends the new loan and navigates to it', async () => {
    renderDialog()
    await fillForm()
    fireEvent.change(screen.getByLabelText(t('loans.refinanceOriginalAmount')), { target: { value: '12000' } })
    fireEvent.change(screen.getByLabelText(t('loans.refinanceTermMonths')), { target: { value: '240' } })
    await waitFor(() => expect(screen.getByLabelText(t('loans.refinancePayoff'))).toHaveValue(12345.67))

    fireEvent.click(screen.getByRole('button', { name: t('loans.refinanceContinue') }))
    fireEvent.click(await screen.findByRole('button', { name: t('loans.refinanceSubmit') }))

    await waitFor(() => expect(refinance).toHaveBeenCalledTimes(1))
    const [id, body] = refinance.mock.calls[0]
    expect(id).toBe('old')
    expect(body).toMatchObject({
      name: 'New mortgage',
      institution_name: 'Other Bank',
      date: '2024-11-01',
      payoff_amount: 12345.67,
      loan_original_amount: 12000,
      loan_term_months: 240,
    })
    expect(await screen.findByText('new loan page')).toBeInTheDocument()
    // The refinance records a transfer: every money view refreshes, not only the accounts.
    expect(invalidateFinancialQueries).toHaveBeenCalledTimes(1)
  })

  it('starts from the amortization of the old loan', async () => {
    renderDialog(vi.fn(), 'sac')
    await fillForm()
    expect(screen.getByLabelText(t('loans.amortization'))).toHaveValue('sac')
    await waitFor(() => expect(screen.getByLabelText(t('loans.refinancePayoff'))).toHaveValue(12345.67))

    fireEvent.click(screen.getByRole('button', { name: t('loans.refinanceContinue') }))
    fireEvent.click(await screen.findByRole('button', { name: t('loans.refinanceSubmit') }))

    await waitFor(() => expect(refinance).toHaveBeenCalledTimes(1))
    expect(refinance.mock.calls[0][1]).toMatchObject({ loan_amortization: 'sac' })
  })

  it('defaults the amortization to price when the old loan has none', async () => {
    renderDialog()
    await fillForm()
    expect(screen.getByLabelText(t('loans.amortization'))).toHaveValue('price')
  })

  it.each([
    ['loans.refinanceOriginalAmount', '0'],
    ['loans.refinanceRate', '101'],
    ['loans.refinanceRate', '-1'],
    ['loans.refinanceTermMonths', '601'],
  ])('holds back %s = %s, which the API refuses', async (label, value) => {
    renderDialog()
    await fillForm()
    await waitFor(() => expect(screen.getByLabelText(t('loans.refinancePayoff'))).toHaveValue(12345.67))
    expect(screen.getByRole('button', { name: t('loans.refinanceContinue') })).toBeEnabled()

    fireEvent.change(screen.getByLabelText(t(label)), { target: { value } })

    expect(screen.getByRole('button', { name: t('loans.refinanceContinue') })).toBeDisabled()
  })
})
