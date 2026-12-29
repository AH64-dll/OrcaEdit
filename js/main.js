/* Orca Editor website interactions: Aero/Minimal theme switch, live monitor/timeline sync, copy buttons. */
(() => {
  const root = document.documentElement;
  const statusToast = document.getElementById('copy-status');
  const video = document.getElementById('trailer');
  const playBtn = document.getElementById('btn-play');
  const prevBtn = document.getElementById('btn-prev-frame');
  const nextBtn = document.getElementById('btn-next-frame');
  const muteBtn = document.getElementById('btn-mute');
  const seekSlider = document.getElementById('seek-slider');
  const timeCurrent = document.getElementById('time-current');
  const timeTotal = document.getElementById('time-total');
  const tlTimecode = document.getElementById('tl-timecode');
  const monitorState = document.getElementById('monitor-state');
  const playheadCap = document.getElementById('tl-playhead-cap');
  const playheadLines = document.querySelectorAll('[data-playhead-line]');
  const ruler = document.getElementById('tl-ruler');
  const wsStatus = document.getElementById('ws-status');

  const inspName = document.getElementById('insp-name');
  const inspTrack = document.getElementById('insp-track');
  const inspStart = document.getElementById('insp-start');
  const inspLen = document.getElementById('insp-len');
  const inspFx = document.getElementById('insp-fx');

  let playheadSec = 0;
  let pendingSeek = null;
  let selectedClipId = 'v1-intro';
  let clearToast;

  function notify(msg) {
    if (!statusToast) return;
    statusToast.textContent = msg;
    clearTimeout(clearToast);
    clearToast = setTimeout(() => { statusToast.textContent = ''; }, 2800);
  }

  function isMinimal() {
    return root.getAttribute('data-skin') === 'minimal';
  }

  function formatTime(sec) {
    const t = Math.max(0, Number.isFinite(sec) ? sec : 0);
    if (isMinimal()) {
      const ms = Math.round(t * 1000);
      const m = String(Math.floor(ms / 60000)).padStart(2, '0');
      const s = String(Math.floor(ms / 1000) % 60).padStart(2, '0');
      const f = String(ms % 1000).padStart(3, '0');
      return `${m}:${s}.${f}`;
    }
    const cs = Math.round(t * 100);
    const m = String(Math.floor(cs / 6000)).padStart(2, '0');
    const s = String(Math.floor(cs / 100) % 60).padStart(2, '0');
    const f = String(cs % 100).padStart(2, '0');
    return `${m}:${s}.${f}`;
  }

  function duration() {
    return (video && Number.isFinite(video.duration) && video.duration > 0) ? video.duration : 10;
  }

  function renderPlayhead(sec) {
    const dur = duration();
    playheadSec = Math.max(0, Math.min(dur, Number.isFinite(sec) ? sec : 0));
    const pct = dur > 0 ? (playheadSec / dur) * 100 : 0;
    const formatted = formatTime(playheadSec);
    if (timeCurrent) timeCurrent.textContent = formatted;
    if (timeTotal) timeTotal.textContent = `/ ${formatTime(dur)}`;
    if (tlTimecode) tlTimecode.textContent = formatted;
    if (seekSlider) {
      seekSlider.max = String(dur);
      seekSlider.value = String(playheadSec);
    }
    if (playheadCap) playheadCap.style.left = `${pct}%`;
    playheadLines.forEach(el => { el.style.left = `${pct}%`; });
  }

  function seekTo(sec) {
    const dur = duration();
    const target = Math.max(0, Math.min(dur, sec));
    renderPlayhead(target);
    if (!video) return;
    pendingSeek = target;
    try {
      if (video.readyState >= 1) {
        video.currentTime = target;
      }
    } catch {}
  }

  function refreshInspector() {
    const clip = document.querySelector(`.tl-clip[data-clip-id="${selectedClipId}"]`);
    if (!clip) return;
    const start = parseFloat(clip.dataset.start || '0');
    const len = parseFloat(clip.dataset.len || '0');
    if (inspName) inspName.textContent = clip.dataset.name || '';
    if (inspTrack) inspTrack.textContent = clip.dataset.track || '';
    if (inspStart) inspStart.textContent = formatTime(start);
    if (inspLen) inspLen.textContent = formatTime(len);
    if (inspFx) inspFx.textContent = clip.dataset.fx || '';
  }

  function selectClipById(clipId, shouldSeek) {
    const clip = document.querySelector(`.tl-clip[data-clip-id="${clipId}"]`);
    if (!clip) return;
    selectedClipId = clipId;
    document.querySelectorAll('.tl-clip').forEach(c => c.classList.toggle('is-selected', c === clip));
    document.querySelectorAll('.ws-asset').forEach(a => a.classList.toggle('is-selected', a.dataset.clip === clipId));
    refreshInspector();
    if (wsStatus) wsStatus.textContent = `Selected ${clip.dataset.name} (${clip.dataset.track})`;
    if (shouldSeek) seekTo(parseFloat(clip.dataset.start || '0'));
  }

  function applySkin(skin, announce) {
    const next = skin === 'minimal' ? 'minimal' : 'aero';
    root.setAttribute('data-skin', next);
    try { localStorage.setItem('orca-site-skin', next); } catch {}
    document.querySelectorAll('[data-set-skin]').forEach(btn => {
      if (btn.classList.contains('skin-btn')) {
        btn.setAttribute('aria-pressed', String(btn.dataset.setSkin === next));
      }
    });
    renderPlayhead(playheadSec);
    refreshInspector();
    if (announce) {
      notify(next === 'minimal' ? 'Minimal (Rune) skin active.' : 'Aero (Iris) skin active.');
    }
  }

  document.querySelectorAll('[data-set-skin]').forEach(btn => {
    btn.addEventListener('click', () => applySkin(btn.dataset.setSkin, true));
  });

  document.querySelectorAll('.tl-clip').forEach(clip => {
    clip.addEventListener('click', () => selectClipById(clip.dataset.clipId, true));
  });

  document.querySelectorAll('.ws-asset').forEach(asset => {
    asset.addEventListener('click', () => selectClipById(asset.dataset.clip, true));
  });

  if (video) {
    const togglePlay = () => {
      if (video.paused || video.ended) {
        if (video.ended) {
          playheadSec = 0;
          video.currentTime = 0;
        }
        video.play().catch(() => {});
      } else {
        video.pause();
      }
    };

    if (playBtn) playBtn.addEventListener('click', togglePlay);
    video.addEventListener('click', togglePlay);

    if (prevBtn) {
      prevBtn.addEventListener('click', () => {
        video.pause();
        seekTo(playheadSec - (1 / 60));
      });
    }
    if (nextBtn) {
      nextBtn.addEventListener('click', () => {
        video.pause();
        seekTo(playheadSec + (1 / 60));
      });
    }
    if (muteBtn) {
      muteBtn.addEventListener('click', () => {
        video.muted = !video.muted;
        muteBtn.setAttribute('aria-pressed', String(video.muted));
        muteBtn.textContent = video.muted ? 'Muted' : 'Sound';
      });
    }
    if (seekSlider) {
      seekSlider.addEventListener('input', () => {
        seekTo(parseFloat(seekSlider.value));
      });
    }
    if (ruler) {
      ruler.addEventListener('click', ev => {
        const rect = ruler.getBoundingClientRect();
        const frac = Math.max(0, Math.min(1, (ev.clientX - rect.left) / rect.width));
        seekTo(frac * duration());
      });
    }

    video.addEventListener('play', () => {
      if (playBtn) {
        playBtn.textContent = 'Pause';
        playBtn.setAttribute('aria-label', 'Pause trailer');
      }
      if (monitorState) monitorState.textContent = 'Playing';
    });
    video.addEventListener('pause', () => {
      if (playBtn) {
        playBtn.textContent = 'Play';
        playBtn.setAttribute('aria-label', 'Play trailer');
      }
      if (monitorState) monitorState.textContent = 'Live';
    });
    video.addEventListener('ended', () => {
      if (playBtn) {
        playBtn.textContent = 'Play';
        playBtn.setAttribute('aria-label', 'Play trailer');
      }
      if (monitorState) monitorState.textContent = 'Live';
      renderPlayhead(duration());
    });
    video.addEventListener('loadedmetadata', () => {
      renderPlayhead(playheadSec);
      if (pendingSeek !== null) {
        try { video.currentTime = pendingSeek; } catch {}
      }
    });
    video.addEventListener('timeupdate', () => {
      if (!video.paused || Math.abs(video.currentTime - playheadSec) < 0.25) {
        renderPlayhead(video.currentTime);
      }
    });
  }

  // Copy buttons
  document.querySelectorAll('[data-copy]').forEach(button => {
    button.hidden = false;
    button.addEventListener('click', async () => {
      const code = document.getElementById(button.dataset.copy);
      if (!code) return;
      try {
        await navigator.clipboard.writeText(code.textContent.trim());
        notify('Commands copied.');
      } catch {
        const selection = window.getSelection();
        const range = document.createRange();
        range.selectNodeContents(code);
        selection.removeAllRanges();
        selection.addRange(range);
        notify('Commands selected. Press Ctrl+C to copy.');
      }
    });
  });

  // Initialize skin & inspector
  applySkin(root.getAttribute('data-skin') || 'aero', false);
})();
