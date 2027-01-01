import React, { useEffect, useMemo, useRef, useState } from 'react';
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
  const [theme, setTheme] = useState(() => localStorage.getItem('oriant-twitch-theme') || 'light');
  const [url, setUrl] = useState('');
  const [uploadingFile, setUploadingFile] = useState(false);
  const [uploadProgress, setUploadProgress] = useState('');
  const fileInputRef = useRef(null);
  const [quality, setQuality] = useState('1080p');
  const [status, setStatus] = useState('idle');
  const [message, setMessage] = useState('');
  const [jobs, setJobs] = useState([]);
  const [loadingHistory, setLoadingHistory] = useState(true);
  const [activeTab, setActiveTab] = useState('new');
  const [segmentJobs, setSegmentJobs] = useState([]);
  const [selectedSourceJobId, setSelectedSourceJobId] = useState('');
  const [segmentNameTemplate, setSegmentNameTemplate] = useState('Minecraft stream   Part <x> <3');
  const [segmentStartNumber, setSegmentStartNumber] = useState('1');
  const [segmentMode, setSegmentMode] = useState('long');
  const [segmentLoading, setSegmentLoading] = useState(false);
  const [segmentMessage, setSegmentMessage] = useState('');
  const [segmentHistoryLoading, setSegmentHistoryLoading] = useState(false);
  const [segmentHistoryError, setSegmentHistoryError] = useState('');
  const [account, setAccount] = useState(null);
  const [authLoading, setAuthLoading] = useState(true);
  const [accountModalOpen, setAccountModalOpen] = useState(false);
  const [redeemToken, setRedeemToken] = useState('');
  const [redeemLoading, setRedeemLoading] = useState(false);
  const [accountNotice, setAccountNotice] = useState('');
  const [accountNoticeError, setAccountNoticeError] = useState(false);
  const [creditBalance, setCreditBalance] = useState({ highlights: 0, segments: 0 });
  const [paymentLoading, setPaymentLoading] = useState(false);
  const clientKey = useMemo(() => getClientKey(), []);

  useEffect(() => {
    document.body.dataset.theme = theme;
    const meta = document.querySelector('meta[name="theme-color"]');
    if (meta) meta.content = theme === 'light' ? '#f2f8f6' : '#101012';
    try { localStorage.setItem('oriant-twitch-theme', theme); } catch {}
  }, [theme]);

  useEffect(() => {
    let active = true;
    fetch('/api/auth/me')
      .then(res => res.json())
      .then(data => { if (active) setAccount(data.user || null); })
      .catch(() => {})
      .finally(() => { if (active) setAuthLoading(false); });
    return () => { active = false; };
  }, []);

  async function loadCreditBalance() {
    try {
      const res = await fetch('/api/credits');
      const data = await res.json().catch(() => ({}));
      if (res.ok && data.credits) setCreditBalance(data.credits);
    } catch {}
  }

  async function buyPackage() {
    setPaymentLoading(true);
    setAccountNotice('');
    setAccountNoticeError(false);
    try {
      const res = await fetch('/api/checkout', { method: 'POST' });
      const data = await res.json().catch(() => ({}));
      if (!res.ok || !data.confirmation_url) throw new Error(data.error || data.detail || 'Не удалось создать платёж.');
      window.location.assign(data.confirmation_url);
    } catch (err) {
      setAccountNotice(err.message || 'Не удалось открыть оплату.');
      setAccountNoticeError(true);
      setPaymentLoading(false);
    }
  }

  useEffect(() => {
    const orderId = new URLSearchParams(window.location.search).get('payment_id');
    if (!orderId || !account) return;
    let active = true;
    setAccountModalOpen(true);
    setAccountNotice('Проверяем оплату. Начислим пакет автоматически после подтверждения ЮKassa…');
    setAccountNoticeError(false);
    (async () => {
      for (let attempt = 0; attempt < 18 && active; attempt++) {
        try {
          const res = await fetch('/api/payment-status?id=' + encodeURIComponent(orderId));
          const data = await res.json().catch(() => ({}));
          if (res.ok && data.status === 'succeeded' && data.credited) {
            if (active) {
              await loadCreditBalance();
              setAccountNotice('Оплата прошла успешно. На баланс добавлены 1 нарезка и 1 сегментация.');
              window.history.replaceState({}, '', window.location.pathname);
            }
            return;
          }
          if (res.ok && data.status === 'canceled') {
            if (active) {
              setAccountNotice('Платёж отменён. Списание не выполнено.');
              setAccountNoticeError(true);
              window.history.replaceState({}, '', window.location.pathname);
            }
            return;
          }
        } catch {}
        await new Promise(resolve => setTimeout(resolve, 2000));
      }
      if (active) setAccountNotice('Платёж ещё обрабатывается. Баланс обновится после подтверждения; можно закрыть это окно и вернуться позже.');
    })();
    return () => { active = false; };
  }, [account]);

  async function redeemCredits(e) {
    e.preventDefault();
    setRedeemLoading(true);
    setAccountNotice('');
    setAccountNoticeError(false);
    try {
      const res = await fetch('/api/credits', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ token: redeemToken.trim() })
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.detail || data.error || 'Не удалось активировать токен');
      setCreditBalance(data.credits || { highlights: 0, segments: 0 });
      setRedeemToken('');
      setAccountNotice(`Токен активирован: +${data.added?.highlights || 0} нарезок и +${data.added?.segments || 0} сегментаций.`);
    } catch (err) {
      setAccountNotice(err.message || 'Не удалось активировать токен.');
      setAccountNoticeError(true);
    } finally {
      setRedeemLoading(false);
    }
  }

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
    const sourceUrl = url.trim();
    const twitchSource = /^https?:\/\/(www\.)?twitch\.tv\/(videos\/\d+|[a-zA-Z0-9_]+\/video\/\d+)/.test(sourceUrl);
    let photosSource = false;
    if (!twitchSource) {
      try {
        const parsed = new URL(sourceUrl);
        const token = parsed.searchParams.get('token') || '';
        const fileId = parsed.searchParams.get('id') || '';
        photosSource = parsed.protocol === 'https:'
          && parsed.hostname === 'oriant-photos.vercel.app'
          && parsed.pathname === '/api/public-download'
          && [...parsed.searchParams.keys()].sort().join(',') === 'id,token'
          && /^[0-9a-f]{48}$/i.test(token)
          && /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(fileId);
      } catch { photosSource = false; }
    }
    if (!twitchSource && !photosSource) {
      setStatus('error'); setMessage('Вставь ссылку на Twitch VOD или публичную ссылку на VOD из Oriant Photos.'); return;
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
      await loadCreditBalance();
    } catch (err) {
      setStatus('error');
      setMessage(err.message || 'Сервис временно недоступен.');
    }
  }

  async function uploadMp4(file) {
    if (!file) return;
    setMessage('');
    setUploadProgress('');
    if (!/\.mp4$/i.test(file.name) || (file.type && file.type !== 'video/mp4' && file.type !== 'application/octet-stream')) {
      setStatus('error'); setMessage('Выбери видеофайл в формате MP4.'); return;
    }
    setUploadingFile(true);
    setStatus('loading');
    try {
      const auth = await fetch('/api/jobs?upload=1', { headers: { 'x-client-key': clientKey } });
      const authData = await auth.json().catch(() => ({}));
      if (!auth.ok) throw new Error(authData.error || 'Не удалось подготовить безопасную загрузку.');
      const body = new FormData();
      body.append('file', file, file.name);
      body.append('quality', quality);
      if (!authData.client_key) throw new Error('Не удалось определить ключ аккаунта для загрузки. Обнови страницу и войди снова.');
      const data = await new Promise((resolve, reject) => {
        const xhr = new XMLHttpRequest();
        xhr.open('POST', authData.upload_url);
        xhr.setRequestHeader('x-client-key', authData.client_key);
        xhr.setRequestHeader('x-upload-expires', String(authData.expires));
        xhr.setRequestHeader('x-upload-signature', authData.signature);
        xhr.upload.onprogress = event => {
          if (event.lengthComputable) {
            const percent = Math.round((event.loaded / event.total) * 100);
            setUploadProgress(`Загружено ${percent}%`);
          } else {
            setUploadProgress('Отправляем MP4 на сервер…');
          }
        };
        xhr.onload = () => {
          let result = {};
          try { result = JSON.parse(xhr.responseText || '{}'); } catch {}
          if (xhr.status >= 200 && xhr.status < 300) resolve(result);
          else reject(new Error(result.detail || result.error || `Ошибка загрузки: HTTP ${xhr.status}`));
        };
        xhr.onerror = () => reject(new Error('Не удалось связаться с сервером загрузки. Проверь подключение или попробуй файл меньшего размера.'));
        xhr.ontimeout = () => reject(new Error('Сервер слишком долго принимал MP4. Попробуй загрузить файл ещё раз.'));
        xhr.timeout = 30 * 60 * 1000;
        xhr.send(body);
      });
      setStatus('processing');
      setMessage('MP4 загружен. Обработка запущена на сервере — можно закрыть сайт.');
      setUploadProgress('');
      await loadJobs();
      await loadCreditBalance();
    } catch (err) {
      setStatus('error');
      setMessage(err.message || 'Не удалось загрузить MP4.');
      setUploadProgress('');
    } finally {
      setUploadingFile(false);
      if (fileInputRef.current) fileInputRef.current.value = '';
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
        body: JSON.stringify({ source_job_id: selectedSourceJobId, name_template: segmentNameTemplate, start_number: Number(segmentStartNumber), segment_mode: segmentMode })
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || data.error || 'Не удалось запустить нарезку');
      setSegmentMessage('Задача создана. Gemini ищет естественные переходы между моментами.');
      await loadSegmentJobs();
      await loadCreditBalance();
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
    <nav className="nav"><a className="brand" href="#"><img className="brand-mark" src="/favicon.svg" alt="" aria-hidden="true" /> ORIANT <span className="muted">/ Twitch Highlights</span></a><div className="nav-actions"><button type="button" className="theme-toggle" onClick={() => setTheme(current => current === 'dark' ? 'light' : 'dark')} aria-label={theme === 'dark' ? 'Включить светлую тему' : 'Включить тёмную тему'} title={theme === 'dark' ? 'Светлая тема' : 'Тёмная тема'}>{theme === 'dark' ? '☼' : '☾'}</button><div className="tabs"><button className={activeTab==='new'?'active':''} onClick={()=>setActiveTab('new')}>Новый проект</button><button className={activeTab==='segments'?'active':''} onClick={()=>setActiveTab('segments')}>Нарезка сегментов</button><button className={activeTab==='projects'?'active':''} onClick={()=>setActiveTab('projects')}>Мои проекты</button></div><div className="account-area">{account ? <><button type="button" className="account-profile account-profile-trigger" onClick={()=>{setAccountNotice("");setAccountModalOpen(true);loadCreditBalance();}} aria-label="Открыть баланс и активацию токена">{account.avatar_url && <img src={account.avatar_url} alt="" referrerPolicy="no-referrer" />}<span>{account.name || account.github_login}</span></button><button className="account-button" onClick={signOut}>ВЫЙТИ</button></> : <a className="account-button login" href="/api/auth/github/start">{authLoading ? '...' : 'ВОЙТИ ЧЕРЕЗ GITHUB'}</a>}</div></div></nav>
    <section className="hero">
      <div className="eyebrow"><span/> AI VIDEO EDITOR <span className="line"/></div>
      <h1>Лучшие моменты из <em>твоих стримов.</em></h1>
      <p className="lead">Вставь ссылку на Twitch VOD или публичную ссылку на VOD из Oriant Photos. ИИ найдёт яркие моменты и соберёт готовое видео.</p>
      <div className="stats"><div><b>24/7*</b><small>СЕРВЕРНАЯ ОБРАБОТКА</small></div><div><b>MP4</b><small>ГОТОВЫЙ РЕЗУЛЬТАТ</small></div></div>
      <div className="hero-visual" aria-hidden="true">
        <div className="visual-orbit"></div>
        <div className="visual-card visual-back"><span className="visual-tag">AUTO CUT</span><div className="visual-bars"><i/><i/><i/><i/><i/><i/><i/><i/><i/><i/><i/><i/></div></div>
        <div className="visual-card visual-main"><div className="visual-top"><span><i/> HIGHLIGHT DETECTED</span><b>01:24</b></div><div className="visual-screen"><div className="visual-play">▶</div><div className="visual-screen-lines"></div></div><div className="visual-bottom"><span>BEST MOMENT</span><div className="visual-timeline"><i/><i/><i/><i/><i/><i/><i/><i/><i/><i/><i/><i/></div></div></div>
        <div className="visual-chip"><span>✦</span> AI SELECTED</div>
      </div>
    </section>
    <div className="service-notice" role="status" aria-live="polite">
      <span className="service-notice-icon" aria-hidden="true">!</span>
      <div><strong>Временные неполадки на серверах</strong><p>Некоторые функции сайта могут работать нестабильно или быть временно недоступны. Мы уже занимаемся устранением проблемы. Спасибо за понимание.</p></div>
    </div>
    {activeTab === 'new' && (
    <section className="panel">
      <div className="panel-head"><div><span className="step">01</span><h2>Новый проект</h2></div><span className="private">● PRIVATE PROCESSING</span></div>
      <form onSubmit={submit}>
        <label htmlFor="vod">ССЫЛКА НА VOD</label>
        <div className="urlbox"><span className="twitch">▣</span><input id="vod" value={url} onChange={e=>setUrl(e.target.value)} placeholder="Ссылка на Twitch VOD или VOD из Oriant Photos" required/><span className="paste">VIDEO URL</span></div>
        <div className="upload-alternative">
          <span>ИЛИ</span>
          <input ref={fileInputRef} className="file-input" type="file" accept=".mp4,video/mp4" onChange={e=>uploadMp4(e.target.files?.[0])}/>
          <button type="button" className="upload-button" disabled={uploadingFile || status==='loading'} onClick={()=>fileInputRef.current?.click()}><span>↑</span> {uploadingFile ? 'ЗАГРУЖАЕМ MP4…' : 'ЗАГРУЗИТЬ СВОЙ MP4'}</button>
        </div>
        <div className="options">
          <div className="option"><label>КАЧЕСТВО</label><select value={quality} onChange={e=>setQuality(e.target.value)}><option>1080p</option><option>720p</option><option>480p</option></select><small>Выходной MP4</small></div>
        </div>
        <button className="submit" disabled={status==='loading' || uploadingFile}>{status==='loading'?'СОЗДАЁМ ЗАДАЧУ…':'ПОДГОТОВИТЬ НАРЕЗКУ'} <span>↗</span></button>
        {uploadProgress && <div className="notice processing"><strong>{uploadProgress}</strong></div>}
        {message && <div className={'notice '+(status==='error'?'error':'processing')}><strong>{message}</strong></div>}
      </form>
      <p className="disclaimer">Закрытие сайта или браузера не останавливает задачу: её выполняет worker. Продолжительность зависит от размера VOD и доступных ресурсов сервера.</p>
    </section>
    )}
    {activeTab === 'segments' && <section className="panel segment-panel">
      <div className="panel-head"><div><span className="step">02</span><h2>Нарезка сегментов</h2></div><span className="private">● SMART CUTS</span></div>
      <p className="lead segment-lead">Выбери готовое видео лучших моментов. Модель найдёт завершения событий и переходы к следующим моментам, чтобы не разрезать диалоги, реакции и действия посередине.</p>
      <form onSubmit={submitSegmentation}>
        <div className="segment-naming">
          <div className="segment-naming-heading">
            <div><strong>НАЗВАНИЯ ФАЙЛОВ</strong><small>Настрой имя каждого MP4 перед запуском нарезки.</small></div>
          </div>
          <label htmlFor="segment-name-template">ШАБЛОН НАЗВАНИЯ</label>
          <input id="segment-name-template" className="segment-name-input" value={segmentNameTemplate} onChange={e=>setSegmentNameTemplate(e.target.value)} maxLength={160} placeholder="Minecraft stream Part <x> <3" />
          <div className="segment-name-options">
            <div><label htmlFor="segment-start-number">НАЧАЛЬНЫЙ НОМЕР</label><input id="segment-start-number" className="segment-number-input" type="number" min="0" max="999999" step="1" value={segmentStartNumber} onChange={e=>setSegmentStartNumber(e.target.value)} /></div>
            <p><code>&lt;x&gt;</code> автоматически заменяется номером сегмента. Например: <strong>{(segmentNameTemplate || 'Segment <x>').replace(/<x>/gi, String(Math.max(0, Number(segmentStartNumber) || 0))).replace(/[<>:"/\\|?*\x00-\x1F]/g, '').trim() || 'Segment'}.mp4</strong></p>
          </div>
          <small className="segment-name-hint">Нумерация будет идти подряд от выбранного числа. Недопустимые для имени файла символы будут удалены.</small>
        </div>
        <label htmlFor="source-job">ГОТОВОЕ ВИДЕО</label>
        <select id="source-job" className="source-select" value={selectedSourceJobId} onChange={e=>setSelectedSourceJobId(e.target.value)} required>
          <option value="">Выбери готовый проект…</option>
          {jobs.filter(j=>j.status==='completed' && j.download_url).map(job=><option key={job.id} value={job.id}>{job.stream_title || job.streamer_name || 'Twitch VOD'} · {formatDuration(job.output_duration_seconds)}</option>)}
        </select>
        <div className="segment-mode-option">
          <label htmlFor="segment-mode">ДЛИТЕЛЬНОСТЬ СЕГМЕНТОВ</label>
          <select id="segment-mode" className="source-select" value={segmentMode} onChange={e=>setSegmentMode(e.target.value)}>
            <option value="short">Короткие — до 2:55</option>
            <option value="long">Длинные — 4–6 минут</option>
          </select>
          <div className="segment-spec"><strong>{segmentMode === 'short' ? 'Не длиннее 2:55' : '4–6 минут на сегмент'}</strong><span>{segmentMode === 'short' ? 'Каждый сегмент будет длиться не более 235 секунд. Система старается резать по завершённым событиям; если безопасного перехода нет, выберет ближайшую допустимую границу. Всё видео сохранится без пропусков и наложений.' : 'Длительность подбирается автоматически. Все сегменты будут длиться 4–6 минут; если модель не найдёт безопасную точку, система выберет ближайшую допустимую границу. Всё видео сохранится без пропусков и наложений.'}</span></div>
        </div>
        <button className="submit" disabled={segmentLoading || !selectedSourceJobId}>{segmentLoading?'ЗАПУСКАЕМ…':'НАЙТИ ПЕРЕХОДЫ И НАРЕЗАТЬ'} <span>↗</span></button>
        {segmentMessage && <div className="notice processing"><strong>{segmentMessage}</strong></div>}
      </form>
      <div className="segment-history">
        <div className="history-head"><div><span className="step">02A</span><h2>Результаты сегментации</h2></div></div>
        {segmentHistoryLoading && segmentJobs.length===0 ? <div className="empty">Загружаем список сегментов…</div> : segmentHistoryError && segmentJobs.length===0 ? <div className="empty"><p>{segmentHistoryError}</p><button type="button" className="download-link" onClick={()=>loadSegmentJobs().catch(()=>{})}>ПОВТОРИТЬ ЗАГРУЗКУ ↻</button></div> : segmentJobs.length===0 ? <div className="empty">Здесь появятся нарезанные сегменты.</div> : <div className="job-list">{segmentJobs.map(task=><article className="job-card" key={task.id}>
          <div className="job-top"><div><strong>{task.stream_title || 'Готовое видео'}</strong><small>{formatDate(task.created_at)} · {task.segment_mode === 'short' ? 'до 2:55' : '4–6 минут'}</small></div><span className={'status-pill '+task.status}>{task.status==='completed'?'Готово':task.status==='expired'?'Срок хранения истёк':task.status==='failed'?'Ошибка':task.status==='queued'?'В очереди':'Анализ переходов'}</span></div>
          <div className="segment-worker-meta"><span>ВОРКЕР</span><strong>{task.worker_id === 'secondary' ? 'Secondary' : 'Primary'}</strong></div>
          {task.total_segments > 0 && <div className="segment-progress"><div className="counter-row"><span>ОБРАБОТАНО СЕГМЕНТОВ</span><strong>{task.processed_segments || 0} / {task.total_segments}</strong></div><div className="segment-progress-track"><span style={{width: `${Math.min(100, Math.round(((task.processed_segments || 0) / task.total_segments) * 100))}%`}} /></div></div>}
          {task.error && <p className="job-error">{task.error}</p>}
          {task.status==='completed' && <><a className="download-link segment-zip-download" href={task.zip_download_url}>СКАЧАТЬ ВСЕ СЕГМЕНТЫ · ZIP ↗</a><details className="segment-dropdown"><summary>СПИСОК СЕГМЕНТОВ · {(task.segments||[]).length} <span>РАЗВЕРНУТЬ ↓</span></summary><div className="segment-results">{(task.segments||[]).map(segment=><div className="segment-result" key={segment.index}><div><strong>Сегмент {segment.index}</strong><small>{formatDuration(segment.duration_seconds)} · {Math.floor(segment.start_seconds/60)}:{String(Math.floor(segment.start_seconds%60)).padStart(2,'0')} — {Math.floor(segment.end_seconds/60)}:{String(Math.floor(segment.end_seconds%60)).padStart(2,'0')}</small><p>{segment.description || 'Описание не было создано для этого сегмента.'}</p></div><a className="download-link" href={segment.download_url}>СКАЧАТЬ ↗</a></div>)}</div></details></>}
          {task.status==='expired' && <p className="job-retention">Срок хранения сегментов истёк — файлы удалены из хранилища. Чтобы скачать их, запусти сегментацию заново.</p>}
        </article>)}</div>}
      </div>
    </section>}
    {activeTab === 'projects' && <section className="history">
      <div className="history-head"><div><span className="step">03</span><h2>Мои проекты</h2></div><span className="history-count">{activeCount} В РАБОТЕ · {jobs.length} ВСЕГО</span></div>
      {loadingHistory ? <div className="empty">Загружаем сохранённые проекты…</div> : jobs.length === 0 ? <div className="empty">Пока нет проектов. Создай первую нарезку — она появится здесь и останется доступна при следующем посещении.</div> :
        <div className="job-list">{jobs.map(job => <article className="job-card" key={job.id}>
          <div className="job-top"><div><strong>{job.stream_title || job.streamer_name || 'Twitch VOD'}</strong><small>{formatDate(job.created_at)}</small></div><span className={'status-pill '+(job.status === 'completed' && !job.download_url ? 'expired' : job.status)}>{job.status === 'completed' && !job.download_url ? 'Срок хранения истёк' : (statusLabels[job.status] || job.status)}</span></div>
          <div className="job-meta"><span>Цель: {job.target_percent}%</span><span>{job.quality}</span><span>Исходник: {formatDuration(job.source_duration_seconds)}</span><span>Итог: {formatDuration(job.output_duration_seconds)}</span></div>
          {job.status === 'completed' && !job.download_url && <p className="job-retention">Срок хранения готового видео истёк — файл удалён из хранилища.</p>}
          {['analyzing', 'waiting_transcription'].includes(job.status) && <div className="processing-counters"><div className="counter-row"><span>GROQ · РАСПОЗНАВАНИЕ РЕЧИ</span><strong>{job.groq_completed_chunks || 0} / {job.groq_total_chunks || 0} фрагментов</strong></div><div className="counter-row"><span>GEMINI · АНАЛИЗ ВИДЕО</span><strong>{job.gemini_completed_segments || 0} / {job.gemini_total_segments || 0} сегментов</strong></div></div>}
          {job.status !== 'completed' && job.status !== 'failed' && <div className="job-progress"><span/></div>}
          {job.error && <p className="job-error">{job.error}</p>}
          {job.status === 'completed' && job.download_url && <div className="result-actions"><video controls preload="none" src={job.download_url}/><a className="download-link" href={job.download_url}>СКАЧАТЬ ГОТОВОЕ ВИДЕО ↗</a></div>}
        </article>)}</div>}
    </section>}
    {accountModalOpen && <div className="account-modal-backdrop" onMouseDown={e=>{if(e.target===e.currentTarget)setAccountModalOpen(false);}}>
      <section className="account-modal" role="dialog" aria-modal="true" aria-labelledby="account-modal-title">
        <button type="button" className="modal-close" onClick={()=>setAccountModalOpen(false)} aria-label="Закрыть">×</button>
        <div className="modal-eyebrow">TWITCH HIGHLIGHTS · ACCOUNT</div>
        <h2 id="account-modal-title">Баланс и пакеты</h2>
        <p className="modal-description">Активируй одноразовый токен или пополни доступ к обработке видео.</p>
        <div className="credit-grid">
          <div><strong>{creditBalance.highlights}</strong><span>НАРЕЗКИ</span></div>
          <div><strong>{creditBalance.segments}</strong><span>СЕГМЕНТАЦИИ</span></div>
        </div>
        <form className="redeem-form" onSubmit={redeemCredits}>
          <label htmlFor="redeem-token">АКТИВАЦИЯ ТОКЕНА</label>
          <input id="redeem-token" value={redeemToken} onChange={e=>setRedeemToken(e.target.value)} placeholder="TH-ВСТАВЬТЕ-КОД" autoComplete="off" required />
          <button className="submit" disabled={redeemLoading || !redeemToken.trim()}>{redeemLoading?'ПРОВЕРЯЕМ ТОКЕН…':'АКТИВИРОВАТЬ ТОКЕН ↗'}</button>
        </form>
        <div className="package-option">
          <div><span className="package-label">ОДИН ПАКЕТ</span><strong>7 ₽</strong><small>+1 нарезка и +1 сегментация</small></div>
          <button type="button" className="package-buy" onClick={buyPackage} disabled={paymentLoading}>{paymentLoading?'СОЗДАЁМ ПЛАТЁЖ…':'КУПИТЬ ПАКЕТ ↗'}</button>
        </div>
        {accountNotice && <div className={'notice '+(accountNoticeError?'error':'success')}>{accountNotice}</div>}
      </section>
    </div>}
    <footer className="site-footer"><span>© 2026 ORIANT</span><div className="footer-support"><span>При возникновении ошибок или вопросов обращайтесь:</span><a href="https://t.me/oriant_oda" target="_blank" rel="noreferrer">@oriant_oda</a><a href="mailto:oriant765@hotmail.com">oriant765@hotmail.com</a></div></footer>
  </main>;
}
createRoot(document.getElementById('root')).render(<App/>);
