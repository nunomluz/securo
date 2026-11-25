import { fireEvent, screen, waitFor, within } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { LoanTermsSection } from '@/components/loan-terms-section'
import { renderWithProviders, t } from '@/test/utils'
import type { LoanContractPeriod } from '@/types'

const loanPeriods = vi.fn()
const replaceLoanPeriods = vi.fn()
const loanRateOverrides = vi.fn()
const replaceLoanRateOverrides = vi.fn()
let canWrite = true

vi.mock('@/lib/api', () => ({
  accounts: {
    loanPeriods: (id: string) => loanPeriods(id),
    replaceLoanPeriods: (id: string, periods: unknown) => replaceLoanPeriods(id, periods),
    loanRateOverrides: (id: string) => loanRateOverrides(id),
    replaceLoanRateOverrides: (id: string, overrides: unknown) => replaceLoanRateOverrides(id, overrides),
  },
}))

vi.mock('@/contexts/workspace-context', () => ({
  useWorkspace: () => ({ canWrite }),
}))

vi.mock('@/hooks/use-display-locale', () => ({
  useDisplayLocale: () => 'en-US',
  useDateLocale: () => 'en-US',
}))

const fixed: LoanContractPeriod = {
  start_date: '2024-01-10',
  rate_type: 'fixed',
  fixed_rate: '3.5',
  rate_period: 'yearly_nominal',
  lookback_months: 1,
  floor_at_zero: true,
}
const indexed: LoanContractPeriod = {
  start_date: '2025-01-10',
  rate_type: 'indexed',
  index_code: 'EURIBOR_3M',
  spread: 1.25,
  reset_months: 3,
  lookback_months: 1,
  floor_at_zero: true,
}

