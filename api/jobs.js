export default async function handler(req, res) {
  const worker = process.env.WORKER_API_URL;
  const secret = process.env.WORKER_API_SECRET;
  const clientKey = req.headers['x-client-key'];
  if (!worker || !secret) return res.status(503).json({ error: 'Обработчик видео ещё не настроен.' });
  if (typeof clientKey !== 'string' || !/^[0-9a-f-]{36}$/i.test(clientKey)) {
    return res.status(401).json({ error: 'Не найден ключ доступа к вашим проектам. Обновите страницу.' });
  }
  const headers = { 'x-worker-secret': secret, 'x-client-key': clientKey };

  if (req.method === 'POST') {
    const { vod_url, target_percent, quality } = req.body || {};
    const twitchUrl = /^https?:\\/\\/(www\\.)?twitch\\.tv\\/(videos\\/\\d+|[a-zA-Z0-9_]+\\/video\\/\\d+)/;
    if (typeof vod_url !== 'string' || !twitchUrl.test(vod_url)) return res.status(400).json({ error: 'Некорректная ссылка на Twitch VOD' });
    if (![20,21,22,23,24,25,26,27,28,29,30].includes(Number(target_percent))) return res.status(400).json({ error: 'target_percent должен быть от 20 до 30' });
    if (!['1080p','720p','480p'].includes(quality)) return res.status(400).json({ error: 'Неподдерживаемое качество' });
    try {
      const upstream = await fetch(new URL('/jobs', worker), {
        method: 'POST',
        headers: { ...headers, 'content-type': 'application/json' },
        body: JSON.stringify({ vod_url, target_percent: Number(target_percent), quality })
      });
      const data = await upstream.json().catch(() => ({}));
      return res.status(upstream.status).json(data);
    } catch {
      return res.status(502).json({ error: 'Worker временно недоступен' });
    }
  }

  if (req.method === 'GET') {
    const path = req.query?.list === '1' ? '/jobs' : (typeof req.query?.id === 'string' ? '/jobs/' + req.query.id : '');
    if (!path || (path !== '/jobs' && !/^[0-9a-f-]{36}$/i.test(req.query.id))) {
      return res.status(400).json({ error: 'Укажи корректный ID задачи или запроси список проектов' });
    }
    try {
      const upstream = await fetch(new URL(path, worker), { headers });
      const data = await upstream.json().catch(() => ({}));
      return res.status(upstream.status).json(data);
    } catch {
      return res.status(502).json({ error: 'Worker временно недоступен' });
    }
  }

  res.setHeader('Allow', 'GET, POST');
  return res.status(405).json({ error: 'Method not allowed' });
}
