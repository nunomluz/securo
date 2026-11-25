import { useEffect, useRef, useState, type FormEvent } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useTranslation } from 'react-i18next'
import { Pencil, Trash2 } from 'lucide-react'
import { toast } from 'sonner'

import { Button } from '@/components/ui/button'
import { Dialog, DialogContent, DialogFooter, DialogHeader, DialogTitle } from '@/components/ui/dialog'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { useWorkspace } from '@/contexts/workspace-context'
import { accounts } from '@/lib/api'
import { extractApiError } from '@/lib/api-errors'
import type {
  LoanAmortization,
  LoanContractPeriod,
  LoanIndexCode,
  LoanIndexMethod,
  LoanRateOverride,
  LoanRatePeriod,
} from '@/types'

const INDEX_CODES: LoanIndexCode[] = ['EURIBOR_1M', 'EURIBOR_3M', 'EURIBOR_6M', 'EURIBOR_12M', 'CUSTOM']
// A Euribor period without reset_months resets at its tenor.
const INDEX_TENOR_MONTHS: Partial<Record<LoanIndexCode, number>> = {
  EURIBOR_1M: 1,
  EURIBOR_3M: 3,
  EURIBOR_6M: 6,
  EURIBOR_12M: 12,
}
const RATE_PERIODS: { value: LoanRatePeriod; key: string }[] = [
  { value: 'monthly', key: 'loans.ratePeriodMonthly' },
  { value: 'yearly_effective', key: 'loans.ratePeriodYearlyEffective' },
  { value: 'yearly_nominal', key: 'loans.ratePeriodYearlyNominal' },
]

const selectClass =
  'w-full border border-border rounded-md px-3 py-2 text-sm bg-card h-9 focus:outline-none focus-visible:ring-ring/30 focus-visible:ring-[2px]'

/** The API sends decimals as numbers or numeric strings. */
function toNumber(value: number | string | null | undefined): number | null {
  if (value === null || value === undefined || value === '') return null
  const parsed = Number(value)
  return Number.isFinite(parsed) ? parsed : null
}

function indexLabel(code: string, customLabel: string): string {
  return code === 'CUSTOM' ? customLabel : code.replace('EURIBOR_', 'Euribor ')
}

/** What the backend accepts: decimals as numbers, nothing it did not ask for. */
function normalizePeriod(period: LoanContractPeriod): LoanContractPeriod {
  return {
    start_date: period.start_date,
    rate_type: period.rate_type,
    fixed_rate: toNumber(period.fixed_rate),
    rate_period: period.rate_period ?? null,
    index_code: period.index_code ?? null,
    index_method: period.index_method ?? null,
    spread: toNumber(period.spread),
    reset_months: period.reset_months ?? null,
    lookback_months: period.lookback_months ?? 1,
    floor_at_zero: period.floor_at_zero ?? true,
    reset_anchor_date: period.reset_anchor_date ?? null,
    term_end_date: period.term_end_date ?? null,
    amortization: period.amortization ?? null,
  }
}

interface PeriodForm {
  start_date: string
  rate_type: 'fixed' | 'indexed'
  fixed_rate: string
  rate_period: LoanRatePeriod
  index_code: LoanIndexCode
  index_method: LoanIndexMethod
  spread: string
  reset_months: string
  lookback_months: string
  floor_at_zero: boolean
  reset_anchor_date: string
  term_end_date: string
  amortization: LoanAmortization | ''
}

function formFrom(period: LoanContractPeriod | null): PeriodForm {
  return {
    start_date: period?.start_date ?? '',
    rate_type: period?.rate_type ?? 'fixed',
    fixed_rate: String(toNumber(period?.fixed_rate) ?? ''),
    rate_period: period?.rate_period ?? 'yearly_nominal',
    index_code: period?.index_code ?? 'EURIBOR_3M',
    index_method: period?.index_method ?? 'monthly_average',
    spread: String(toNumber(period?.spread) ?? ''),
    reset_months: period?.reset_months != null ? String(period.reset_months) : '',
    lookback_months: String(period?.lookback_months ?? 1),
    floor_at_zero: period?.floor_at_zero ?? true,
    reset_anchor_date: period?.reset_anchor_date ?? '',
    term_end_date: period?.term_end_date ?? '',
    amortization: period?.amortization ?? '',
  }
}

