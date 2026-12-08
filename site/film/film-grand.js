// Film of the demo, version A+: large poster with "Watch · 0:50"; the film opens in a large window over the page.
// Never any autoplay, not even muted: sound starts only from the visitor's click, always from 0:00.
// Escape, the cross and a click beside close and pause.
// English subtitles (data-film-vtt), OFF by default (Frédéric, 07/12/2026: they pull the eye away from what the film
// shows; the film opens with sound). A slim band under the picture holds the CC button; turned on, the band grows to
// two lines and the subtitles are drawn in it, never over the picture. In native full screen (phone) the browser's own VTT rendering takes over.
(() => {
  const posters = document.querySelectorAll('[data-film-src]');
  if (!posters.length) return;
  const phone = () => window.matchMedia('(max-width: 700px)').matches;
  posters.forEach((btn) => {
    let dlg = null, video = null, subs = null, cc = null, lastFocus = null, wentFull = false, subsOn = false;
    const track = () => (video && video.textTracks[0]) || null;
    const isFull = () => document.fullscreenElement === video || !!video.webkitDisplayingFullscreen;
    const draw = () => {
      const t = track();
      const c = subsOn && t && t.mode === 'hidden' && t.activeCues && t.activeCues[0];
      subs.textContent = '';
      if (c) c.text.split('\n').forEach((l, i) => { if (i) subs.appendChild(document.createElement('br')); subs.appendChild(document.createTextNode(l)); });
    };
    const mode = () => { dlg.classList.toggle('film-subs-off', !subsOn); const t = track(); if (t) t.mode = (subsOn && isFull()) ? 'showing' : 'hidden'; draw(); };
    const build = () => {
      dlg = document.createElement('dialog');
      dlg.className = 'film-dialog';
      dlg.setAttribute('aria-label', btn.dataset.filmLabel || 'Film of the demo');
      dlg.innerHTML =
        '<div class="film-dialog-stage">' +
        '<div class="film-dialog-frame"><video class="film-dialog-video" controls preload="none"></video></div>' +
        '<div class="film-band"><p class="film-subs"></p>' +
        '<button type="button" class="film-cc" aria-pressed="false" aria-label="Subtitles" title="Subtitles on or off">CC</button></div>' +
        '<button type="button" class="film-dialog-close" aria-label="Close the film">' +
        '<svg viewBox="0 0 24 24" width="22" height="22" aria-hidden="true"><path d="M5 5l14 14M19 5L5 19" stroke="currentColor" stroke-width="2.2" stroke-linecap="round"/></svg>' +
        '</button></div>';
      video = dlg.querySelector('video');
      subs = dlg.querySelector('.film-subs');
      cc = dlg.querySelector('.film-cc');
      if (btn.dataset.filmRatio) dlg.style.setProperty('--film-ratio', btn.dataset.filmRatio);
      if (btn.dataset.filmRatioN) dlg.style.setProperty('--film-ratio-n', btn.dataset.filmRatioN);
      if (btn.dataset.filmPoster) video.poster = btn.dataset.filmPoster;
      video.src = btn.dataset.filmSrc;
      if (btn.dataset.filmVtt) {
        const t = document.createElement('track');
        t.kind = 'subtitles'; t.srclang = 'en'; t.label = 'English'; t.src = btn.dataset.filmVtt; t.default = false;
        video.appendChild(t); dlg.classList.add('film-subs-off');
      } else dlg.classList.add('film-no-subs');
      // the window lives under <body>: carry the page's film colours and type to it
      const cs = getComputedStyle(btn.closest('.film-hero') || btn);
      ['--film-text-font', '--film-cue-bg', '--film-cue-ink', '--film-accent'].forEach((k) => {
        const x = (cs.getPropertyValue(k) || '').trim(); if (x) dlg.style.setProperty(k, x);
      });
      document.body.appendChild(dlg);
      dlg.querySelector('.film-dialog-close').addEventListener('click', () => dlg.close());
      dlg.addEventListener('click', (e) => { if (!e.target.closest('.film-dialog-stage')) dlg.close(); });
      cc.addEventListener('click', () => { subsOn = !subsOn; cc.setAttribute('aria-pressed', String(subsOn)); mode(); });
      video.textTracks.addEventListener('addtrack', (e) => e.track.addEventListener('cuechange', draw));
      if (track()) track().addEventListener('cuechange', draw);
      video.addEventListener('webkitbeginfullscreen', () => { const t = track(); if (t && subsOn) t.mode = 'showing'; });
      video.addEventListener('webkitendfullscreen', () => { if (dlg.open) dlg.close(); });
      document.addEventListener('fullscreenchange', () => {
        mode();
        if (document.fullscreenElement === video) { wentFull = true; return; }
        if (!document.fullscreenElement && wentFull && dlg.open) dlg.close();
      });
      dlg.addEventListener('close', () => {
        video.pause();
        document.documentElement.classList.remove('film-open');
        if (document.fullscreenElement) document.exitFullscreen().catch(() => {});
        wentFull = false;
        if (lastFocus) lastFocus.focus({ preventScroll: true });
      });
    };
    btn.addEventListener('click', () => {
      if (!dlg) build();
      lastFocus = btn;
      const small = phone();
      if (small) video.removeAttribute('playsinline'); else video.setAttribute('playsinline', '');
      const t = track(); if (t) t.mode = (small && subsOn) ? 'showing' : 'hidden';
      document.documentElement.classList.add('film-open');
      dlg.showModal();
      try { video.currentTime = 0; } catch (e) { /* not loaded yet: starts at 0 anyway */ }
      video.muted = false;
      const p = video.play();
      if (p && p.catch) p.catch(() => {});
      if (small && video.requestFullscreen) video.requestFullscreen().catch(() => {});
      else if (!small) dlg.querySelector('.film-dialog-close').focus({ preventScroll: true });
      draw();
    });
  });
})();
