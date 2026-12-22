CREATE TABLE IF NOT EXISTS stg_standardized_vendor_invoices (
    invoice_id           VARCHAR(20) PRIMARY KEY,
    raw_vendor_name      VARCHAR(150) NOT NULL,
    matched_vendor_id    VARCHAR(20) NOT NULL,
    matched_vendor_name  VARCHAR(150) NOT NULL,
    similarity_score     NUMERIC(5, 2) NOT NULL,
    match_method         VARCHAR(20) NOT NULL,
    invoice_amount_usd   NUMERIC(12, 2) NOT NULL,
    invoice_date         DATE NOT NULL,
    processed_at         TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);
