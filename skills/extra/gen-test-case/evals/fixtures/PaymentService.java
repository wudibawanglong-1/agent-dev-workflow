package example.payment;

import java.math.BigDecimal;

final class PaymentService {
    private final PaymentRepository repository;
    private final PaymentPublisher publisher;

    Payment create(BigDecimal amount) {
        if (amount.signum() < 0) {
            throw new IllegalArgumentException("PAYMENT_AMOUNT_INVALID");
        }

        Payment payment = repository.save(new Payment(amount));
        publisher.publish(new PaymentCreated(payment.id(), amount));
        return payment;
    }
}
