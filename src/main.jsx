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
  const [activeTab, setActiveTab] = useState('new');
  const [segmentJobs, setSegmentJobs] = useState([]);
  const [selectedSourceJobId, setSelectedSourceJobId] = useState('');
  const [segmentLoading, setSegmentLoading] = useState(false);
  const [segmentMessage, setSegmentMessage] = useState('');
  const [segmentHistoryLoading, setSegmentHistoryLoading] = useState(false);
  const [segmentHistoryError, setSegmentHistoryError] = useState('');
  const [account, setAccount] = useState(null);
  const [authLoading, setAuthLoading] = useState(true);
  const clientKey = useMemo(() => getClientKey(), []);

  useEffect(() => {
    let active = true;
    fetch('/api/auth/me')
      .then(res => res.json())
      .then(data => { if (active) setAccount(data.user || null); })
      .catch(() => {})
      .finally(() => { if (active) setAuthLoading(false); });
    return () => { active = false; };
  }, []);

  async function signOut() {
    try {
      await fetch('/api/auth/logout', { method: 'POST' });
    } finally {
      setAccount(null);
      await loadJobs().catch(() => {});
      if (activeTab === 'segments') await loadSegmentJobs().catch(() => {});
    }
  }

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


  async function loadSegmentJobs() {
    setSegmentHistoryLoading(true);
    setSegmentHistoryError('');
    try {
      const res = await fetch('/api/segments', { headers: { 'x-client-key': clientKey } });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.error || data.detail || 'Не удалось загрузить сегменты');
      if (!Array.isArray(data.segment_jobs)) throw new Error('Сервер вернул некорректный список сегментов');
      setSegmentJobs(data.segment_jobs);
    } catch (err) {
      setSegmentHistoryError(err.message || 'Не удалось загрузить список сегментов');
      throw err;
    } finally {
      setSegmentHistoryLoading(false);
    }
  }

  useEffect(() => {
    if (activeTab === 'segments') loadSegmentJobs().catch(() => {});
  }, [activeTab, clientKey]);

  const hasSegmentJobs = segmentJobs.some(j => ['queued', 'analyzing', 'rendering', 'uploading'].includes(j.status));
  useEffect(() => {
    if (activeTab !== 'segments' || !hasSegmentJobs) return;
    let active = true;
    const poll = async () => {
      try {
        const res = await fetch('/api/segments', { headers: { 'x-client-key': clientKey } });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(data.error || data.detail || 'Не удалось обновить список сегментов');
        if (!Array.isArray(data.segment_jobs)) throw new Error('Сервер вернул некорректный список сегментов');
        if (active) {
          setSegmentJobs(data.segment_jobs);
          setSegmentHistoryError('');
        }
      } catch (err) {
        if (active) setSegmentHistoryError(err.message || 'Не удалось обновить список сегментов');
      }
    };
    const timer = setInterval(poll, 12000);
    return () => { active = false; clearInterval(timer); };
  }, [activeTab, hasSegmentJobs, clientKey]);

  async function submitSegmentation(e) {
    e.preventDefault();
    setSegmentLoading(true);
    setSegmentMessage('');
    try {
      const res = await fetch('/api/segments', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'x-client-key': clientKey },
        body: JSON.stringify({ source_job_id: selectedSourceJobId })
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || data.error || 'Не удалось запустить нарезку');
      setSegmentMessage('Задача создана. Gemini ищет естественные переходы между моментами.');
      await loadSegmentJobs();
    } catch (err) {
      setSegmentMessage(err.message || 'Сервис временно недоступен.');
    } finally {
      setSegmentLoading(false);
    }
  }

  const activeCount = jobs.filter(j => !['completed', 'failed'].includes(j.status)).length;
  const formatDuration = value => value ? Math.round(value / 60) + ' мин.' : '—';
  const formatDate = value => value ? new Date(value).toLocaleString('ru-RU') : '';

  return <main className="shell">
    <nav className="nav"><a className="brand" href="#"><img className="brand-mark" src="/favicon.svg" alt="" aria-hidden="true" /> ORIANT <span className="muted">/ Twitch Highlights</span></a><div className="nav-actions"><div className="tabs"><button className={activeTab==='new'?'active':''} onClick={()=>setActiveTab('new')}>01 Новый проект</button><button className={activeTab==='segments'?'active':''} onClick={()=>setActiveTab('segments')}>02 Нарезка сегментов</button><button className={activeTab==='projects'?'active':''} onClick={()=>setActiveTab('projects')}>03 Мои проекты</button></div><div className="account-area">{account ? <><div className="account-profile">{account.avatar_url && <img src={account.avatar_url} alt="" referrerPolicy="no-referrer" />}<span>{account.name || account.github_login}</span></div><button className="account-button" onClick={signOut}>ВЫЙТИ</button></> : <a className="account-button login" href="/api/auth/github/start">{authLoading ? '...' : 'ВОЙТИ ЧЕРЕЗ GITHUB'}</a>}</div></div></nav>
    <section className="hero">
      <div className="eyebrow"><span/> AI VIDEO EDITOR <span className="line"/></div>
      <h1>Лучшие моменты.</h1>
      <p className="lead">Монтажёр анализирует речь и кадры, чтобы находить диалоги, реакции и игровые события.</p>
      <div className="stats"><div><b>24/7*</b><small>СЕРВЕРНАЯ ОБРАБОТКА</small></div><div><b>MP4</b><small>ГОТОВЫЙ РЕЗУЛЬТАТ</small></div></div>
    </section>
    {activeTab === 'new' && (
    <section className="panel">
      <div className="panel-head"><div><span className="step">01</span><h2>Новый проект</h2></div><span className="private">● PRIVATE PROCESSING</span></div>
      <form onSubmit={submit}>
        <label htmlFor="vod">ССЫЛКА НА TWITCH VOD</label>
        <div className="urlbox"><span className="twitch">▣</span><input id="vod" value={url} onChange={e=>setUrl(e.target.value)} placeholder="https://www.twitch.tv/videos/..." required/><span className="paste">VOD URL</span></div>
        <div className="options">
          
          <div className="option"><label>КАЧЕСТВО</label><select value={quality} onChange={e=>setQuality(e.target.value)}><option>1080p</option><option>720p</option><option>480p</option></select><small>Выходной MP4</small></div>
        </div>
        <button className="submit" disabled={status==='loading'}>{status==='loading'?'СОЗДАЁМ ЗАДАЧУ…':'ПОДГОТОВИТЬ НАРЕЗКУ'} <span>↗</span></button>
        {message && <div className={'notice '+(status==='error'?'error':'processing')}><strong>{message}</strong></div>}
      </form>
      <p className="disclaimer">Закрытие сайта или браузера не останавливает задачу: её выполняет worker. Продолжительность зависит от размера VOD и доступных ресурсов сервера.</p>
    </section>
    )}
    {activeTab === 'segments' && <section className="panel segment-panel">
      <div className="panel-head"><div><span className="step">02</span><h2>Нарезка сегментов</h2></div><span className="private">● SMART CUTS</span></div>
      <p className="lead segment-lead">Выбери готовое видео лучших моментов. Модель найдёт завершения событий и переходы к следующим моментам, чтобы не разрезать диалоги, реакции и действия посередине.</p>
      <form onSubmit={submitSegmentation}>
        <label htmlFor="source-job">ГОТОВОЕ ВИДЕО</label>
        <select id="source-job" className="source-select" value={selectedSourceJobId} onChange={e=>setSelectedSourceJobId(e.target.value)} required>
          <option value="">Выбери готовый проект…</option>
          {jobs.filter(j=>j.status==='completed' && j.download_url).map(job=><option key={job.id} value={job.id}>{job.stream_title || job.streamer_name || 'Twitch VOD'} · {formatDuration(job.output_duration_seconds)}</option>)}
        </select>
        <div className="segment-spec"><strong>4–6 минут на сегмент</strong><span>Длительность подбирается автоматически. Все сегменты будут длиться 4–6 минут; если модель не найдёт безопасную точку, система выберет ближайшую допустимую границу. Всё видео сохранится без пропусков и наложений.</span></div>
        <button className="submit" disabled={segmentLoading || !selectedSourceJobId}>{segmentLoading?'ЗАПУСКАЕМ…':'НАЙТИ ПЕРЕХОДЫ И НАРЕЗАТЬ'} <span>↗</span></button>
        {segmentMessage && <div className="notice processing"><strong>{segmentMessage}</strong></div>}
      </form>
      <div className="segment-history">
        <div className="history-head"><div><span className="step">02A</span><h2>Результаты сегментации</h2></div></div>
        {segmentHistoryLoading && segmentJobs.length===0 ? <div className="empty">Загружаем список сегментов…</div> : segmentHistoryError && segmentJobs.length===0 ? <div className="empty"><p>{segmentHistoryError}</p><button type="button" className="download-link" onClick={()=>loadSegmentJobs().catch(()=>{})}>ПОВТОРИТЬ ЗАГРУЗКУ ↻</button></div> : segmentJobs.length===0 ? <div className="empty">Здесь появятся нарезанные сегменты.</div> : <div className="job-list">{segmentJobs.map(task=><article className="job-card" key={task.id}>
          <div className="job-top"><div><strong>{task.stream_title || 'Готовое видео'}</strong><small>{formatDate(task.created_at)}</small></div><span className={'status-pill '+task.status}>{task.status==='completed'?'Готово':task.status==='failed'?'Ошибка':task.status==='queued'?'В очереди':'Анализ переходов'}</span></div>
          {task.error && <p className="job-error">{task.error}</p>}
          {task.status==='completed' && <><a className="download-link segment-zip-download" href={task.zip_download_url}>СКАЧАТЬ ВСЕ СЕГМЕНТЫ · ZIP ↗</a><details className="segment-dropdown"><summary>СПИСОК СЕГМЕНТОВ · {(task.segments||[]).length} <span>РАЗВЕРНУТЬ ↓</span></summary><div className="segment-results">{(task.segments||[]).map(segment=><div className="segment-result" key={segment.index}><div><strong>Сегмент {segment.index}</strong><small>{formatDuration(segment.duration_seconds)} · {Math.floor(segment.start_seconds/60)}:{String(Math.floor(segment.start_seconds%60)).padStart(2,'0')} — {Math.floor(segment.end_seconds/60)}:{String(Math.floor(segment.end_seconds%60)).padStart(2,'0')}</small><p>{segment.description || 'Описание не было создано для этого сегмента.'}</p></div><a className="download-link" href={segment.download_url}>СКАЧАТЬ ↗</a></div>)}</div></details></>}
        </article>)}</div>}
      </div>
    </section>}
    {activeTab === 'projects' && <section className="history">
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
    </section>}
    <footer><span>© 2026 ORIANT</span></footer>
  </main>;
}
createRoot(document.getElementById('root')).render(<App/>);
