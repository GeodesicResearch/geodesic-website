// Nav, and a post's contents list and wide formulas.
(function () {
  const nav = document.getElementById('nav');
  const toggle = document.getElementById('navToggle');
  const links = document.getElementById('navLinks');
  const onScroll = () => nav.classList.toggle('scrolled', window.scrollY > 60);
  window.addEventListener('scroll', onScroll, { passive: true });
  onScroll();
  toggle.addEventListener('click', () => {
    toggle.setAttribute('aria-expanded', links.classList.toggle('open'));
  });

  const toc = document.getElementById('toc');
  if (toc) {
    const wide = window.matchMedia('(min-width: 1180px)');
    const sync = () => { toc.open = wide.matches; };
    wide.addEventListener('change', sync);
    sync();
    const entries = [...toc.querySelectorAll('a')].map((a) => [a, document.getElementById(a.hash.slice(1))]);
    const mark = () => {
      let current = null;
      for (const [a, h] of entries) if (h && h.getBoundingClientRect().top < 120) current = a;
      entries.forEach(([a]) => a.classList.toggle('is-current', a === current));
    };
    window.addEventListener('scroll', mark, { passive: true });
    mark();
    toc.addEventListener('click', (e) => { if (e.target.closest('a') && !wide.matches) toc.open = false; });
  }

  // An inline formula wider than the column gets its own scroll area.
  const fitMath = () => document.querySelectorAll('.post-body mjx-container:not([display="true"])').forEach((m) => {
    m.classList.remove('math-wide');
    const block = m.closest('p, li, td, figcaption, div');
    if (m.getBoundingClientRect().width > block.clientWidth && block.clientWidth) m.classList.add('math-wide');
  });
  if (document.querySelector('.post-body mjx-container')) {
    document.fonts.ready.then(fitMath);
    window.addEventListener('resize', fitMath);
    document.querySelectorAll('.post-body details').forEach((d) => d.addEventListener('toggle', fitMath));
  }

  // A link to something inside a collapsed block opens the block first.
  const reveal = () => {
    const el = location.hash.length > 1 && document.getElementById(decodeURIComponent(location.hash.slice(1)));
    const box = el && el.closest('.post-body details:not([open])');
    if (box) { box.open = true; el.scrollIntoView(); }
  };
  window.addEventListener('hashchange', reveal);
  reveal();
})();
