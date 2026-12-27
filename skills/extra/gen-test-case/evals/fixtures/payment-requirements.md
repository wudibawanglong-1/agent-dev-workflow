# Payment creation requirements

## REQ-PAY-1 Amount validation

- A payment amount must be greater than zero.
- Zero and negative amounts must be rejected with error code `PAYMENT_AMOUNT_INVALID`.
- Rejected requests must not persist a payment or publish a payment-created message.

## REQ-PAY-2 Successful creation

- A valid positive amount creates exactly one payment record.
- Successful creation publishes exactly one payment-created message containing the payment ID and amount.
