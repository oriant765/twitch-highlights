export default async function handler(req, res) {
  if (req.method !== 'GET') {
    res.setHeader('Allow', 'GET');
    return res.status(405).json({ error: 'Method not allowed' });
  }
  const worker = process.env.WORKER_API_URL;
  const secret = process.env.WORKER_API_SECRET;
  const cookie = req.headers.cookie || '';
  const orderId = typeof req.query?.id === 'string' ? req.query.id : '';
  if (!worker || !secret) return res.status(503).json({ error: 'Сервис оплаты ещё не настроен.' });
  if (!/(?:^|;\s*)oriant_session=/.test(cookie)) {
    return res.status(401).json({ error: 'Войди через GitHub.' });
  }
  if (!/^[0-9a-f-]{36}$/i.test(orderId)) return res.status(400).json({ error: 'Некорректный номер платежа.' });
  try {
    const upstream = await fetch(new URL('/payments/status/' + encodeURIComponent(orderId), worker), {
      headers: { 'x-worker-secret': secret, cookie }
    });
    const data = await upstream.json().catch(() => ({}));
    return res.status(upstream.status).json(data);
  } catch (error) {
    console.error('Payment status proxy failed:', error);
    return res.status(502).json({ error: 'Не удалось проверить платёж.' });
  }
}
