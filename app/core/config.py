import os

from dotenv import load_dotenv

load_dotenv()

DATABASE_URL = os.environ.get("DATABASE_URL")
if not DATABASE_URL:
    raise RuntimeError(
        "DATABASE_URL is not set. Copy .env.example to .env and fill in "
        "your PostgreSQL connection string."
    )

# Webhook signing secrets -- PER-GATEWAY, test/mock-only. These are NOT
# real gateway credentials (there is no real Razorpay/Stripe/PayU/UPI
# account behind this project -- see docs/architecture.md). Each has a
# deterministic default so the mock webhook endpoints work out of the box
# in local dev/CI without any setup, and can be overridden via .env for
# anyone who wants their own value. Never read from, or written to, a
# real provider's dashboard.
WEBHOOK_SECRETS: dict[str, str] = {
    "razorpay": os.environ.get("RAZORPAY_WEBHOOK_SECRET", "test-razorpay-webhook-secret"),
    "stripe": os.environ.get("STRIPE_WEBHOOK_SECRET", "test-stripe-webhook-secret"),
    "payu": os.environ.get("PAYU_WEBHOOK_SALT", "test-payu-webhook-salt"),
    "upi": os.environ.get("UPI_WEBHOOK_SECRET", "test-upi-webhook-secret"),
}