function periodFrom(form: PeriodForm): LoanContractPeriod | null {
  if (!form.start_date) return null
  const base = {
    start_date: form.start_date,
    lookback_months: 1,
    floor_at_zero: true,
    term_end_date: form.term_end_date || null,
    amortization: form.amortization || null,
  }
  if (form.rate_type === 'fixed') {
    const rate = form.fixed_rate.trim() === '' ? NaN : Number(form.fixed_rate)
    if (!Number.isFinite(rate) || rate < 0) return null
    return {
      ...base,
      rate_type: 'fixed',
      fixed_rate: rate,
      rate_period: form.rate_period,
      index_method: null,
      reset_anchor_date: null,
    }
  }
  const spread = form.spread.trim() === '' ? 0 : Number(form.spread)
  // A fixing reads the reset day's value, so the lookback does not apply.
  const fixing = form.index_method === 'fixing' && form.index_code !== 'CUSTOM'
  const lookback = fixing ? 1 : Number(form.lookback_months)
  const resetMonths = form.reset_months.trim() === '' ? null : Number(form.reset_months)
  if (!Number.isFinite(spread) || !Number.isInteger(lookback) || lookback < 0) return null
  if (resetMonths !== null && (!Number.isInteger(resetMonths) || resetMonths < 1)) return null
  // A custom index has no tenor to fall back on.
  if (form.index_code === 'CUSTOM' && resetMonths === null) return null
  return {
    ...base,
    rate_type: 'indexed',
    index_code: form.index_code,
    // Only a Euribor index has a method; a custom one is typed in by hand.
    index_method: form.index_code === 'CUSTOM' ? null : form.index_method,
    spread,
    reset_months: resetMonths,
    lookback_months: lookback,
    floor_at_zero: form.floor_at_zero,
    reset_anchor_date: form.reset_anchor_date || null,
  }
}

