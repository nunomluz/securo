import { useState, type FormEvent } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useTranslation } from 'react-i18next'
import { useNavigate } from 'react-router-dom'
import { toast } from 'sonner'

import { Button } from '@/components/ui/button'
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from '@/components/ui/dialog'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { useEffectiveTimezone } from '@/hooks/use-timezone'
import { accounts } from '@/lib/api'
import { extractApiError } from '@/lib/api-errors'
import { todayInTimezone } from '@/lib/date-utils'
import { invalidateFinancialQueries } from '@/lib/invalidate-queries'
import { formatCurrency } from '@/lib/format'
import type { LoanAmortization, LoanRatePeriod, LoanRefinance } from '@/types'

const selectClass =
  'w-full border border-border rounded-md px-3 py-2 text-sm bg-card h-9 focus:outline-none focus-visible:ring-ring/30 focus-visible:ring-[2px]'

/** Blank means "not given"; anything else must be a finite number. */
function optionalNumber(value: string): number | null | undefined {
  if (value.trim() === '') return null
  const parsed = Number(value)
  return Number.isFinite(parsed) ? parsed : undefined
}

/**
 * Moves a loan to another lender: the old loan is closed and settled by a
 * transfer from the new one. The payoff defaults to the debt on the old loan;
 * contract periods (Euribor and the like) are added on the new loan's page.
 */
