/* The footer drawing's entrance: a jointed cat walks in from the right, turns round, sits and curls up into
   the sleeping pose. Also starts the signature and pauses everything while out of view. Turbo swaps the footer on
   navigation, so each new one is picked up here; the entrance only plays once per visit. */
(function () {
    var STRIDE = 14, STANCE = 0.6, SPEED = 55, START = 2200, SETTLE = 4300;
    var still = window.matchMedia('(prefers-reduced-motion: reduce)');
    var drawn = false, current = null, visible = false, frame = 0;

    /* Poses, in the drawing's own units (ground is y = 70). body: start point then four curves;
       tail: start point then two curves; head: centre x, y and size. */
    var STAND = { body: [422,50, 426,38,446,40,458,40, 472,38,482,46,478,55, 474,64,458,61,446,61, 432,62,418,61,422,50],
                  tail: [476,48, 492,46,488,34,492,28, 495,22,501,23,499,29], head: [418,42,0.4] };
    var TURN  = { body: [424,52, 424,38,440,36,450,36, 466,36,478,44,478,54, 478,64,464,64,450,64, 436,64,424,62,424,52],
                  tail: [462,56, 470,40,458,22,448,26, 440,30,442,38,448,36], head: [446,38,0.45] };
    var SIT   = { body: [432,56, 430,44,440,36,452,38, 464,42,474,52,474,62, 474,70,464,70,452,70, 438,70,430,68,432,56],
                  tail: [434,66, 424,70,416,68,416,62, 416,56,422,56,424,60], head: [454,33,0.5] };
    var LIE   = { body: [403,69, 388,62,394,36,416,30, 436,22,460,32,466,50, 474,68,458,70,440,70, 424,70,410,70,403,69],
                  tail: [399,63, 406,72,427,70,445,68, 456,66,472,70,461,70], head: [477,47,0.6] };
    var KEYS = [[0, STAND], [350, STAND], [1150, TURN], [1900, SIT], [2700, SIT], [3900, LIE], [SETTLE, LIE]];

    function clamp(v) { return v < 0 ? 0 : v > 1 ? 1 : v; }
    function ease(v) { v = clamp(v); return v * v * (3 - 2 * v); }
    function mix(a, b, k) { return a.map(function (v, i) { return v + (b[i] - v) * k; }); }
    function poseAt(ms) {
        var i = 1;
        while (i < KEYS.length - 1 && ms > KEYS[i][0]) i++;
        var a = KEYS[i - 1], b = KEYS[i], k = ease((ms - a[0]) / (b[0] - a[0]));
        return { body: mix(a[1].body, b[1].body, k), tail: mix(a[1].tail, b[1].tail, k), head: mix(a[1].head, b[1].head, k) };
    }
    function path(p) { return 'M' + p[0] + ' ' + p[1] + 'C' + p.slice(2).join(' '); }

    /* One leg. While a foot is down it moves back exactly as fast as the cat moves forward, so it never slides. */
    function leg(el, hipX, phase, walking, tuck) {
        var p = ((phase % 1) + 1) % 1, x, lift = 0;
        if (p < STANCE) x = -STRIDE / 2 + STRIDE * p / STANCE;
        else {
            var s = (p - STANCE) / (1 - STANCE);
            x = STRIDE / 2 - STRIDE * ease(s);
            lift = Math.sin(Math.PI * s) * 4.5;
        }
        var fx = hipX + x * walking, fy = 70 - lift * walking;
        var hy = 56 + tuck * 14;
        el.setAttribute('d', 'M' + hipX + ' ' + hy + 'Q' + ((hipX + fx) / 2 - 2.5) + ' ' + ((hy + fy) / 2) + ' ' + fx + ' ' + fy + 'h-3.5');
        el.style.opacity = 1 - clamp(tuck * 1.6 - 0.6);
    }

    function enter(art) {
        var rig = art.querySelector('.mark-rig');
        var parts = function (s) { return art.querySelector(s); };
        var body = parts('.rig-body'), tail = parts('.rig-tail'), head = parts('.rig-head'), stripes = parts('.rig-stripes');
        var open = parts('.rig-open'), shut = parts('.rig-shut'), legs = art.querySelectorAll('.rig-leg');
        var cat = parts('.mark-cat'), cut = parts('.mark-cut');
        var box = art.getBoundingClientRect(), scale = box.width / 600 || 1;
        /* start just past the right edge of the screen; very wide screens walk a little faster */
        var far = Math.max(120, (document.documentElement.clientWidth - box.left) / scale - 385);
        var walk = Math.min(8000, far / SPEED * 1000);
        var clock = 0, last = null;

        function draw(t) {
            var u = clamp(t / walk);
            /* steady pace, then an even slow-down over the last fifth */
            var done = u < 0.8 ? u / 0.9 : 1 - (1 - u) * (1 - u) / (0.2 * 1.8);
            var x = far * (1 - done), after = t - walk;
            var pose = poseAt(Math.max(0, after));
            var walking = 1 - ease(after / 350), tuck = ease((after - 500) / 1300);
            var phase = far * done / (STRIDE / STANCE);
            var bob = Math.sin(phase * Math.PI * 4) * 0.8 * walking;

            rig.setAttribute('transform', 'translate(' + x + ' 0)');
            body.setAttribute('d', path(pose.body) + 'Z');
            tail.setAttribute('d', path(pose.tail));
            body.setAttribute('transform', 'translate(0 ' + bob + ')');
            tail.setAttribute('transform', 'translate(0 ' + bob + ') rotate(' + Math.sin(t / 260) * 5 * walking + ' 476 48)');
            var h = pose.head;
            head.setAttribute('transform', 'translate(' + h[0] + ' ' + (h[1] + bob) + ') scale(' + h[2] + ') translate(-155 -62)');
            [427, 437, 462, 472].forEach(function (hip, i) {
                leg(legs[i], hip + (450 - hip) * tuck * 0.5, phase + [0, 0.5, 0.75, 0.25][i], walking, tuck);
            });
            stripes.style.opacity = 1 - ease(after / 700);
            var sleepy = ease((after - 2400) / 500);
            open.style.opacity = 1 - sleepy;
            shut.style.opacity = sleepy;
            /* the last pose lies on top of the finished drawing, so the two can trade places */
            var swap = ease((after - 3900) / (SETTLE - 3900));
            rig.style.opacity = t < 0 ? 0 : 1 - swap;
            cat.style.opacity = cut.style.opacity = swap;
        }

        function finish() {
            art.setAttribute('data-mark', 'idle');
            rig.style.opacity = 0;
            cat.style.opacity = cut.style.opacity = '';
        }

        draw(-1);
        function tick(now) {
            if (art !== current) return;
            if (still.matches) return finish();
            /* time only passes while the footer can be seen */
            if (visible && last !== null) clock += Math.min(50, now - last);
            last = now;
            draw(clock - START);
            if (clock - START >= walk + SETTLE) return finish();
            frame = requestAnimationFrame(tick);
        }
        frame = requestAnimationFrame(tick);
    }

    function show(art) {
        var first = !drawn;
        drawn = true;
        if (!first || still.matches) return art.setAttribute('data-mark', 'idle');
        art.setAttribute('data-mark', 'draw');
        enter(art);
    }

    var seen = 'IntersectionObserver' in window && new IntersectionObserver(function (entries) {
        entries.forEach(function (en) {
            if (en.target !== current) return;
            visible = en.isIntersecting;
            if (visible && !current.hasAttribute('data-mark')) show(current);
            current.toggleAttribute('data-offscreen', !visible);
        });
    });
    function watch() {
        var art = document.querySelector('.site-footer__art');
        if (art === current) return;
        cancelAnimationFrame(frame);
        current = art;
        if (!art) return;
        if (!seen) return art.setAttribute('data-mark', 'idle');
        seen.disconnect();
        if (drawn) art.setAttribute('data-mark', 'idle');
        seen.observe(art);
    }
    new MutationObserver(watch).observe(document.documentElement, { childList: true, subtree: true });
    watch();
})();
