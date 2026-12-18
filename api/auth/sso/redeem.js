export default async function handler(req, res) {
  const worker = process.env.WORKER_API_URL;
  const secret = process.env.WORKER_API_SECRET;
  if (!worker || !secret) return res.status(503).json({ error: 'Авторизация ещё не настроена.' });
  if (req.method !== 'POST') {
    res.setHeader('Allow', 'POST');
    return res.status(405).json({ error: 'Method not allowed' });
  }
  const code = typeof req.body?.code === 'string' ? req.body.code : '';
  if (code.length < 32 || code.length > 256) return res.status(400).json({ error: 'Некорректный код авторизации.' });
  try {
    const upstream = await fetch(new URL('/auth/sso/redeem', worker), {
      method: 'POST',
      headers: { 'x-worker-secret': secret, 'content-type': 'application/json' },
      body: JSON.stringify({ code })
    });
    const data = await upstream.json().catch(() => ({}));
    return res.status(upstream.status).json(data);
  } catch (error) {
    console.error('SSO redeem proxy failed:', error);
    return res.status(502).json({ error: 'Сервис авторизации временно недоступен.' });
  }
}
