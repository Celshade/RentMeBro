import { STRIPE_ENABLED } from '../api/features';
import { isLineItemPaid, lineItemRails } from '../api/invoice';
import type { Invoice } from '../api/types';
import { PaymentRailGlyph } from '../components/PaymentRailGlyph';
import { PayInvoiceBtc } from './PayInvoiceBtc';
// Stripe disabled (v0.1): re-enable by restoring these imports, the
// `mode`/`payFull` state and the Cash App panel below (the dormant
// component lives in `PayInvoiceCashApp.tsx`).
// import { useState } from 'react';
// import { formatMoney } from '../api/format';
// import { PaymentLegSummary } from '../components/PaymentLegSummary';
// import { PayInvoiceCashApp } from './PayInvoiceCashApp';


/**
 * Renders the payment options for an invoice: a "Pay with BTC" panel
 * once the landlord has actually assigned BTC to at least one line
 * item -- an attached address alone isn't enough, since attaching one
 * with nothing scoped is a real, reachable state. Cash App Pay is
 * shown greyed out as "Unavailable" while Stripe is disabled (v0.1);
 * anything not BTC-assigned is paid to the landlord directly and
 * recorded by them as paid.
 * @param props.invoice - The invoice to pay.
 * @param props.onPaid - Called after the renter successfully pays.
 * @param props.onClose - Called once a cancelled payment attempt has
 *   been torn down server-side, so the caller can collapse the panel.
 */
export function PayInvoice({
  invoice,
  onPaid,
  onClose,
}: {
  invoice: Invoice;
  onPaid: () => void;
  onClose: () => void;
}) {
  const hasBtcOption =
    invoice.btc_scope_line_items.length > 0 &&
    Number(invoice.btc_full_owed_usd) > 0;

  // Stripe disabled (v0.1): re-enable by uncommenting.
  // const [mode, setMode] = useState<'cashapp' | 'btc'>(
  //   Number(invoice.btc_owed_usd) > 0 &&
  //     Number(invoice.stripe_portion_usd) === 0
  //     ? 'btc'
  //     : 'cashapp'
  // );
  // const [payFull, setPayFull] = useState(false);
  //
  // The card leg only genuinely has nothing to bill when every unpaid
  // item is BTC-locked -- a merely BTC-*assigned* invoice still owes
  // the full total by card, so the tab stays up.
  // const cardOwesNothing = Number(invoice.card_full_owed_usd) === 0;
  // const canPayFullByCard =
  //   Number(invoice.card_full_owed_usd) >
  //   Number(invoice.stripe_portion_usd);

  return (
    <div>
      <ul className="list">
        {invoice.line_items.map((item) => {
          const paid = isLineItemPaid(invoice, item.id);
          const itemRails = lineItemRails(invoice, item);
          const lockLabel =
            item.payment_lock === 'btc'
              ? 'BTC only'
              : item.payment_lock === 'card'
                ? STRIPE_ENABLED
                  ? 'Card only'
                  : 'Card only (unavailable)'
                : null;
          return (
            <li key={item.id} className="list-row">
              <span>
                <span className="list-row__rails">
                  {itemRails.btc && (
                    <PaymentRailGlyph rail="btc" label="Payable in Bitcoin" />
                  )}
                  {itemRails.card && (
                    <PaymentRailGlyph
                      rail="card"
                      label="Payable by card (Cash App)"
                    />
                  )}
                </span>
                {item.description}
              </span>
              <span className="renter-dashboard__invoice-actions">
                ${item.amount}
                {paid && (
                  <span className="status-badge status-badge--paid">
                    Paid
                  </span>
                )}
                {!paid && lockLabel && (
                  <span className="status-badge status-badge--pending">
                    {lockLabel}
                  </span>
                )}
              </span>
            </li>
          );
        })}
      </ul>
      {/* Stripe disabled (v0.1): the "both a BTC and a card payment are
          needed" and "set to be paid in BTC" notices, the pay-full
          checkbox, the card PaymentLegSummary and the PayInvoiceCashApp
          mount lived here; restore them from git history alongside the
          state above. */}
      {hasBtcOption && (
        <div
          className="pay-invoice__mode-toggle"
          role="group"
          aria-label="Payment method"
        >
          <button type="button" disabled>
            Pay with Cash App
            <span className="badge">Unavailable</span>
          </button>
          <button type="button" aria-pressed={true}>
            Pay with BTC
          </button>
        </div>
      )}
      {hasBtcOption ? (
        <PayInvoiceBtc
          invoiceId={invoice.id}
          lineItems={invoice.line_items}
          fullOwedUsd={invoice.btc_full_owed_usd}
          onPaid={onPaid}
          onClose={onClose}
        />
      ) : (
        <p role="alert">
          This invoice has no online payment method available right now.
          Contact your landlord to arrange payment.
        </p>
      )}
    </div>
  );
}
