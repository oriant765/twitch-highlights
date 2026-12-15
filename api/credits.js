export default async function handler(req, res) {
  const worker = process.env.WORKER_API_URL;
  const secret = process.env.WORKER_API_SECRET;
  if (!worker || !secret) return res.status(503).json({ error: 'Сервис аккаунта ещё не настроен.' });
  if (!['GET', 'POST'].includes(req.method)) {
    res.setHeader('Allow', 'GET, POST');
    return res.status(405).json({ error: 'Method not allowed' });
  }
  const cookie = req.headers.cookie || '';
  if (!/(?:^|;\\s*)oriant_session=/.test(cookie)) {
    return res.status(401).json({ error: 'Войди через GitHub, чтобы активировать токен.' });
  }
  const token = typeof req.body?.token === 'string' ? req.body.token.trim() : '';
  if (req.method === 'POST' && (!token || token.length > 160)) return res.status(400).json({ error: 'Введи корректный токен.' });
  try {
    const upstream = await fetch(new URL(req.method === 'GET' ? '/credits' : '/credits/redeem', worker), {
      method: req.method,
      headers: {
        'x-worker-secret': secret,
        cookie,
        'content-type': 'application/json'
      },
      ...(req.method === 'POST' ? { body: JSON.stringify({ token }) } : {})
    });
    const data = await upstream.json().catch(() => ({}));
    return res.status(upstream.status).json(data);
  } catch (error) {
    console.error('Token redemption proxy failed:', error);
    return res.status(502).json({ error: 'Сервис временно недоступен. Попробуй позже.' });
  }
}
