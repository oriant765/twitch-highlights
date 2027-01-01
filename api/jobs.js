import { createHmac } from 'node:crypto';

export default async function handler(req, res) {
  const worker = process.env.WORKER_API_URL;
  const secret = process.env.WORKER_API_SECRET;
  const clientKey = req.headers['x-client-key'];
  if (!worker || !secret) return res.status(503).json({ error: 'Обработчик видео ещё не настроен.' });

  let effectiveClientKey = clientKey;
  const cookie = req.headers.cookie || '';
  const hasAccountSession = /(?:^|;\s*)oriant_session=/.test(cookie);
  if (hasAccountSession) {
    try {
      const sessionResponse = await fetch(new URL('/auth/session', worker), {
        headers: { 'x-worker-secret': secret, cookie, 'x-guest-client-key': clientKey || '' }
      });
      if (!sessionResponse.ok) return res.status(401).json({ error: 'Сессия аккаунта истекла. Войди снова.' });
      const sessionData = await sessionResponse.json();
      effectiveClientKey = sessionData.user?.client_key;
    } catch {
      return res.status(503).json({ error: 'Не удалось проверить сессию аккаунта.' });
    }
  }
  if (typeof effectiveClientKey !== 'string' || !/^[0-9a-f-]{36}$/i.test(effectiveClientKey)) {
    return res.status(401).json({ error: 'Не найден ключ доступа к вашим проектам. Обновите страницу.' });
  }
  const headers = { 'x-worker-secret': secret, 'x-client-key': effectiveClientKey };

  if (req.method === 'POST') {
    const { vod_url, quality } = req.body || {};
    const target = 30; // Temporary floor; the worker recalculates the final target from content (30–90%).
    const twitchUrl = /^https?:\/\/(www\.)?twitch\.tv\/(videos\/\d+|[a-zA-Z0-9_]+\/video\/\d+)/;
    let validSource = typeof vod_url === 'string' && twitchUrl.test(vod_url);
    if (typeof vod_url === 'string' && !validSource) {
      try {
        const parsed = new URL(vod_url);
        const token = parsed.searchParams.get('token') || '';
        const fileId = parsed.searchParams.get('id') || '';
        validSource = parsed.protocol === 'https:'
          && parsed.hostname === 'oriant-photos.vercel.app'
          && parsed.pathname === '/api/public-download'
          && [...parsed.searchParams.keys()].sort().join(',') === 'id,token'
          && /^[0-9a-f]{48}$/i.test(token)
          && /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(fileId);
      } catch { validSource = false; }
    }
    if (!validSource) return res.status(400).json({ error: 'Вставь ссылку на Twitch VOD или публичную ссылку на VOD из Oriant Photos.' });
    if (!['1080p','720p','480p'].includes(quality)) return res.status(400).json({ error: 'Неподдерживаемое качество' });
    try {
      const upstream = await fetch(new URL('/jobs', worker), {
        method: 'POST',
        headers: { ...headers, 'content-type': 'application/json' },
        body: JSON.stringify({ vod_url, target_percent: target, quality })
      });
      const data = await upstream.json().catch(() => ({}));
      return res.status(upstream.status).json(data);
    } catch {
      return res.status(502).json({ error: 'Worker временно недоступен' });
    }
  }

  if (req.method === 'GET') {
    if (req.query?.upload === '1') {
      const expires = Math.floor(Date.now() / 1000) + 900;
      const signature = createHmac('sha256', secret)
        .update(`mp4-upload:${effectiveClientKey}:${expires}`)
        .digest('hex');
      return res.status(200).json({
        upload_url: new URL('/jobs/upload', worker).toString(),
        expires,
        signature,
        client_key: effectiveClientKey
      });
    }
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
