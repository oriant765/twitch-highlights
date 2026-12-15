export default async function handler(req, res) {
  if (req.method !== 'POST') {
    res.setHeader('Allow', 'POST');
    return res.status(405).json({ error: 'Method not allowed' });
  }
  const worker = process.env.WORKER_API_URL;
  const secret = process.env.WORKER_API_SECRET;
  const cookie = req.headers.cookie || '';
  if (!worker || !secret) return res.status(503).json({ error: 'Сервис оплаты ещё не настроен.' });
  if (!/(?:^|;\s*)oriant_session=/.test(cookie)) {
    return res.status(401).json({ error: 'Войди через GitHub, чтобы купить пакет.' });
  }
  try {
    const upstream = await fetch(new URL('/payments/create', worker), {
      method: 'POST',
      headers: { 'x-worker-secret': secret, cookie }
    });
    const data = await upstream.json().catch(() => ({}));
    return res.status(upstream.status).json(data);
  } catch (error) {
    console.error('Checkout proxy failed:', error);
    return res.status(502).json({ error: 'Не удалось связаться с платёжным сервисом.' });
  }
}
