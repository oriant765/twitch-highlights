export default async function handler(req, res) {
  if (req.method !== 'POST') {
    res.setHeader('Allow', 'POST');
    return res.status(405).json({ error: 'Method not allowed' });
  }
  const worker = process.env.WORKER_API_URL;
  if (!worker) return res.status(503).json({ error: 'Payment service is not configured.' });
  try {
    const upstream = await fetch(new URL('/payments/yookassa/webhook', worker), {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify(req.body || {})
    });
    const data = await upstream.json().catch(() => ({}));
    return res.status(upstream.status).json(data);
  } catch (error) {
    console.error('YooKassa webhook proxy failed:', error);
    return res.status(502).json({ error: 'Webhook forwarding failed.' });
  }
}
