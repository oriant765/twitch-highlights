export default async function handler(req, res) {
  if (req.method !== 'POST') return res.status(405).json({ error: 'Method not allowed' });
  const { vod_url, target_percent, quality } = req.body || {};
  const twitchUrl = /^https?:\/\/(www\.)?twitch\.tv\/(videos\/\d+|[a-zA-Z0-9_]+\/video\/\d+)/;
  if (typeof vod_url !== 'string' || !twitchUrl.test(vod_url)) return res.status(400).json({ error: 'Некорректная ссылка на Twitch VOD' });
  if (![20,21,22,23,24,25,26,27,28,29,30].includes(Number(target_percent))) return res.status(400).json({ error: 'target_percent должен быть от 20 до 30' });
  const worker = process.env.WORKER_API_URL;
  const secret = process.env.WORKER_API_SECRET;
  if (!worker || !secret) return res.status(503).json({ error: 'Обработчик видео ещё не подключён. API и интерфейс развернуты, но очередь задач пока не активирована.' });
  try {
    const upstream = await fetch(new URL('/jobs', worker), { method: 'POST', headers: { 'content-type': 'application/json', 'x-worker-secret': secret }, body: JSON.stringify({ vod_url, target_percent: Number(target_percent), quality }) });
    const data = await upstream.json().catch(() => ({}));
    return res.status(upstream.status).json(data);
  } catch {
    return res.status(502).json({ error: 'Worker временно недоступен' });
  }
}