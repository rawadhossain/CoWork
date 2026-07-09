"""Refund bookkeeping.

When a booking is cancelled a refund is calculated from its price and the
applicable notice tier, then written to the refund ledger with a processed
status. Amounts are stored in whole cents.
"""
from datetime import datetime

from sqlalchemy.orm import Session

from ..models import Booking, RefundLog


def refund_amount_cents(price_cents: int, percent: int) -> int:
    """Round-half-up refund amount in whole cents."""
    return (price_cents * percent + 50) // 100


def log_refund(
    db: Session,
    booking: Booking,
    percent: int,
    amount_cents: int,
) -> RefundLog:
    entry = RefundLog(
        booking_id=booking.id,
        amount_cents=amount_cents,
        status="processed",
        processed_at=datetime.utcnow(),
    )
    db.add(entry)
    db.commit()
    db.refresh(entry)
    return entry