describe('LoanTermsSection', () => {
  beforeEach(() => {
    canWrite = true
    loanPeriods.mockReset().mockResolvedValue([fixed, indexed])
    replaceLoanPeriods.mockReset().mockResolvedValue([])
    loanRateOverrides.mockReset().mockResolvedValue([])
    replaceLoanRateOverrides.mockReset().mockResolvedValue([])
  })

  it('shows fixed and Euribor periods with their rates', async () => {
    renderWithProviders(<LoanTermsSection accountId="loan" currency="EUR" />)

    expect(
      await screen.findByText(
        t('loans.periodFixedSummary', { rate: '3.5', period: t('loans.ratePeriodYearlyNominal') }),
      ),
    ).toBeInTheDocument()
    expect(
      screen.getByText(t('loans.periodIndexedSummary', { index: 'Euribor 3M', spread: '+1.25', months: 3 })),
    ).toBeInTheDocument()
  })

  it('a Euribor period without reset months shows its tenor', async () => {
    loanPeriods.mockResolvedValue([{ ...indexed, index_code: 'EURIBOR_6M', reset_months: null }])
    renderWithProviders(<LoanTermsSection accountId="loan" currency="EUR" />)

    expect(
      await screen.findByText(t('loans.periodIndexedSummary', { index: 'Euribor 6M', spread: '+1.25', months: 6 })),
    ).toBeInTheDocument()
  })

  it('adding a Euribor period sends index, spread and reset months', async () => {
    loanPeriods.mockResolvedValue([fixed])
    renderWithProviders(<LoanTermsSection accountId="loan" currency="EUR" />)

    const add = await screen.findByRole('button', { name: t('loans.addPeriod') })
    await waitFor(() => expect(add).toBeEnabled())
    fireEvent.click(add)
    const dialog = await screen.findByRole('dialog')
    fireEvent.change(within(dialog).getByLabelText(t('loans.periodStart')), { target: { value: '2025-06-01' } })
    fireEvent.change(within(dialog).getByLabelText(t('loans.rateType')), { target: { value: 'indexed' } })
    fireEvent.change(within(dialog).getByLabelText(t('loans.indexCode')), { target: { value: 'EURIBOR_6M' } })
    fireEvent.change(within(dialog).getByLabelText(t('loans.spread')), { target: { value: '-0.5' } })
    fireEvent.change(within(dialog).getByLabelText(t('loans.resetMonths')), { target: { value: '6' } })
    fireEvent.click(within(dialog).getByRole('button', { name: t('common.save') }))

    await waitFor(() => expect(replaceLoanPeriods).toHaveBeenCalledTimes(1))
    const [id, periods] = replaceLoanPeriods.mock.calls[0]
    expect(id).toBe('loan')
    expect(periods).toHaveLength(2)
    expect(periods[0]).toMatchObject({ start_date: '2024-01-10', rate_type: 'fixed', fixed_rate: 3.5 })
    expect(periods[1]).toMatchObject({
      start_date: '2025-06-01',
      rate_type: 'indexed',
      index_code: 'EURIBOR_6M',
      spread: -0.5,
      reset_months: 6,
      floor_at_zero: true,
    })
  })

  it('drops a hidden reset anchor when an indexed period becomes fixed', async () => {
    loanPeriods.mockResolvedValue([{ ...indexed, reset_anchor_date: '2025-02-01' }])
    renderWithProviders(<LoanTermsSection accountId="loan" currency="EUR" />)

    fireEvent.click(await screen.findByRole('button', { name: t('loans.editPeriod') }))
    const dialog = await screen.findByRole('dialog')
    fireEvent.change(within(dialog).getByLabelText(t('loans.rateType')), { target: { value: 'fixed' } })
    fireEvent.change(within(dialog).getByLabelText(t('loans.fixedRate')), { target: { value: '2.9' } })
    fireEvent.click(within(dialog).getByRole('button', { name: t('common.save') }))

    await waitFor(() => expect(replaceLoanPeriods).toHaveBeenCalledTimes(1))
    const periods = replaceLoanPeriods.mock.calls[0][1]
    expect(periods).toHaveLength(1)
    expect(periods[0]).toMatchObject({ rate_type: 'fixed', fixed_rate: 2.9, reset_anchor_date: null })
  })

  it('hides editing for viewers', async () => {
    canWrite = false
    renderWithProviders(<LoanTermsSection accountId="loan" currency="EUR" />)

    expect(await screen.findByText(t('loans.termsTitle'))).toBeInTheDocument()
    await screen.findByText(
      t('loans.periodFixedSummary', { rate: '3.5', period: t('loans.ratePeriodYearlyNominal') }),
    )
    expect(screen.queryByRole('button', { name: t('loans.addPeriod') })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: t('loans.removePeriod') })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: t('loans.addOverride') })).not.toBeInTheDocument()
  })

  it('records a rate the lender charged', async () => {
    renderWithProviders(<LoanTermsSection accountId="loan" currency="EUR" />)

    await screen.findByText(t('loans.overridesTitle'))
    fireEvent.change(screen.getByLabelText(t('loans.overrideDate')), { target: { value: '2025-04-10' } })
    fireEvent.change(screen.getByLabelText(t('loans.overrideRate')), { target: { value: '4.1' } })
    await waitFor(() => expect(screen.getByRole('button', { name: t('loans.addOverride') })).toBeEnabled())
    fireEvent.click(screen.getByRole('button', { name: t('loans.addOverride') }))

    await waitFor(() =>
      expect(replaceLoanRateOverrides).toHaveBeenCalledWith('loan', [{ effective_date: '2025-04-10', rate: 4.1 }]),
    )
  })

  it('saves no periods over a list that failed to load, and offers to load it again', async () => {
    loanPeriods.mockReset().mockRejectedValueOnce(new Error('offline')).mockResolvedValue([fixed])
    const { user } = renderWithProviders(<LoanTermsSection accountId="loan" currency="EUR" />)

    const retry = await screen.findByRole('button', { name: t('common.retry') })
    expect(screen.queryByText(t('loans.periodsEmpty'))).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: t('loans.addPeriod') })).toBeDisabled()

    await user.click(retry)

    await waitFor(() => expect(screen.getByRole('button', { name: t('loans.addPeriod') })).toBeEnabled())
    expect(screen.queryByRole('button', { name: t('common.retry') })).not.toBeInTheDocument()
    expect(replaceLoanPeriods).not.toHaveBeenCalled()
  })

  it('saves no rate over a list of rates that failed to load', async () => {
    loanRateOverrides.mockReset().mockRejectedValue(new Error('offline'))
    renderWithProviders(<LoanTermsSection accountId="loan" currency="EUR" />)

    await screen.findByRole('button', { name: t('common.retry') })
    fireEvent.change(screen.getByLabelText(t('loans.overrideDate')), { target: { value: '2025-04-10' } })
    fireEvent.change(screen.getByLabelText(t('loans.overrideRate')), { target: { value: '4.1' } })

    expect(screen.getByRole('button', { name: t('loans.addOverride') })).toBeDisabled()
    expect(replaceLoanRateOverrides).not.toHaveBeenCalled()
  })

  it('a Euribor period defaults to the monthly average and can switch to the fixing', async () => {
    loanPeriods.mockResolvedValue([fixed])
    renderWithProviders(<LoanTermsSection accountId="loan" currency="EUR" />)

    const add = await screen.findByRole('button', { name: t('loans.addPeriod') })
    await waitFor(() => expect(add).toBeEnabled())
    fireEvent.click(add)
    const dialog = await screen.findByRole('dialog')
    fireEvent.change(within(dialog).getByLabelText(t('loans.periodStart')), { target: { value: '2025-06-01' } })
    fireEvent.change(within(dialog).getByLabelText(t('loans.rateType')), { target: { value: 'indexed' } })
    const method = within(dialog).getByLabelText(t('loans.indexMethod'))
    expect(method).toHaveValue('monthly_average')
    expect(within(dialog).getByLabelText(t('loans.lookback'))).toBeInTheDocument()

    fireEvent.change(method, { target: { value: 'fixing' } })
    expect(within(dialog).queryByLabelText(t('loans.lookback'))).not.toBeInTheDocument()
    fireEvent.click(within(dialog).getByRole('button', { name: t('common.save') }))

    await waitFor(() => expect(replaceLoanPeriods).toHaveBeenCalledTimes(1))
    expect(replaceLoanPeriods.mock.calls[0][1][1]).toMatchObject({ rate_type: 'indexed', index_method: 'fixing' })
  })

  it('keeps a saved fixing period on the fixing when it is edited', async () => {
    loanPeriods.mockResolvedValue([{ ...indexed, index_method: 'fixing' }])
    renderWithProviders(<LoanTermsSection accountId="loan" currency="EUR" />)

    fireEvent.click(await screen.findByRole('button', { name: t('loans.editPeriod') }))
    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getByLabelText(t('loans.indexMethod'))).toHaveValue('fixing')
    fireEvent.click(within(dialog).getByRole('button', { name: t('common.save') }))

    await waitFor(() => expect(replaceLoanPeriods).toHaveBeenCalledTimes(1))
    expect(replaceLoanPeriods.mock.calls[0][1][0]).toMatchObject({ index_method: 'fixing' })
  })

  it('sends no index method for fixed and custom periods', async () => {
    loanPeriods.mockResolvedValue([{ ...indexed, index_method: 'fixing' }, { ...fixed, start_date: '2026-01-01' }])
    renderWithProviders(<LoanTermsSection accountId="loan" currency="EUR" />)

    // The stored fixing period moves to a custom index: the method goes with it.
    fireEvent.click((await screen.findAllByRole('button', { name: t('loans.editPeriod') }))[0])
    const dialog = await screen.findByRole('dialog')
    fireEvent.change(within(dialog).getByLabelText(t('loans.indexCode')), { target: { value: 'CUSTOM' } })
    expect(within(dialog).queryByLabelText(t('loans.indexMethod'))).not.toBeInTheDocument()
    fireEvent.change(within(dialog).getByLabelText(t('loans.resetMonths')), { target: { value: '3' } })
    fireEvent.click(within(dialog).getByRole('button', { name: t('common.save') }))

    await waitFor(() => expect(replaceLoanPeriods).toHaveBeenCalledTimes(1))
    const periods = replaceLoanPeriods.mock.calls[0][1]
    expect(periods[0]).toMatchObject({ index_code: 'CUSTOM', index_method: null })
    expect(periods[1]).toMatchObject({ rate_type: 'fixed', index_method: null })
  })

  it('opens the rate entry on a date asked for from the schedule', async () => {
    const { rerender } = renderWithProviders(<LoanTermsSection accountId="loan" currency="EUR" />)
    await screen.findByText(t('loans.overridesTitle'))
    expect(screen.getByLabelText(t('loans.overrideDate'))).toHaveValue('')

    rerender(<LoanTermsSection accountId="loan" currency="EUR" enterRateFor={{ date: '2024-04-15', nonce: 1 }} />)
    await waitFor(() => expect(screen.getByLabelText(t('loans.overrideDate'))).toHaveValue('2024-04-15'))
  })
})
