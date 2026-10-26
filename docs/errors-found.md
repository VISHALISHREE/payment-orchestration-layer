# Deliberate Technical Errors Found

Per Section C6 of `493556A_Payment_Orchestration_Layer.pdf`: "This project
document contains 5 deliberate factual errors... Students who identify and
document at least 3 of the 5 errors (with correct explanations)... will
receive 25 bonus points. Identifying all 5 earns 50 bonus points."

Each error below was verified rather than guessed: internal-consistency
errors are checked by direct computation against the document's own stated
numbers/formulas; real-world factual errors are cross-checked against the
relevant provider's official documentation (linked).

---

## Error 1 — Idempotency schema can't support its own multi-tenancy requirement

**Status: CONFIRMED**

**Exact claim (Section A4.2, page 12):**
```sql
CREATE TABLE idempotency_keys (
    key VARCHAR(255) PRIMARY KEY,
    ...
);
```

**Why it's incorrect:** Section B2, scenario FS-13 (page 28) states: "Your
idempotency key must be scoped to the merchant. The database key is a
composite of (merchant_id, idempotency_key)." The schema given in A4.2 has
no `merchant_id` column at all, and uses `key` alone as the primary key. As
written, this table cannot satisfy FS-13 — two different merchants who
happen to generate the same UUID would collide and be treated as the same
request.

**Evidence:** Purely internal — both passages are in the same document and
directly contradict each other. No external source needed.

**Proposed correction:**
```sql
CREATE TABLE idempotency_keys (
    merchant_id UUID NOT NULL,
    key VARCHAR(255) NOT NULL,
    ...
    PRIMARY KEY (merchant_id, key)
);
```

---

## Error 2 — Business volume figures don't add up

**Status: CONFIRMED**

**Exact claim (Section B1.1, page 24):** Monthly GMV ₹45 Crore, Average
Order Value ₹2,800, Daily Transaction Volume "105,000 (avg)."

**Why it's incorrect:** ₹45,00,00,000 ÷ ₹2,800 ≈ 160,714 orders per
**month**, which is ≈5,357 orders per **day** — not 105,000/day. That's
roughly a 20x mismatch. Separately, Section A3.4's historical per-gateway
table (page 10), when summed across all four gateways and all four time
blocks, totals ≈285,300 transactions/day — a third, different number again.

**Evidence:** Internal arithmetic, self-contained in the document:
- 45,00,00,000 ÷ 2,800 = 160,714/month ≈ 5,357/day
- A3.4 sum: (4,200+18,500+32,000+25,300) + (3,800+15,200+28,500+22,100) +
  (2,100+9,800+15,500+12,200) + (5,600+22,000+38,000+30,500) = 285,300/day

**Proposed correction:** Pick one consistent figure. If 105,000/day is the
intended value, AOV should be ≈₹143 (not ₹2,800), or GMV should be stated as
≈₹1,350 Crore/month (not ₹45 Crore).

---

## Error 3 — PayU's webhook signature is mislabeled as HMAC

**Status: CONFIRMED**

**Exact claim (Section A1.3, page 4):** PayU "Webhook Signature: HMAC-SHA512."

**Why it's incorrect:** PayU's actual verification scheme is a plain,
salted **SHA-512 digest** of a pipe-delimited string of fields
(`key|txnid|amount|productinfo|firstname|email|udf1|...|udf5||||||SALT`),
not a keyed HMAC construction. HMAC and "hash of a string that happens to
include a shared secret" are different (and not interchangeably secure)
constructions.

**Evidence:** PayU's own developer documentation — [Hash Generation](https://docs.payu.in/docs/hash-generation),
[Authentication with PayU APIs](https://docs.payu.in/reference/authentication-with-payu-apis)
— describes the SHA-512-over-a-salted-string approach, with no mention of
HMAC for signature verification.

**Proposed correction:** Relabel as "SHA-512 hash of salted field string
(not HMAC)" and implement verification accordingly (reconstruct the
pipe-delimited string server-side, hash it, compare).

---

## Error 4 — Stripe's rate limits are stated backwards and inflated

**Status: CONFIRMED**

**Exact claim (Section A1.3, page 4):** Stripe "Rate Limits: 100 req/sec
(test), 10000 (live)."

**Why it's incorrect:** Stripe's actual default limits are the opposite
order of magnitude: live mode ≈100 req/sec, test/sandbox mode ≈25 req/sec.
"10,000 req/sec" is not a standard default tier for any Stripe account type.

**Evidence:** [Stripe's official rate-limits documentation](https://docs.stripe.com/rate-limits):
"the global API rate limit is 100 requests per second in live mode, and 25
requests per second in sandbox."

**Proposed correction:** Correct to "25 req/sec (test), 100 req/sec (live)."

---

## Error 5 — The worked routing-score example violates its own formula's rules

**Status: CONFIRMED**

**Exact claim (Section A3.2, page 9) defines discrete allowed values:**
```
HealthScore = 1.0 (healthy), 0.5 (degraded), 0.0 (down)
FitScore = 1.0 (supported), 0.0 (not supported)
```

**Section A8.5, page 23, gives a worked example log entry:**
```json
"message": "Selected Razorpay with score 0.87 (success_rate=0.35,
latency=0.18, cost=0.16, health=0.13, fit=0.05)"
```

**Why it's incorrect:** These five numbers are the per-factor *weighted
contributions* to the total score (they sum to 0.87, matching the stated
total). Using the default weights from A3.1 (W_health=0.15, W_fit=0.10), we
can reverse-engineer the underlying component scores:
- `health = W_health × HealthScore` → `0.13 = 0.15 × HealthScore` →
  `HealthScore ≈ 0.867`, which is **not one of the three allowed values**
  (1.0 / 0.5 / 0.0).
- `fit = W_fit × FitScore` → `0.05 = 0.10 × FitScore` → `FitScore = 0.5`,
  which is **not one of the two allowed values** (1.0 / 0.0 only — FitScore
  is explicitly binary).

Both derived values are mathematically impossible under the formula's own
rules from the same document. This isn't a rounding quirk — 0.867 and 0.5
aren't close to any legal value.

**Evidence:** Purely internal — direct computation from the document's own
stated formula (A3.2) applied to its own worked example (A8.5). No external
source needed; verifiable by anyone re-doing the arithmetic.

**Proposed correction:** The example should use values consistent with the
discrete rules, e.g. a healthy, fully-supported gateway: `health=0.15,
fit=0.10`, which (with success_rate=0.35, latency=0.18, cost=0.16) would
total 0.94, not 0.87 — so the total score in the example would also need
recalculating.

---

## Investigation note: a candidate that was ruled out

**UPI "Partial Refund: Not supported" (Section A1.3, page 4)** was
investigated as a possible 6th/alternative candidate. Real-world evidence is
genuinely mixed: NPCI's UDIR framework has mandated partial-refund support
since 2023 ([summary of NPCI notification](https://www.teamleaseregtech.com/updates/article/23164/npci-notified-regarding-the-implementation-of-advanced-refund-api-as-p/)),
but PayU's own blog states UPI refunds aren't supported "instantly or
partially in all cases" ([PayU: How UPI Refunds Work](https://payu.in/blog/how-upi-refunds-work-for-businesses/)).
Because support appears to depend on the acquiring bank/PSP rather than
being a flat yes/no, **this was deliberately not claimed as a confirmed
error** — it's a debatable, implementation-dependent detail, not a clean
factual mistake.
