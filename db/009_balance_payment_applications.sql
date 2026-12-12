-- Allow independent deposit + balance payment_applications on the same order_revision,
-- while still enforcing at most one application per (shop_id, payment_request_id).
ALTER TABLE payment_applications
    DROP CONSTRAINT IF EXISTS payment_applications_shop_id_order_id_order_revision_key;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint
        WHERE conname = 'payment_applications_shop_id_payment_request_id_key'
    ) THEN
        ALTER TABLE payment_applications
            ADD CONSTRAINT payment_applications_shop_id_payment_request_id_key
            UNIQUE (shop_id, payment_request_id);
    END IF;
END $$;
