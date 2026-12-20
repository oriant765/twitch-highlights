export default async function handler(req, res) {
  const worker = process.env.SEGMENTS_WORKER_API_URL;
  const authWorker = process.env.WORKER_API_URL;
  const secret = process.env.WORKER_API_SECRET;
  const clientKey = req.headers['x-client-key'];

  if (!worker || !secret) {
    return res.status(503).json({ error: 'Сервис нарезки сегментов ещё не настроен.' });
  }

  let effectiveClientKey = clientKey;
  const cookie = req.headers.cookie || '';
  const hasAccountSession = /(?:^|;\s*)oriant_session=/.test(cookie);
  if (hasAccountSession) {
    if (!authWorker) return res.status(503).json({ error: 'Сервис авторизации недоступен.' });
    try {
      const sessionResponse = await fetch(new URL('/auth/session', authWorker), {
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
    return res.status(401).json({ error: 'Не найден ключ доступа. Обновите страницу.' });
  }

  const headers = { 'x-worker-secret': secret, 'x-client-key': effectiveClientKey };
  try {
    if (req.method === 'GET') {
      const upstream = await fetch(new URL('/segment-jobs', worker), { headers });
      const data = await upstream.json().catch(() => ({}));
      return res.status(upstream.status).json(data);
    }
    if (req.method === 'POST') {
      const { source_job_id } = req.body || {};
      const segmentMode = req.body?.segment_mode === 'short' ? 'short' : req.body?.segment_mode === 'long' || req.body?.segment_mode == null ? 'long' : null;
      if (!segmentMode) return res.status(400).json({ error: 'Выбери допустимую длительность сегментов.' });
      const nameTemplate = typeof req.body?.name_template === 'string' ? req.body.name_template.trim().slice(0, 160) : 'segment-<x>';
      const startNumber = Number(req.body?.start_number ?? 1);
      if (!Number.isInteger(startNumber) || startNumber < 0 || startNumber > 999999) {
        return res.status(400).json({ error: 'Начальный номер должен быть целым числом от 0 до 999999.' });
      }
      if (typeof source_job_id !== 'string' || !/^[0-9a-f-]{36}$/i.test(source_job_id)) {
        return res.status(400).json({ error: 'Выбери готовый проект.' });
      }
      const upstream = await fetch(new URL('/segment-jobs', worker), {
        method: 'POST',
        headers: { ...headers, 'content-type': 'application/json' },
        body: JSON.stringify({ source_job_id, name_template: nameTemplate || 'segment-<x>', start_number: startNumber, segment_mode: segmentMode })
      });
      const data = await upstream.json().catch(() => ({}));
      return res.status(upstream.status).json(data);
    }
    res.setHeader('Allow', 'GET, POST');
    return res.status(405).json({ error: 'Method not allowed' });
  } catch (error) {
    console.error('Segments worker request failed:', error);
    return res.status(502).json({ error: 'Сервис нарезки сегментов временно недоступен.' });
  }
}
