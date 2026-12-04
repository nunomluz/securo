/**
 * "Split as mortgage payment": a rule action that files a matching payment's
 * principal and interest against a chosen loan. The backend only accepts a loan
 * that is linked to a property and not connected to a bank, so the picker lists
 * only those.
 */
import { screen } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'

import { RuleDialog } from '@/components/rule-dialog'
import { renderWithProviders, t } from '@/test/utils'

vi.mock('@/contexts/auth-context', () => ({
  useAuth: () => ({ user: { preferences: { currency_display: 'USD' } } }),
}))

const accounts = [
  { id: 'chk', name: 'Checking', type: 'checking', secured_asset_id: null, connection_id: null },
  { id: 'loan-ok', name: 'Home mortgage', type: 'loan', secured_asset_id: 'prop-1', connection_id: null },
  { id: 'loan-no-property', name: 'Personal loan', type: 'loan', secured_asset_id: null, connection_id: null },
  { id: 'loan-connected', name: 'Bank-managed mortgage', type: 'loan', secured_asset_id: 'prop-2', connection_id: 'conn-1' },
]

function renderDialog(onSave = vi.fn()) {
  const rendered = renderWithProviders(
    <RuleDialog
      open
      onClose={vi.fn()}
      rule={null}
      categories={[]}
      categoryGroups={[]}
      accounts={accounts}
      payees={[]}
      onSave={onSave}
      loading={false}
      initialData={{
        name: 'Mortgage',
        conditions: [{ field: 'description', op: 'contains', value: 'MORTGAGE' }],
        actions: [{ op: 'set_category', value: '' }],
      }}
    />,
  )
  return { ...rendered, onSave }
}

describe('RuleDialog split as mortgage payment', () => {
  it('lists only loans with a property and no bank connection', async () => {
    const { user } = renderDialog()
    const opSelect = screen.getByDisplayValue(t('rules.setCategory'))
    await user.selectOptions(opSelect, t('rules.splitLoanPayment'))

    const picker = screen.getByRole('combobox', { name: t('rules.selectMortgage') })
    const labels = Array.from((picker as HTMLSelectElement).options).map(o => o.textContent)
    expect(labels).toEqual([t('rules.selectMortgage'), 'Home mortgage'])
  })

  it('saves the chosen loan as the action value', async () => {
    const { user, onSave } = renderDialog()
    await user.selectOptions(screen.getByDisplayValue(t('rules.setCategory')), t('rules.splitLoanPayment'))
    await user.selectOptions(screen.getByRole('combobox', { name: t('rules.selectMortgage') }), 'Home mortgage')
    await user.click(screen.getByRole('button', { name: t('common.save') }))

    expect(onSave).toHaveBeenCalledWith(
      expect.objectContaining({ actions: [{ op: 'split_loan_payment', value: 'loan-ok' }] }),
    )
  })
})