function PeriodDialog({
  initial,
  onClose,
  onSubmit,
  saving,
}: {
  initial: LoanContractPeriod | null
  onClose: () => void
  onSubmit: (period: LoanContractPeriod) => void
  saving: boolean
}) {
  const { t } = useTranslation()
  const [form, setForm] = useState<PeriodForm>(() => formFrom(initial))
  const set = <K extends keyof PeriodForm>(key: K, value: PeriodForm[K]) => setForm((f) => ({ ...f, [key]: value }))
  const period = periodFrom(form)
  const usesFixing = form.index_method === 'fixing' && form.index_code !== 'CUSTOM'

  const submit = (event: FormEvent) => {
    event.preventDefault()
    if (period) onSubmit(period)
  }

  return (
    <Dialog open onOpenChange={(value) => !value && onClose()}>
      <DialogContent className="sm:max-w-md max-h-[90vh] overflow-y-auto">
        <DialogHeader>
          <DialogTitle>{t('loans.periodTitle')}</DialogTitle>
        </DialogHeader>
        <form className="space-y-4" onSubmit={submit}>
          <div className="grid grid-cols-2 gap-3">
            <div className="space-y-1">
              <Label htmlFor="loan-period-start">{t('loans.periodStart')}</Label>
              <Input
                id="loan-period-start"
                type="date"
                value={form.start_date}
                onChange={(e) => set('start_date', e.target.value)}
                required
              />
            </div>
            <div className="space-y-1">
              <Label htmlFor="loan-period-type">{t('loans.rateType')}</Label>
              <select
                id="loan-period-type"
                className={selectClass}
                value={form.rate_type}
                onChange={(e) => set('rate_type', e.target.value as PeriodForm['rate_type'])}
              >
                <option value="fixed">{t('loans.rateFixed')}</option>
                <option value="indexed">{t('loans.rateIndexed')}</option>
              </select>
            </div>
          </div>

          {form.rate_type === 'fixed' ? (
            <div className="grid grid-cols-2 gap-3">
              <div className="space-y-1">
                <Label htmlFor="loan-period-rate">{t('loans.fixedRate')}</Label>
                <Input
                  id="loan-period-rate"
                  type="number"
                  step="any"
                  min="0"
                  value={form.fixed_rate}
                  onChange={(e) => set('fixed_rate', e.target.value)}
                  required
                />
              </div>
              <div className="space-y-1">
                <Label htmlFor="loan-period-rate-period">{t('loans.ratePeriod')}</Label>
                <select
                  id="loan-period-rate-period"
                  className={selectClass}
                  value={form.rate_period}
                  onChange={(e) => set('rate_period', e.target.value as LoanRatePeriod)}
                >
                  {RATE_PERIODS.map((option) => (
                    <option key={option.value} value={option.value}>
                      {t(option.key)}
                    </option>
                  ))}
                </select>
              </div>
            </div>
          ) : (
            <>
              <div className="grid grid-cols-2 gap-3">
                <div className="space-y-1">
                  <Label htmlFor="loan-period-index">{t('loans.indexCode')}</Label>
                  <select
                    id="loan-period-index"
                    className={selectClass}
                    value={form.index_code}
                    onChange={(e) => set('index_code', e.target.value as LoanIndexCode)}
                  >
                    {INDEX_CODES.map((code) => (
                      <option key={code} value={code}>
                        {indexLabel(code, t('loans.indexCustom'))}
                      </option>
                    ))}
                  </select>
                </div>
                <div className="space-y-1">
                  <Label htmlFor="loan-period-spread">{t('loans.spread')}</Label>
                  <Input
                    id="loan-period-spread"
                    type="number"
                    step="any"
                    value={form.spread}
                    onChange={(e) => set('spread', e.target.value)}
                  />
                </div>
              </div>
              {form.index_code !== 'CUSTOM' && (
                <div className="space-y-1">
                  <Label htmlFor="loan-period-method">{t('loans.indexMethod')}</Label>
                  <select
                    id="loan-period-method"
                    className={selectClass}
                    value={form.index_method}
                    onChange={(e) => set('index_method', e.target.value as LoanIndexMethod)}
                  >
                    <option value="monthly_average">{t('loans.indexMethodAverage')}</option>
                    <option value="fixing">{t('loans.indexMethodFixing')}</option>
                  </select>
                </div>
              )}
              <div className="grid grid-cols-2 gap-3">
                <div className="space-y-1">
                  <Label htmlFor="loan-period-reset">{t('loans.resetMonths')}</Label>
                  <Input
                    id="loan-period-reset"
                    type="number"
                    step="1"
                    min="1"
                    value={form.reset_months}
                    onChange={(e) => set('reset_months', e.target.value)}
                    required={form.index_code === 'CUSTOM'}
                  />
                </div>
                {!usesFixing && (
                  <div className="space-y-1">
                    <Label htmlFor="loan-period-lookback">{t('loans.lookback')}</Label>
                    <Input
                      id="loan-period-lookback"
                      type="number"
                      step="1"
                      min="0"
                      max="12"
                      value={form.lookback_months}
                      onChange={(e) => set('lookback_months', e.target.value)}
                    />
                  </div>
                )}
              </div>
              <p className="text-xs text-muted-foreground">{t('loans.resetMonthsHint')}</p>
              <label className="flex items-center gap-2 text-sm">
                <input
                  type="checkbox"
                  checked={form.floor_at_zero}
                  onChange={(e) => set('floor_at_zero', e.target.checked)}
                />
                {t('loans.floorAtZero')}
              </label>
            </>
          )}

          <details className="space-y-3">
            <summary className="cursor-pointer text-xs font-medium text-muted-foreground">{t('loans.moreOptions')}</summary>
            <div className="grid grid-cols-2 gap-3 pt-2">
              {form.rate_type === 'indexed' && (
                <div className="space-y-1">
                  <Label htmlFor="loan-period-anchor">{t('loans.resetAnchor')}</Label>
                  <Input
                    id="loan-period-anchor"
                    type="date"
                    value={form.reset_anchor_date}
                    onChange={(e) => set('reset_anchor_date', e.target.value)}
                  />
                </div>
              )}
              <div className="space-y-1">
                <Label htmlFor="loan-period-end">{t('loans.termEnd')}</Label>
                <Input
                  id="loan-period-end"
                  type="date"
                  value={form.term_end_date}
                  onChange={(e) => set('term_end_date', e.target.value)}
                />
              </div>
              <div className="space-y-1">
                <Label htmlFor="loan-period-amortization">{t('loans.amortization')}</Label>
                <select
                  id="loan-period-amortization"
                  className={selectClass}
                  value={form.amortization}
                  onChange={(e) => set('amortization', e.target.value as LoanAmortization | '')}
                >
                  <option value="">{t('loans.amortizationKeep')}</option>
                  <option value="price">{t('loans.amortizationPrice')}</option>
                  <option value="sac">{t('loans.amortizationSac')}</option>
                </select>
              </div>
            </div>
          </details>

          <DialogFooter>
            <Button type="button" variant="outline" onClick={onClose}>
              {t('common.cancel')}
            </Button>
            <Button type="submit" disabled={!period || saving}>
              {saving ? t('common.loading') : t('common.save')}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  )
}

