/* Follow-along for the lesson narration.
 *
 * While a lesson's MP3 plays, this highlights the block the narrator is on
 * (heading, paragraph, list item, code block, table...) and gently scrolls the
 * page so that block stays in view. Timings come from /audio-sync/<slug>.json,
 * made by scripts/lesson_sync.py (forced alignment of the spoken script).
 *
 *   var sync = NarrationSync.attach({ audio: audioEl, root: lessonEl, slug: '003-what-are-c-and-net' });
 *   sync.destroy();
 *
 * - Works with any scroll container (the page, or a scrolling panel like the
 *   course player), any screen size, and re-measures every frame, so rotating a
 *   phone or resizing the window just works.
 * - If the reader scrolls by hand, following pauses and a "Follow along" button
 *   appears; one tap brings the page back to the narrator.
 * - Respects "reduce motion": jumps instead of gliding.
 *
 * NarrationSync.dock(player, slot) keeps a player visible: when its normal place
 * scrolls out of view while it's open, it floats at the bottom of the screen.
 */
(function () {
    'use strict';

    var BLOCK_SEL = 'h2,h3,h4,p,li,pre,table,dt,dd,blockquote,figcaption,.step-label';
    var SKIP_SEL = '.quiz-question,.standalone-related,.standalone-lesson-nav,.ss-listen,nav,header,footer,script,style,[data-narr-skip]';
    var READ_LINE = 0.38;          // where the line being read sits, as a share of the visible height
    var reduceMotion = false;
    try { reduceMotion = window.matchMedia('(prefers-reduced-motion: reduce)').matches; } catch (e) {}

    var css = document.createElement('style');
    css.textContent =
        '.narr-active{background:rgba(139,92,246,.13)!important;box-shadow:-4px 0 0 0 #8B5CF6;border-radius:6px;transition:background .35s ease,box-shadow .35s ease}' +
        'li.narr-active,p.narr-active,dd.narr-active,dt.narr-active{padding-left:6px;margin-left:-6px}' +
        '.narr-follow{position:fixed;right:16px;bottom:calc(92px + var(--narr-lift,0px) + env(safe-area-inset-bottom,0px));z-index:2147483000;display:none;align-items:center;gap:6px;' +
        'padding:9px 14px;border-radius:999px;border:1px solid rgba(139,92,246,.6);background:#1E1638;color:#EDE9FE;font:600 13.5px/1.1 system-ui,-apple-system,Segoe UI,sans-serif;' +
        'box-shadow:0 6px 24px rgba(0,0,0,.35);cursor:pointer}' +
        '.narr-follow.show{display:inline-flex}.narr-follow:hover{background:#2A1F4D}' +
        '.narr-follow:focus-visible{outline:2px solid #C4B5FD;outline-offset:2px}' +
        '.narr-docked{position:fixed!important;left:50%!important;transform:translateX(-50%)!important;bottom:calc(12px + env(safe-area-inset-bottom,0px))!important;' +
        'top:auto!important;margin:0!important;width:min(600px,calc(100vw - 20px))!important;max-width:none!important;z-index:2147482999!important;' +
        'box-shadow:0 10px 32px rgba(0,0,0,.45)!important;background:#12151C!important;border:1px solid #2A3042!important;border-radius:14px!important}' +
        '@media (max-width:520px){.narr-follow{right:10px;bottom:calc(118px + var(--narr-lift,0px) + env(safe-area-inset-bottom,0px))}}';
    document.head.appendChild(css);

    function fingerprint(text) {
        return (text || '').toLowerCase().replace(/[^a-z0-9]+/g, ' ').trim().replace(/\s+/g, ' ').slice(0, 80);
    }

    function isBlock(el) { return el.matches && el.matches(BLOCK_SEL); }

    function blocksOf(root) {
        var all = root.querySelectorAll(BLOCK_SEL), out = [];
        for (var i = 0; i < all.length; i++) {
            var el = all[i];
            if (el.closest(SKIP_SEL) && root.contains(el.closest(SKIP_SEL))) continue;
            var p = el.parentElement, nested = false;
            while (p && p !== root) { if (isBlock(p)) { nested = true; break; } p = p.parentElement; }
            if (nested) continue;
            var fp = fingerprint(el.textContent);
            if (fp.length >= 3) out.push({ el: el, fp: fp });
        }
        return out;
    }

    function scrollerOf(el) {
        var p = el.parentElement;
        while (p && p !== document.body && p !== document.documentElement) {
            var oy = getComputedStyle(p).overflowY;
            if ((oy === 'auto' || oy === 'scroll') && p.scrollHeight > p.clientHeight + 4) return p;
            p = p.parentElement;
        }
        return document.scrollingElement || document.documentElement;
    }

    // Set a scroll position immediately, even where the page uses CSS smooth scrolling
    // (which would otherwise turn each small step into a slow animation).
    function setTop(sc, v) {
        try { sc.scrollTo({ top: v, behavior: 'instant' }); } catch (e) { sc.scrollTop = v; }
    }

    function attach(opts) {
        var audio = opts.audio, root = opts.root, slug = opts.slug;
        var marks = [], current = -1, follow = true, raf = 0, dead = false, lastRootLen = -1;
        var pill = document.createElement('button');
        pill.type = 'button';
        pill.className = 'narr-follow';
        pill.innerHTML = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" aria-hidden="true"><path d="M12 5v14M5 12l7 7 7-7"/></svg><span>Follow along</span>';
        pill.setAttribute('aria-label', 'Scroll back to the part being read and keep following');
        document.body.appendChild(pill);

        function bind(raw) {
            // Match each timing mark to its block on the page, in order.
            var blocks = blocksOf(root), j = 0, out = [];
            lastRootLen = blocks.length;
            for (var i = 0; i < raw.length; i++) {
                var t = raw[i][0], fp = raw[i][1], found = -1;
                for (var k = j; k < blocks.length; k++) { if (blocks[k].fp === fp) { found = k; break; } }
                if (found < 0) {
                    var pre = fp.slice(0, 40);
                    for (var k2 = j; k2 < blocks.length; k2++) { if (blocks[k2].fp.slice(0, 40) === pre) { found = k2; break; } }
                }
                if (found >= 0) { out.push({ t: t, el: blocks[found].el }); j = found + 1; }
            }
            return out;
        }

        var rawMarks = null;
        fetch('/audio-sync/' + slug + '.json').then(function (r) { return r.ok ? r.json() : null; }).then(function (d) {
            if (dead || !d || !d.marks) return;
            rawMarks = d.marks;
            marks = bind(rawMarks);
            loop();
        }).catch(function () {});

        function indexAt(t) {
            var lo = 0, hi = marks.length - 1, ans = -1;
            while (lo <= hi) { var mid = (lo + hi) >> 1; if (marks[mid].t <= t + 0.05) { ans = mid; lo = mid + 1; } else hi = mid - 1; }
            return ans;
        }

        function setActive(i) {
            if (i === current) return;
            if (current >= 0 && marks[current]) marks[current].el.classList.remove('narr-active');
            current = i;
            if (i >= 0 && marks[i]) {
                marks[i].el.classList.add('narr-active');
                if (follow && reduceMotion) jumpTo(i, 0);
            }
        }

        function targetFor(i, frac) {
            var el = marks[i].el, sc = scrollerOf(el);
            var isDoc = sc === document.scrollingElement || sc === document.documentElement;
            var view = isDoc ? window.innerHeight : sc.clientHeight;
            var scTop = isDoc ? 0 : sc.getBoundingClientRect().top;
            var r = el.getBoundingClientRect();
            var line = r.top - scTop + sc.scrollTop + Math.min(r.height, view * 0.8) * frac;
            if (r.height < view * 0.5) line = r.top - scTop + sc.scrollTop + r.height / 2;
            var max = sc.scrollHeight - view;
            return { sc: sc, top: Math.max(0, Math.min(max, line - view * READ_LINE)), view: view };
        }

        function jumpTo(i, frac) {
            var g = targetFor(i, frac);
            setTop(g.sc, g.top);
        }

        function loop() {
            cancelAnimationFrame(raf);
            raf = requestAnimationFrame(step);
        }

        function step() {
            if (dead) return;
            if (!root.isConnected) { destroy(); return; }
            if (marks.length) {
                // The page may re-render (e.g. quiz or code blocks enhanced late): re-bind if blocks changed.
                if (rawMarks && (!marks[0].el.isConnected)) { marks = bind(rawMarks); current = -1; }
                var t = audio.currentTime, i = indexAt(t);
                setActive(i);
                var playing = !audio.paused && !audio.ended;
                pill.classList.toggle('show', !follow && playing && i >= 0);
                if (follow && i >= 0 && !reduceMotion && (playing || audio.seeking)) {
                    var next = marks[i + 1] ? marks[i + 1].t : (isFinite(audio.duration) ? audio.duration : t + 5);
                    var frac = Math.max(0, Math.min(1, (t - marks[i].t) / Math.max(0.5, next - marks[i].t)));
                    var g = targetFor(i, frac);
                    var diff = g.top - g.sc.scrollTop;
                    if (Math.abs(diff) > g.view * 1.5) setTop(g.sc, g.top - Math.sign(diff) * g.view * 0.5);
                    else if (Math.abs(diff) > 0.5) setTop(g.sc, g.sc.scrollTop + diff * 0.08);
                }
            }
            raf = requestAnimationFrame(step);
        }

        function userScrolled(e) {
            if (e && e.type === 'keydown') {
                var k = e.key;
                if (['ArrowUp', 'ArrowDown', 'PageUp', 'PageDown', 'Home', 'End', ' '].indexOf(k) < 0) return;
                var tg = e.target;
                if (tg && (tg.isContentEditable || /^(INPUT|TEXTAREA|SELECT|BUTTON)$/.test(tg.tagName))) return;
            }
            if (!audio.paused) follow = false;
        }
        var opts2 = { passive: true, capture: true };
        window.addEventListener('wheel', userScrolled, opts2);
        window.addEventListener('touchmove', userScrolled, opts2);
        window.addEventListener('keydown', userScrolled, true);
        function onSeeked() { if (follow && current >= 0) { /* glide handles it */ } }
        audio.addEventListener('seeked', onSeeked);
        function onPlay() { loop(); }
        audio.addEventListener('play', onPlay);

        pill.addEventListener('click', function () {
            follow = true;
            pill.classList.remove('show');
            var i = indexAt(audio.currentTime);
            if (i >= 0) {
                var g = targetFor(i, 0);
                try { g.sc.scrollTo({ top: g.top, behavior: reduceMotion ? 'auto' : 'smooth' }); } catch (e) { g.sc.scrollTop = g.top; }
            }
        });

        function destroy() {
            if (dead) return;
            dead = true;
            cancelAnimationFrame(raf);
            if (current >= 0 && marks[current]) marks[current].el.classList.remove('narr-active');
            window.removeEventListener('wheel', userScrolled, opts2);
            window.removeEventListener('touchmove', userScrolled, opts2);
            window.removeEventListener('keydown', userScrolled, true);
            audio.removeEventListener('seeked', onSeeked);
            audio.removeEventListener('play', onPlay);
            if (pill.parentNode) pill.parentNode.removeChild(pill);
        }

        return {
            destroy: destroy,
            follow: function (on) { follow = on !== false; },
            ready: function () { return marks.length > 0; }
        };
    }

    // Keep a player on screen: float it at the bottom when its own spot scrolls away.
    function dock(player, slot, isActive) {
        if (!('IntersectionObserver' in window)) return { destroy: function () {} };
        var docked = false;
        var lift = 0;
        function avoidBanner() {
            // Sit above the cookie banner while it's showing, instead of covering it.
            var b = document.querySelector('.dme-consent');
            var h = 0;
            if (b && getComputedStyle(b).display !== 'none' && getComputedStyle(b).visibility !== 'hidden') {
                var r = b.getBoundingClientRect();
                if (r.height && r.bottom > window.innerHeight - 40) h = Math.round(window.innerHeight - r.top + 10);
            }
            if (h !== lift) {
                lift = h;
                if (h) player.style.setProperty('bottom', h + 'px', 'important'); else player.style.removeProperty('bottom');
                document.documentElement.style.setProperty('--narr-lift', h + 'px');
            }
        }
        var bannerTimer = 0;
        function set(on) {
            if (on === docked) return;
            docked = on;
            if (on) {
                slot.style.minHeight = slot.offsetHeight + 'px'; player.classList.add('narr-docked');
                avoidBanner(); bannerTimer = setInterval(avoidBanner, 1000);
            } else {
                player.classList.remove('narr-docked'); slot.style.minHeight = '';
                clearInterval(bannerTimer); player.style.removeProperty('bottom'); lift = 0;
                document.documentElement.style.setProperty('--narr-lift', '0px');
            }
        }
        var io = new IntersectionObserver(function (entries) {
            var e = entries[entries.length - 1];
            set(!e.isIntersecting && (!isActive || isActive()));
        }, { threshold: 0 });
        io.observe(slot);
        return {
            refresh: function () { if (isActive && !isActive()) set(false); },
            destroy: function () { io.disconnect(); set(false); }
        };
    }

    window.NarrationSync = { attach: attach, dock: dock, fingerprint: fingerprint };
})();
