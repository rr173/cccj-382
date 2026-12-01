"""SQLite schema and connection factory for the clearing service."""

from __future__ import annotations

import sqlite3
from pathlib import Path

SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS counters (
    name TEXT PRIMARY KEY,
    next_value INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS idempotency_keys (
    key TEXT PRIMARY KEY,
    endpoint TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    response_status INTEGER NOT NULL,
    response_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    created_seq INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS operation_log (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    op_type TEXT NOT NULL,
    entity_id TEXT,
    idempotency_key TEXT,
    created_at TEXT NOT NULL,
    detail_json TEXT
);

CREATE TABLE IF NOT EXISTS partners (
    partner_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    created_at TEXT NOT NULL,
    created_seq INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS contracts (
    contract_id TEXT PRIMARY KEY,
    work_title TEXT NOT NULL DEFAULT '',
    version INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    created_seq INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS contract_ratios (
    contract_id TEXT NOT NULL REFERENCES contracts(contract_id),
    partner_id TEXT NOT NULL REFERENCES partners(partner_id),
    position INTEGER NOT NULL CHECK(position >= 0),
    ratio_num INTEGER NOT NULL CHECK(ratio_num > 0),
    ratio_den INTEGER NOT NULL CHECK(ratio_den > 0),
    PRIMARY KEY (contract_id, partner_id)
);

CREATE TABLE IF NOT EXISTS receipts (
    receipt_id TEXT PRIMARY KEY,
    order_id TEXT,
    payer TEXT,
    currency TEXT NOT NULL,
    amount_cents INTEGER NOT NULL CHECK(amount_cents > 0),
    received_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    created_seq INTEGER NOT NULL,
    idempotency_key TEXT UNIQUE
);

CREATE TABLE IF NOT EXISTS deliveries (
    delivery_id TEXT PRIMARY KEY,
    receipt_id TEXT NOT NULL REFERENCES receipts(receipt_id),
    contract_id TEXT NOT NULL REFERENCES contracts(contract_id),
    delivered_at TEXT NOT NULL,
    delivered_epoch REAL NOT NULL,
    created_at TEXT NOT NULL,
    created_seq INTEGER NOT NULL,
    idempotency_key TEXT UNIQUE,
    ratio_snapshot_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS delivery_ratios (
    delivery_id TEXT NOT NULL REFERENCES deliveries(delivery_id),
    partner_id TEXT NOT NULL REFERENCES partners(partner_id),
    position INTEGER NOT NULL CHECK(position >= 0),
    ratio_num INTEGER NOT NULL CHECK(ratio_num > 0),
    ratio_den INTEGER NOT NULL CHECK(ratio_den > 0),
    PRIMARY KEY (delivery_id, partner_id)
);

CREATE TABLE IF NOT EXISTS pieces (
    piece_no INTEGER PRIMARY KEY,
    delivery_id TEXT NOT NULL REFERENCES deliveries(delivery_id),
    receipt_id TEXT NOT NULL REFERENCES receipts(receipt_id),
    contract_id TEXT NOT NULL REFERENCES contracts(contract_id),
    amount_cents INTEGER NOT NULL CHECK(amount_cents > 0),
    delivered_at TEXT NOT NULL,
    delivered_epoch REAL NOT NULL,
    created_at TEXT NOT NULL,
    created_seq INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'delivered'
        CHECK(status IN ('delivered', 'cancelled_pre', 'settled', 'refunded')),
    voucher_id TEXT REFERENCES settlement_vouchers(voucher_id),
    settled_at TEXT,
    return_id TEXT,
    cancelled_at TEXT,
    cancel_reason TEXT
);

CREATE INDEX IF NOT EXISTS idx_pieces_receipt_order
    ON pieces(receipt_id, status, delivered_epoch DESC, piece_no DESC);
CREATE INDEX IF NOT EXISTS idx_pieces_voucher ON pieces(voucher_id);
CREATE INDEX IF NOT EXISTS idx_pieces_status ON pieces(status);

CREATE TABLE IF NOT EXISTS piece_returns (
    return_id TEXT PRIMARY KEY,
    receipt_id TEXT NOT NULL REFERENCES receipts(receipt_id),
    piece_no INTEGER NOT NULL UNIQUE REFERENCES pieces(piece_no),
    stage TEXT NOT NULL CHECK(stage IN ('pre_settlement', 'post_settlement')),
    reason TEXT,
    amount_cents INTEGER NOT NULL CHECK(amount_cents > 0),
    created_at TEXT NOT NULL,
    created_seq INTEGER NOT NULL,
    idempotency_key TEXT UNIQUE
);

CREATE TABLE IF NOT EXISTS settlement_vouchers (
    voucher_id TEXT PRIMARY KEY,
    period_id TEXT,
    target_currency TEXT NOT NULL,
    frozen_at TEXT NOT NULL,
    frozen_epoch REAL NOT NULL,
    created_at TEXT NOT NULL,
    created_seq INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'signed' CHECK(status = 'signed'),
    piece_count INTEGER NOT NULL,
    line_count INTEGER NOT NULL,
    total_exact_num INTEGER NOT NULL,
    total_exact_den INTEGER NOT NULL,
    floor_total_cents INTEGER NOT NULL,
    distributed_cents INTEGER NOT NULL,
    allocated_total_cents INTEGER NOT NULL,
    difference_num INTEGER NOT NULL,
    difference_den INTEGER NOT NULL,
    request_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS voucher_rates (
    voucher_id TEXT NOT NULL REFERENCES settlement_vouchers(voucher_id),
    original_currency TEXT NOT NULL,
    rate_num INTEGER NOT NULL CHECK(rate_num > 0),
    rate_den INTEGER NOT NULL CHECK(rate_den > 0),
    PRIMARY KEY (voucher_id, original_currency)
);

CREATE TABLE IF NOT EXISTS settlement_lines (
    line_id TEXT PRIMARY KEY,
    voucher_id TEXT NOT NULL REFERENCES settlement_vouchers(voucher_id),
    piece_no INTEGER NOT NULL REFERENCES pieces(piece_no),
    partner_id TEXT NOT NULL REFERENCES partners(partner_id),
    position INTEGER NOT NULL,
    original_currency TEXT NOT NULL,
    piece_amount_cents INTEGER NOT NULL,
    ratio_num INTEGER NOT NULL,
    ratio_den INTEGER NOT NULL,
    orig_share_num INTEGER NOT NULL,
    orig_share_den INTEGER NOT NULL,
    target_currency TEXT NOT NULL,
    rate_num INTEGER NOT NULL,
    rate_den INTEGER NOT NULL,
    target_exact_num INTEGER NOT NULL,
    target_exact_den INTEGER NOT NULL,
    floor_cents INTEGER NOT NULL,
    remainder_num INTEGER NOT NULL,
    remainder_den INTEGER NOT NULL,
    rounding_rank INTEGER NOT NULL,
    rounding_award_cents INTEGER NOT NULL CHECK(rounding_award_cents IN (0, 1)),
    allocated_cents INTEGER NOT NULL CHECK(allocated_cents >= 0),
    remaining_cents INTEGER NOT NULL CHECK(remaining_cents >= 0),
    reversal_deducted_cents INTEGER NOT NULL DEFAULT 0 CHECK(reversal_deducted_cents >= 0),
    created_seq INTEGER NOT NULL,
    UNIQUE (voucher_id, piece_no, partner_id)
);

CREATE INDEX IF NOT EXISTS idx_lines_partner_currency_remaining
    ON settlement_lines(partner_id, target_currency, remaining_cents, piece_no);
CREATE INDEX IF NOT EXISTS idx_lines_piece ON settlement_lines(piece_no);
CREATE INDEX IF NOT EXISTS idx_lines_voucher ON settlement_lines(voucher_id);

CREATE TABLE IF NOT EXISTS payouts (
    payout_id TEXT PRIMARY KEY,
    partner_id TEXT NOT NULL REFERENCES partners(partner_id),
    currency TEXT NOT NULL,
    voucher_id TEXT REFERENCES settlement_vouchers(voucher_id),
    amount_cents INTEGER NOT NULL CHECK(amount_cents > 0),
    allocated_cents INTEGER NOT NULL DEFAULT 0 CHECK(allocated_cents >= 0),
    status TEXT NOT NULL DEFAULT 'accepted'
        CHECK(status IN ('accepted', 'withdrawn')),
    withdrawn_cents INTEGER NOT NULL DEFAULT 0 CHECK(withdrawn_cents >= 0),
    reason TEXT,
    created_at TEXT NOT NULL,
    created_seq INTEGER NOT NULL,
    idempotency_key TEXT UNIQUE
);

CREATE TABLE IF NOT EXISTS payout_withdrawals (
    withdrawal_id TEXT PRIMARY KEY,
    payout_id TEXT NOT NULL UNIQUE REFERENCES payouts(payout_id),
    amount_cents INTEGER NOT NULL CHECK(amount_cents >= 0),
    reason TEXT,
    created_at TEXT NOT NULL,
    created_seq INTEGER NOT NULL,
    idempotency_key TEXT UNIQUE
);

CREATE TABLE IF NOT EXISTS settlement_applications (
    application_id TEXT PRIMARY KEY,
    line_id TEXT NOT NULL REFERENCES settlement_lines(line_id),
    payout_id TEXT REFERENCES payouts(payout_id),
    claim_id TEXT REFERENCES claims(claim_id),
    method TEXT NOT NULL CHECK(method IN ('cash', 'claim_offset')),
    amount_cents INTEGER NOT NULL CHECK(amount_cents > 0),
    created_at TEXT NOT NULL,
    created_seq INTEGER NOT NULL,
    reversed_cents INTEGER NOT NULL DEFAULT 0 CHECK(reversed_cents >= 0),
    unwind_kind TEXT CHECK(unwind_kind IN ('refund', 'payout_withdrawal')),
    unwind_ref TEXT,
    UNIQUE (application_id)
);

CREATE INDEX IF NOT EXISTS idx_applications_line ON settlement_applications(line_id);
CREATE INDEX IF NOT EXISTS idx_applications_payout ON settlement_applications(payout_id);
CREATE INDEX IF NOT EXISTS idx_applications_claim ON settlement_applications(claim_id);

CREATE TABLE IF NOT EXISTS claims (
    claim_id TEXT PRIMARY KEY,
    partner_id TEXT NOT NULL REFERENCES partners(partner_id),
    currency TEXT NOT NULL,
    amount_cents INTEGER NOT NULL CHECK(amount_cents > 0),
    remaining_cents INTEGER NOT NULL CHECK(remaining_cents >= 0),
    source_type TEXT NOT NULL CHECK(source_type IN ('cash_reversal', 'manual')),
    source_ref TEXT,
    created_at TEXT NOT NULL,
    created_seq INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_claims_cover
    ON claims(partner_id, currency, remaining_cents, created_seq);

CREATE TABLE IF NOT EXISTS claim_events (
    event_id TEXT PRIMARY KEY,
    claim_id TEXT NOT NULL REFERENCES claims(claim_id),
    event_type TEXT NOT NULL CHECK(event_type IN ('create', 'use', 'restore')),
    amount_cents INTEGER NOT NULL CHECK(amount_cents > 0),
    application_id TEXT,
    return_id TEXT,
    created_at TEXT NOT NULL,
    created_seq INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS reversal_records (
    reversal_id TEXT PRIMARY KEY,
    return_id TEXT NOT NULL REFERENCES piece_returns(return_id),
    piece_no INTEGER NOT NULL,
    line_id TEXT NOT NULL REFERENCES settlement_lines(line_id),
    partner_id TEXT NOT NULL,
    currency TEXT NOT NULL,
    amount_cents INTEGER NOT NULL CHECK(amount_cents >= 0),
    created_at TEXT NOT NULL,
    created_seq INTEGER NOT NULL,
    UNIQUE (return_id, line_id)
);

CREATE TABLE IF NOT EXISTS reversal_effects (
    effect_id TEXT PRIMARY KEY,
    reversal_id TEXT NOT NULL REFERENCES reversal_records(reversal_id),
    return_id TEXT NOT NULL,
    line_id TEXT NOT NULL,
    effect_order INTEGER NOT NULL,
    effect_type TEXT NOT NULL
        CHECK(effect_type IN ('payable_deduction', 'claim_restore', 'claim_create')),
    amount_cents INTEGER NOT NULL CHECK(amount_cents >= 0),
    claim_id TEXT,
    application_id TEXT,
    original_claim_seq INTEGER,
    created_at TEXT NOT NULL,
    created_seq INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_reversal_effects_reversal ON reversal_effects(reversal_id);
CREATE INDEX IF NOT EXISTS idx_reversal_records_return ON reversal_records(return_id);
"""


def connect_db(path: str | Path = ":memory:") -> sqlite3.Connection:
    path = str(path)
    if path != ":memory:":
        Path(path).expanduser().parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.executescript(SCHEMA)
    return conn
