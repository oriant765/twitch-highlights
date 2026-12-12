import React, { useState } from 'react';
import { createRoot } from 'react-dom/client';
import './style.css';

function App() {
  const [url, setUrl] = useState('');
  const [target, setTarget] = useState(25);
  const [quality, setQuality] = useState('1080p');
  const [status, setStatus] = useState('idle');
  const [message, setMessage] = useState('');
  const [job, setJob] = useState(null);

  async function submit(e) {
    e.preventDefault();
    setMessage('');
    setJob(null);
    if (!/^https?:\/\/(www\.)?twitch\.tv\/(videos\/\d+|[a-zA-Z0-9_]+\/video\/\d+)/.test(url.trim())) {
      setStatus('error'); setMessage('Вставь корректную ссылку на Twitch VOD.'); return;
    }
    setStatus('loading');
    try {
      const res = await fetch('/api/jobs', { method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify({ vod_url:url.trim(), target_percent:target, quality }) });
      const data = await res.json();
      if (!res.ok) throw new Error(data.error || 'Не удалось создать задачу');
      setJob(data); setStatus('success'); setMessage('Задача принята.');
    } catch (err) {
      setStatus('error'); setMessage(err.message || 'Сервис пока не настроен. Попробуй позже.');
    }
  }

  return <main className="shell">
    <nav className="nav"><a className="brand" href="#"><span className="brand-mark">O</span> ORIANT <span className="muted">/ LABS</span></a><span className="nav-tag"><i/> TWITCH HIGHLIGHTS</span></nav>
    <section className="hero">
      <div className="eyebrow"><span/> AI VIDEO EDITOR <span className="line"/></div>
      <h1>Лучшие моменты.<br/><em>Без ручного монтажа.</em></h1>
      <p className="lead">Добавь ссылку на Twitch VOD — сервис подготовит подборку ярких моментов и соберёт одно готовое видео.</p>
      <div className="stats"><div><b>20–30%</b><small>ДЛИТЕЛЬНОСТЬ ИТОГА</small></div><div><b>AI</b><small>ПОИСК МОМЕНТОВ</small></div><div><b>MP4</b><small>ГОТОВЫЙ РЕЗУЛЬТАТ</small></div></div>
    </section>
    <section className="panel">
      <div className="panel-head"><div><span className="step">01</span><h2>Новый проект</h2></div><span className="private">● PRIVATE PROCESSING</span></div>
      <form onSubmit={submit}>
        <label htmlFor="vod">ССЫЛКА НА TWITCH VOD</label>
        <div className="urlbox"><span className="twitch">▣</span><input id="vod" value={url} onChange={e=>setUrl(e.target.value)} placeholder="https://www.twitch.tv/videos/..." required/><span className="paste">VOD URL</span></div>
        <div className="options">
          <div className="option"><label>ДЛИТЕЛЬНОСТЬ ГОТОВОГО ВИДЕО</label><div className="range-line"><input type="range" min="20" max="30" value={target} onChange={e=>setTarget(+e.target.value)}/><strong>{target}%</strong></div><small>От исходного стрима</small></div>
          <div className="option"><label>КАЧЕСТВО</label><select value={quality} onChange={e=>setQuality(e.target.value)}><option>1080p</option><option>720p</option><option>480p</option></select><small>Выходной MP4</small></div>
        </div>
        <button className="submit" disabled={status==='loading'}>{status==='loading'?'ПРОВЕРЯЕМ…':'ПОДГОТОВИТЬ НАРЕЗКУ'} <span>↗</span></button>
        {message && <div className={'notice '+status}>{message}{job?.id ? <div className="jobid">ID задачи: {job.id}</div> : null}</div>}
      </form>
      <p className="disclaimer">Продолжая, подтверждаешь, что имеешь право использовать исходное видео. Доступ к VOD может зависеть от настроек Twitch и авторизации.</p>
    </section>
    <footer><span>© 2026 ORIANT</span><span>VIDEO AUTOMATION SYSTEM <i/></span></footer>
  </main>;
}
createRoot(document.getElementById('root')).render(<App/>);