export function LoanRefinanceDialog({
  accountId,
  amortization: currentAmortization,
  currency,
  locale,
  dateLocale,
  onClose,
}: {
  accountId: string
  /** The old loan's amortization, which the new one starts from. */
  amortization?: LoanAmortization | null
  currency: string
  locale: string
  /** The app's date locale, for the date in the confirmation. */
  dateLocale?: string
  onClose: () => void
}) {
  const { t } = useTranslation()
  const queryClient = useQueryClient()
  const navigate = useNavigate()
  // The backend refuses a future date, in the workspace timezone.
  const today = todayInTimezone(useEffectiveTimezone())

  const { data: schedule } = useQuery({
    queryKey: ['accounts', accountId, 'loan-schedule'],
    queryFn: () => accounts.loanSchedule(accountId),
  })

  const [confirming, setConfirming] = useState(false)
  const [name, setName] = useState('')
  const [lender, setLender] = useState('')
  const [pickedDate, setPickedDate] = useState<string | null>(null)
  const [pickedPayoff, setPickedPayoff] = useState<string | null>(null)
  const [originalAmount, setOriginalAmount] = useState('')
  const [rate, setRate] = useState('')
  const [ratePeriod, setRatePeriod] = useState<LoanRatePeriod>('yearly_nominal')
  const [termMonths, setTermMonths] = useState('')
  const [firstPayment, setFirstPayment] = useState('')
  const [amortization, setAmortization] = useState<LoanAmortization>(currentAmortization ?? 'price')

  const date = pickedDate ?? today
  // Follows the loan's debt until the person types a payoff.
  const payoffText = pickedPayoff ?? (schedule ? String(schedule.current_debt) : '')
  const payoff = payoffText.trim() === '' ? NaN : Number(payoffText)
  const original = optionalNumber(originalAmount)
  const interest = optionalNumber(rate)
  const term = optionalNumber(termMonths)

  const valid =
    name.trim() !== '' &&
    date !== '' &&
    (!today || date <= today) &&
    Number.isFinite(payoff) &&
    payoff > 0 &&
    // The same bounds the API checks.
    original !== undefined &&
    (original === null || original > 0) &&
    interest !== undefined &&
    (interest === null || (interest >= 0 && interest <= 100)) &&
    term !== undefined &&
    (term === null || (Number.isInteger(term) && term >= 1 && term <= 600))

  const mutation = useMutation({
    mutationFn: () => {
      const body: LoanRefinance = {
        name: name.trim(),
        institution_name: lender.trim() || null,
        date,
        payoff_amount: payoff,
        loan_original_amount: original ?? null,
        loan_interest_rate: interest ?? null,
        loan_rate_period: interest != null ? ratePeriod : null,
        loan_term_months: term ?? null,
        loan_first_payment_date: firstPayment || null,
        loan_amortization: amortization,
        periods: [],
      }
      return accounts.refinance(accountId, body)
    },
    onSuccess: (created) => {
      // The refinance records a transfer between the two loans.
      invalidateFinancialQueries(queryClient)
      toast.success(t('loans.refinanceDone'))
      onClose()
      navigate(`/accounts/${created.id}`)
    },
    onError: (error) => toast.error(extractApiError(error, t('common.error'))),
  })

  const submit = (event: FormEvent) => {
    event.preventDefault()
    if (!valid) return
    if (!confirming) setConfirming(true)
    else mutation.mutate()
  }

  return (
    <Dialog open onOpenChange={(value) => !value && onClose()}>
      <DialogContent className="sm:max-w-md max-h-[90vh] overflow-y-auto">
        <DialogHeader>
          <DialogTitle>{t('loans.refinanceTitle')}</DialogTitle>
          <DialogDescription>{t('loans.refinanceHint')}</DialogDescription>
        </DialogHeader>
        <form className="space-y-4" onSubmit={submit}>
          {confirming ? (
            <p className="text-sm text-foreground" role="status">
              {t('loans.refinanceConfirm', { payoff: formatCurrency(payoff, currency, locale), date: new Date(date + 'T00:00:00').toLocaleDateString(dateLocale) })}
            </p>
          ) : (
            <>
              <div className="space-y-1">
                <Label htmlFor="loan-refinance-name">{t('loans.refinanceName')}</Label>
                <Input
                  id="loan-refinance-name"
                  value={name}
                  maxLength={255}
                  onChange={(e) => setName(e.target.value)}
                  required
                />
              </div>
              <div className="space-y-1">
                <Label htmlFor="loan-refinance-lender">{t('loans.refinanceLender')}</Label>
                <Input
                  id="loan-refinance-lender"
                  value={lender}
                  maxLength={255}
                  onChange={(e) => setLender(e.target.value)}
                />
              </div>
              <div className="grid grid-cols-2 gap-3">
                <div className="space-y-1">
                  <Label htmlFor="loan-refinance-date">{t('loans.refinanceDate')}</Label>
                  <Input
                    id="loan-refinance-date"
                    type="date"
                    max={today || undefined}
                    value={date}
                    onChange={(e) => setPickedDate(e.target.value)}
                    required
                  />
                </div>
                <div className="space-y-1">
                  <Label htmlFor="loan-refinance-payoff">{t('loans.refinancePayoff')}</Label>
                  <Input
                    id="loan-refinance-payoff"
                    type="number"
                    step="0.01"
                    min="0.01"
                    value={payoffText}
                    onChange={(e) => setPickedPayoff(e.target.value)}
                    required
                  />
                </div>
              </div>
              <div className="grid grid-cols-2 gap-3">
                <div className="space-y-1">
                  <Label htmlFor="loan-refinance-amount">{t('loans.refinanceOriginalAmount')}</Label>
                  <Input
                    id="loan-refinance-amount"
                    type="number"
                    step="0.01"
                    min="0.01"
                    value={originalAmount}
                    onChange={(e) => setOriginalAmount(e.target.value)}
                  />
                </div>
                <div className="space-y-1">
                  <Label htmlFor="loan-refinance-term">{t('loans.refinanceTermMonths')}</Label>
                  <Input
                    id="loan-refinance-term"
                    type="number"
                    step="1"
                    min="1"
                    max="600"
                    value={termMonths}
                    onChange={(e) => setTermMonths(e.target.value)}
                  />
                </div>
              </div>
              <div className="grid grid-cols-2 gap-3">
                <div className="space-y-1">
                  <Label htmlFor="loan-refinance-rate">{t('loans.refinanceRate')}</Label>
                  <Input
                    id="loan-refinance-rate"
                    type="number"
                    step="any"
                    min="0"
                    max="100"
                    value={rate}
                    onChange={(e) => setRate(e.target.value)}
                  />
                </div>
                <div className="space-y-1">
                  <Label htmlFor="loan-refinance-rate-period">{t('loans.ratePeriod')}</Label>
                  <select
                    id="loan-refinance-rate-period"
                    className={selectClass}
                    value={ratePeriod}
                    onChange={(e) => setRatePeriod(e.target.value as LoanRatePeriod)}
                  >
                    <option value="monthly">{t('loans.ratePeriodMonthly')}</option>
                    <option value="yearly_effective">{t('loans.ratePeriodYearlyEffective')}</option>
                    <option value="yearly_nominal">{t('loans.ratePeriodYearlyNominal')}</option>
                  </select>
                </div>
              </div>
              <div className="grid grid-cols-2 gap-3">
                <div className="space-y-1">
                  <Label htmlFor="loan-refinance-first">{t('loans.refinanceFirstPayment')}</Label>
                  <Input
                    id="loan-refinance-first"
                    type="date"
                    value={firstPayment}
                    onChange={(e) => setFirstPayment(e.target.value)}
                  />
                </div>
                <div className="space-y-1">
                  <Label htmlFor="loan-refinance-amortization">{t('loans.amortization')}</Label>
                  <select
                    id="loan-refinance-amortization"
                    className={selectClass}
                    value={amortization}
                    onChange={(e) => setAmortization(e.target.value as LoanAmortization)}
                  >
                    <option value="price">{t('loans.amortizationPrice')}</option>
                    <option value="sac">{t('loans.amortizationSac')}</option>
                  </select>
                </div>
              </div>
            </>
          )}
          <DialogFooter>
            {confirming ? (
              <Button type="button" variant="outline" disabled={mutation.isPending} onClick={() => setConfirming(false)}>
                {t('loans.refinanceBack')}
              </Button>
            ) : (
              <Button type="button" variant="outline" onClick={onClose}>
                {t('common.cancel')}
              </Button>
            )}
            <Button type="submit" disabled={!valid || mutation.isPending}>
              {mutation.isPending
                ? t('common.loading')
                : confirming
                  ? t('loans.refinanceSubmit')
                  : t('loans.refinanceContinue')}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  )
}
