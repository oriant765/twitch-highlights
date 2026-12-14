import React, { useEffect, useMemo, useState } from 'react';
import { createRoot } from 'react-dom/client';
import './style.css';

const statusLabels = {
  queued: 'В очереди',
  downloading: 'Загрузка исходного VOD',
  analyzing: 'Распознаём речь и анализируем кадры видео',
  waiting_transcription: 'Ожидание следующего окна Groq — продолжим автоматически',
  rendering: 'Собираем итоговое видео',
  uploading: 'Сохраняем файлы в приватное хранилище',
  completed: 'Готово',
  failed: 'Ошибка обработки'
};

function getClientKey() {
  let key = localStorage.getItem('oriant_twitch_highlights_key');
  if (!key) {
    key = crypto.randomUUID();
    localStorage.setItem('oriant_twitch_highlights_key', key);
  }
  return key;
}

function App() {
  const [url, setUrl] = useState('');
  const [quality, setQuality] = useState('1080p');
  const [status, setStatus] = useState('idle');
  const [message, setMessage] = useState('');
  const [jobs, setJobs] = useState([]);
  const [loadingHistory, setLoadingHistory] = useState(true);
  const clientKey = useMemo(() => getClientKey(), []);

  async function loadJobs() {
    const res = await fetch('/api/jobs?list=1', { headers: { 'x-client-key': clientKey } });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || 'Не удалось загрузить проекты');
    setJobs(data.jobs || []);
  }

  useEffect(() => {
    let active = true;
    (async () => {
      try {
        const res = await fetch('/api/jobs?list=1', { headers: { 'x-client-key': clientKey } });
        const data = await res.json();
        if (!res.ok) throw new Error(data.error || 'Не удалось загрузить историю');
        if (active) setJobs(data.jobs || []);
      } catch (err) {
        if (active) setMessage(err.message || 'Не удалось загрузить историю проектов.');
      } finally {
        if (active) setLoadingHistory(false);
      }
    })();
    return () => { active = false; };
  }, [clientKey]);

  const hasPollingJobs = jobs.some(j => !['completed', 'failed', 'waiting_transcription'].includes(j.status));
  useEffect(() => {
    // Do not poll the Railway worker while every active job is waiting for Groq quota;
    // repeated status requests would wake the worker and defeat sleep mode.
    if (!hasPollingJobs) return;
    let active = true;
    const poll = async () => {
      try {
        const res = await fetch('/api/jobs?list=1', { headers: { 'x-client-key': clientKey } });
        const data = await res.json();
        if (!res.ok) throw new Error(data.error || 'Не удалось обновить статусы');
        if (active) setJobs(data.jobs || []);
      } catch {}
    };
    const timer = setInterval(poll, 12000);
    return () => { active = false; clearInterval(timer); };
  }, [hasPollingJobs, clientKey]);

  async function submit(e) {
    e.preventDefault();
    setMessage('');
    if (!/^https?:\/\/(www\.)?twitch\.tv\/(videos\/\d+|[a-zA-Z0-9_]+\/video\/\d+)/.test(url.trim())) {
      setStatus('error'); setMessage('Вставь корректную ссылку на Twitch VOD.'); return;
    }
    setStatus('loading');
    try {
      const res = await fetch('/api/jobs', {
        method: 'POST',
        headers: {'Content-Type':'application/json', 'x-client-key': clientKey},
        body: JSON.stringify({ vod_url:url.trim(), quality })
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || data.error || 'Не удалось создать задачу');
      setStatus('processing');
      setMessage('Задача создана на сервере. Можно закрыть сайт — обработка продолжится.');
      setUrl('');
      await loadJobs();
    } catch (err) {
      setStatus('error');
      setMessage(err.message || 'Сервис временно недоступен.');
    }
  }

  const activeCount = jobs.filter(j => !['completed', 'failed'].includes(j.status)).length;
  const formatDuration = value => value ? Math.round(value / 60) + ' мин.' : '—';
  const formatDate = value => value ? new Date(value).toLocaleString('ru-RU') : '';

  return <main className="shell">
    <nav className="nav"><a className="brand" href="#"><span className="brand-mark">O</span> ORIANT <span className="muted">/ LABS</span></a></nav>
    <section className="hero">
      <div className="eyebrow"><span/> AI VIDEO EDITOR <span className="line"/></div>
      <h1>Лучшие моменты.<br/><em>Без ручного монтажа.</em></h1>
      <p className="lead">Монтажёр v3 анализирует речь и кадры самого видео. Диалоги, вопросы и реакции получают высокий приоритет, а смерти, бои, победы и другие игровые события ищутся по изображению и сохраняются вместе с контекстом до и после события.</p>
      <div className="stats"><div><b>30–90%</b><small>АВТОДЛИТЕЛЬНОСТЬ</small></div><div><b>24/7*</b><small>СЕРВЕРНАЯ ОБРАБОТКА</small></div><div><b>MP4</b><small>ГОТОВЫЙ РЕЗУЛЬТАТ</small></div></div>
    </section>
    <section className="panel">
      <div className="panel-head"><div><span className="step">01</span><h2>Новый проект</h2></div><span className="private">● PRIVATE PROCESSING</span></div>
      <form onSubmit={submit}>
        <label htmlFor="vod">ССЫЛКА НА TWITCH VOD</label>
        <div className="urlbox"><span className="twitch">▣</span><input id="vod" value={url} onChange={e=>setUrl(e.target.value)} placeholder="https://www.twitch.tv/videos/..." required/><span className="paste">VOD URL</span></div>
        <div className="options">
          <div className="option duration-fixed"><label>ДЛИТЕЛЬНОСТЬ ГОТОВОГО ВИДЕО</label><div className="fixed-duration"><strong>30–90% · АВТО</strong><span>Система сама рассчитает длину по количеству и качеству интересных моментов</span></div><small>От 30% до 90% исходного VOD. Чем больше сильных моментов и содержательного диалога, тем длиннее итоговая нарезка.</small></div>
          <div className="option"><label>КАЧЕСТВО</label><select value={quality} onChange={e=>setQuality(e.target.value)}><option>1080p</option><option>720p</option><option>480p</option></select><small>Выходной MP4</small></div>
        </div>
        <button className="submit" disabled={status==='loading'}>{status==='loading'?'СОЗДАЁМ ЗАДАЧУ…':'ПОДГОТОВИТЬ НАРЕЗКУ'} <span>↗</span></button>
        {message && <div className={'notice '+(status==='error'?'error':'processing')}><strong>{message}</strong></div>}
      </form>
      <p className="disclaimer">Закрытие сайта или браузера не останавливает задачу: её выполняет Railway worker. Продолжительность зависит от размера VOD и доступных ресурсов сервера. Обрабатывай только видео, на использование которых у тебя есть права. Поддерживаются публично доступные Twitch VOD.</p>
    </section>
    <section className="history">
      <div className="history-head"><div><span className="step">02</span><h2>Мои проекты</h2></div><span className="history-count">{activeCount} В РАБОТЕ · {jobs.length} ВСЕГО</span></div>
      {loadingHistory ? <div className="empty">Загружаем сохранённые проекты…</div> : jobs.length === 0 ? <div className="empty">Пока нет проектов. Создай первую нарезку — она появится здесь и останется доступна при следующем посещении.</div> :
        <div className="job-list">{jobs.map(job => <article className="job-card" key={job.id}>
          <div className="job-top"><div><strong>{job.stream_title || job.streamer_name || 'Twitch VOD'}</strong><small>{formatDate(job.created_at)}</small></div><span className={'status-pill '+job.status}>{statusLabels[job.status] || job.status}</span></div>
          <div className="job-meta"><span>Цель: {job.target_percent}%</span><span>{job.quality}</span><span>Исходник: {formatDuration(job.source_duration_seconds)}</span><span>Итог: {formatDuration(job.output_duration_seconds)}</span></div>
          {job.status === 'completed' && !job.download_url && <p className="job-retention">Срок хранения готового видео истёк — файл удалён из хранилища.</p>}
          {['analyzing', 'waiting_transcription'].includes(job.status) && <div className="processing-counters"><div className="counter-row"><span>GROQ · РАСПОЗНАВАНИЕ РЕЧИ</span><strong>{job.groq_completed_chunks || 0} / {job.groq_total_chunks || 0} фрагментов</strong></div><div className="counter-row"><span>GEMINI · АНАЛИЗ ВИДЕО</span><strong>{job.gemini_completed_segments || 0} / {job.gemini_total_segments || 0} сегментов</strong></div></div>}
          {job.status !== 'completed' && job.status !== 'failed' && <div className="job-progress"><span/></div>}
          {job.error && <p className="job-error">{job.error}</p>}
          {job.status === 'completed' && job.download_url && <div className="result-actions"><video controls preload="none" src={job.download_url}/><a className="download-link" href={job.download_url}>СКАЧАТЬ ГОТОВОЕ ВИДЕО ↗</a></div>}
        </article>)}</div>}
    </section>
    <footer><span>© 2026 ORIANT</span><span>VIDEO AUTOMATION SYSTEM <i/></span></footer>
  </main>;
}
createRoot(document.getElementById('root')).render(<App/>);
