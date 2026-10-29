import http from 'k6/http';
import { check } from 'k6';

export const options = {
vus: 100,
duration: '5m',
thresholds: {
http_req_failed: ['rate<0.01'],
http_req_duration: ['p(95)<1000'],
},
};

export default function () {
const payload = JSON.stringify({
merchant_order_id: `k6-${__VU}-${__ITER}`,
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
            'Idempotency-Key': `k6-${__VU}-${__ITER}`,
            'X-Mock-Response': 'success',
        },
    }
);

check(response, {
    'status is successful': (r) => r.status >= 200 && r.status < 300,
});

if (response.status < 200 || response.status >= 300) {
    console.log(
        `FAILED: VU=${__VU}, ITER=${__ITER}, STATUS=${response.status}, BODY=${response.body}`
    );
}

}
