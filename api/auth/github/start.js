export default async function handler(req, res) {
  const worker = process.env.WORKER_API_URL;
  const secret = process.env.WORKER_API_SECRET;
  if (!worker || !secret) return res.status(503).json({ error: 'Авторизация ещё не настроена.' });
  if (req.method !== 'GET') {
    res.setHeader('Allow', 'GET');
    return res.status(405).json({ error: 'Method not allowed' });
  }
  try {
    const incoming = new URL(req.url, 'https://oriant.invalid');
    const useSso = incoming.searchParams.get('sso') === '1';
    const target = new URL(useSso ? '/auth/sso/start' : '/auth/github/start', worker);
    if (useSso) target.searchParams.set('return_to', incoming.searchParams.get('return_to') || '');
    else target.search = incoming.search;
    const headers = { 'x-worker-secret': secret };
    if (req.headers.cookie) headers.cookie = req.headers.cookie;
    const upstream = await fetch(target, { method: req.method, headers, redirect: 'manual' });
    const setCookies = typeof upstream.headers.getSetCookie === 'function'
      ? upstream.headers.getSetCookie()
      : (upstream.headers.get('set-cookie') ? [upstream.headers.get('set-cookie')] : []);
    if (setCookies.length) res.setHeader('Set-Cookie', setCookies);
    const location = upstream.headers.get('location');
    if (location) {
      res.statusCode = upstream.status;
      res.setHeader('Location', location);
      return res.end();
    }
    const data = await upstream.text();
    res.status(upstream.status);
    res.setHeader('Content-Type', upstream.headers.get('content-type') || 'application/json; charset=utf-8');
    return res.send(data);
  } catch (error) {
    console.error('Auth proxy failed:', error);
    return res.status(502).json({ error: 'Сервис авторизации временно недоступен.' });
  }
}
