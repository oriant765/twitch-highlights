export default async function handler(req, res) {
  const worker = process.env.WORKER_API_URL;
  const secret = process.env.WORKER_API_SECRET;
  if (!worker || !secret) return res.status(503).json({ error: 'Авторизация ещё не настроена.' });

  const parts = Array.isArray(req.query?.path) ? req.query.path : [req.query?.path].filter(Boolean);
  const route = parts.join('/');
  const allowed = {
    'github/start': 'GET',
    'callback': 'GET',
    'me': 'GET',
    'logout': 'POST'
  };
  if (!allowed[route] || allowed[route] !== req.method) {
    return res.status(404).json({ error: 'Маршрут авторизации не найден.' });
  }

  try {
    const incoming = new URL(req.url, 'https://oriant.invalid');
    const target = new URL('/auth/' + route, worker);
    target.search = incoming.search;
    const headers = { 'x-worker-secret': secret };
    if (req.headers.cookie) headers.cookie = req.headers.cookie;
    const upstream = await fetch(target, {
      method: req.method,
      headers,
      redirect: 'manual'
    });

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
