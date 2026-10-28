// Same 100-VU concurrency as payment-benchmark.js (the real PDF B3
// benchmark), but only 40 seconds instead of 5 minutes -- a fast sanity
// check to run BEFORE committing to a full 5-minute run while iterating
// on a performance fix. See docs/performance-diagnosis-p95.md for how
// this was used during that investigation (it has no pass/fail
// thresholds of its own; read its printed p95/throughput/failure-rate
// numbers by eye and compare against the prior run).
import http from 'k6/http';
import { check } from 'k6';

export const options = {
    vus: 100,
    duration: '40s',
};

export default function () {
    const payload = JSON.stringify({
        merchant_order_id: `k6m-${__VU}-${__ITER}`,
        amount_paise: 10000,
        currency: 'INR',
        payment_method: 'card',
        gateway: 'razorpay',
    });

    const response = http.post(
        'http://localhost:8000/api/v1/payments',
        payload,
        {
            headers: {
                'Content-Type': 'application/json',
                'Authorization': `Bearer ${__ENV.MERCHANT_KEY}`,
                'Idempotency-Key': `k6m-${__VU}-${__ITER}`,
                'X-Mock-Response': 'success',
            },
        }
    );

    check(response, {
        'status is successful': (r) => r.status >= 200 && r.status < 300,
    });
}