/** A list that is still loading, or failed to, with a way to ask again. */
function NotLoaded({ failed, onRetry }: { failed: boolean; onRetry: () => void }) {
  const { t } = useTranslation()
  if (!failed) return <p className="text-sm text-muted-foreground">{t('common.loading')}</p>
  return (
    <div className="flex items-center gap-2 text-sm text-destructive">
      <span>{t('common.error')}</span>
      <Button type="button" size="sm" variant="outline" onClick={onRetry}>
        {t('common.retry')}
      </Button>
    </div>
  )
}

/**
 * The contract's rate terms: the periods the schedule is built from (fixed or
 * indexed to Euribor) and the rates the lender actually charged, which win
 * over the computed ones. Saving either list recomputes the schedule.
 */
export function LoanTermsSection({
  accountId,
  dateLocale,
  enterRateFor,
}: {
  accountId: string
  currency: string
  dateLocale?: string
  /** Asks for the rate entry to open on a reset date; `nonce` makes the same date ask again. */
  enterRateFor?: { date: string; nonce: number } | null
}) {
  const { t } = useTranslation()
  const queryClient = useQueryClient()
  const { canWrite } = useWorkspace()
  const [editing, setEditing] = useState<{ index: number | null } | null>(null)
  const [overrideDate, setOverrideDate] = useState('')
  const [overrideRate, setOverrideRate] = useState('')
  const [handledRequest, setHandledRequest] = useState<number | null>(null)
  const overrideRateRef = useRef<HTMLInputElement>(null)
  // A request from the schedule card fills the date once, then the rate is up to the person.
  if (enterRateFor && enterRateFor.nonce !== handledRequest) {
    setHandledRequest(enterRateFor.nonce)
    setOverrideDate(enterRateFor.date)
  }
  const requestNonce = enterRateFor?.nonce
  useEffect(() => {
    if (requestNonce === undefined) return
    overrideRateRef.current?.focus()
    overrideRateRef.current?.scrollIntoView?.({ block: 'center' })
  }, [requestNonce])

  const periodsKey = ['accounts', accountId, 'loan-periods']
  const overridesKey = ['accounts', accountId, 'loan-rate-overrides']
  const periodsQuery = useQuery({ queryKey: periodsKey, queryFn: () => accounts.loanPeriods(accountId) })
  const overridesQuery = useQuery({
    queryKey: overridesKey,
    queryFn: () => accounts.loanRateOverrides(accountId),
  })
  const periods = periodsQuery.data ?? []
  const overrides = overridesQuery.data ?? []
  // A save replaces the whole list, so it never starts from a list that has not loaded.
  const periodsLoaded = periodsQuery.isSuccess
  const overridesLoaded = overridesQuery.isSuccess

  const refresh = () => {
    queryClient.invalidateQueries({ queryKey: periodsKey })
    queryClient.invalidateQueries({ queryKey: overridesKey })
    queryClient.invalidateQueries({ queryKey: ['accounts', accountId, 'loan-schedule'] })
  }
  const onError = (error: unknown) => toast.error(extractApiError(error, t('common.error')))

  const savePeriods = useMutation({
    mutationFn: (next: LoanContractPeriod[]) => accounts.replaceLoanPeriods(accountId, next),
    onSuccess: () => {
      refresh()
      setEditing(null)
      toast.success(t('loans.termsSaved'))
    },
    onError,
  })
  const saveOverrides = useMutation({
    mutationFn: (next: LoanRateOverride[]) => accounts.replaceLoanRateOverrides(accountId, next),
    onSuccess: () => {
      refresh()
      setOverrideDate('')
      setOverrideRate('')
      toast.success(t('loans.termsSaved'))
    },
    onError,
  })

  const submitPeriod = (period: LoanContractPeriod) => {
    if (!periodsLoaded) return
    const next = periods.map(normalizePeriod)
    if (editing?.index != null) next[editing.index] = period
    else next.push(period)
    next.sort((a, b) => a.start_date.localeCompare(b.start_date))
    savePeriods.mutate(next)
  }
  const removePeriod = (index: number) => savePeriods.mutate(periods.filter((_, i) => i !== index).map(normalizePeriod))

  const normalizedOverrides = overrides.map((o) => ({ effective_date: o.effective_date, rate: toNumber(o.rate) ?? 0 }))
  const overrideValue = overrideRate.trim() === '' ? NaN : Number(overrideRate)
  const overrideValid = overridesLoaded && overrideDate !== '' && Number.isFinite(overrideValue)
  const addOverride = (event: FormEvent) => {
    event.preventDefault()
    if (!overrideValid) return
    const next = [
      ...normalizedOverrides.filter((o) => o.effective_date !== overrideDate),
      { effective_date: overrideDate, rate: overrideValue },
    ].sort((a, b) => a.effective_date.localeCompare(b.effective_date))
    saveOverrides.mutate(next)
  }

  const day = (value: string) => new Date(value + 'T00:00:00').toLocaleDateString(dateLocale)
  const periodLabel = (value: string | null | undefined) =>
    t(RATE_PERIODS.find((p) => p.value === value)?.key ?? 'loans.ratePeriodYearlyNominal')

  const summary = (period: LoanContractPeriod): string => {
    if (period.rate_type === 'fixed') {
      return t('loans.periodFixedSummary', {
        rate: String(toNumber(period.fixed_rate) ?? 0),
        period: periodLabel(period.rate_period),
      })
    }
    const spread = toNumber(period.spread) ?? 0
    return t('loans.periodIndexedSummary', {
      index: indexLabel(period.index_code ?? 'CUSTOM', t('loans.indexCustom')),
      spread: `${spread > 0 ? '+' : ''}${spread}`,
      months: period.reset_months ?? INDEX_TENOR_MONTHS[period.index_code ?? 'CUSTOM'] ?? '—',
    })
  }

  return (
    <div className="bg-card rounded-xl border border-border shadow-sm mb-6 p-5 space-y-5">
      <div className="space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div>
            <h2 className="text-base font-bold text-foreground">{t('loans.termsTitle')}</h2>
            <p className="text-xs text-muted-foreground">{t('loans.termsHint')}</p>
          </div>
          {canWrite && (
            <Button
              type="button"
              size="sm"
              variant="outline"
              disabled={!periodsLoaded}
              onClick={() => setEditing({ index: null })}
            >
              {t('loans.addPeriod')}
            </Button>
          )}
        </div>
        {!periodsLoaded ? (
          <NotLoaded failed={periodsQuery.isError} onRetry={() => periodsQuery.refetch()} />
        ) : periods.length === 0 ? (
          <p className="text-sm text-muted-foreground">{t('loans.periodsEmpty')}</p>
        ) : (
          <ul className="divide-y divide-border rounded-lg border border-border">
            {periods.map((period, index) => (
              <li key={period.start_date} className="flex items-center justify-between gap-3 px-3 py-2 text-sm">
                <div>
                  <div className="font-medium text-foreground">{t('loans.periodFrom', { date: day(period.start_date) })}</div>
                  <div className="text-xs text-muted-foreground tabular-nums">{summary(period)}</div>
                </div>
                {canWrite && (
                  <div className="flex items-center gap-1">
                    <Button
                      type="button"
                      size="icon"
                      variant="ghost"
                      aria-label={t('loans.editPeriod')}
                      onClick={() => setEditing({ index })}
                    >
                      <Pencil />
                    </Button>
                    <Button
                      type="button"
                      size="icon"
                      variant="ghost"
                      aria-label={t('loans.removePeriod')}
                      disabled={savePeriods.isPending}
                      onClick={() => removePeriod(index)}
                    >
                      <Trash2 />
                    </Button>
                  </div>
                )}
              </li>
            ))}
          </ul>
        )}
      </div>

      <div className="space-y-3 border-t border-border pt-4">
        <div>
          <h3 className="text-sm font-semibold text-foreground">{t('loans.overridesTitle')}</h3>
          <p className="text-xs text-muted-foreground">{t('loans.overridesHint')}</p>
        </div>
        {!overridesLoaded && (
          <NotLoaded failed={overridesQuery.isError} onRetry={() => overridesQuery.refetch()} />
        )}
        {overrides.length > 0 && (
          <ul className="divide-y divide-border rounded-lg border border-border">
            {normalizedOverrides.map((override) => (
              <li key={override.effective_date} className="flex items-center justify-between gap-3 px-3 py-2 text-sm">
                <span className="tabular-nums">
                  {t('loans.overrideSummary', { date: day(override.effective_date), rate: String(override.rate) })}
                </span>
                {canWrite && (
                  <Button
                    type="button"
                    size="icon"
                    variant="ghost"
                    aria-label={t('loans.removeOverride')}
                    disabled={saveOverrides.isPending}
                    onClick={() =>
                      saveOverrides.mutate(normalizedOverrides.filter((o) => o.effective_date !== override.effective_date))
                    }
                  >
                    <Trash2 />
                  </Button>
                )}
              </li>
            ))}
          </ul>
        )}
        {canWrite && (
          <form className="flex flex-wrap items-end gap-3" onSubmit={addOverride}>
            <div className="space-y-1">
              <Label htmlFor="loan-override-date">{t('loans.overrideDate')}</Label>
              <Input
                id="loan-override-date"
                type="date"
                value={overrideDate}
                onChange={(e) => setOverrideDate(e.target.value)}
              />
            </div>
            <div className="space-y-1">
              <Label htmlFor="loan-override-rate">{t('loans.overrideRate')}</Label>
              <Input
                id="loan-override-rate"
                ref={overrideRateRef}
                type="number"
                step="any"
                value={overrideRate}
                onChange={(e) => setOverrideRate(e.target.value)}
              />
            </div>
            <Button type="submit" size="sm" disabled={!overrideValid || saveOverrides.isPending}>
              {t('loans.addOverride')}
            </Button>
          </form>
        )}
      </div>

      {editing && (
        <PeriodDialog
          initial={editing.index != null ? (periods[editing.index] ?? null) : null}
          onClose={() => setEditing(null)}
          onSubmit={submitPeriod}
          saving={savePeriods.isPending}
        />
      )}
    </div>
  )
}
