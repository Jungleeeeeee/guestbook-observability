import http from 'k6/http';
import { check, sleep } from 'k6';

export const options = {
  stages: [
    { duration: '10s', target: 25 }, // Выходим за порог 20 RPS
    { duration: '35s', target: 25 }, // Держим нагрузку, чтобы Prometheus перевёл алерт в FIRING и отправил в Alertmanager
    { duration: '5s', target: 0 },
  ],
};

export default function () {
  const res = http.get('http://localhost:8000/messages');
  check(res, {
    'status is 200': (r) => r.status === 200,
  });
  sleep(0.2);
}