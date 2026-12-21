/* Open inbox conversations on their newest message.
 *
 * The message panel's #inbox-conversation-scroll is the scrollport for the
 * thread. Whenever htmx swaps the panel (opening a message, changing status,
 * saving a draft) or appends a sent reply to it, scroll it to the bottom.
 * Media that finishes loading afterwards grows the thread, so keep it pinned
 * to the bottom until the person scrolls it themselves.
 *
 * It also reveals the hint under an attachment whose media failed to load.
 */
(function () {
    'use strict';

    var SCROLLER = 'inbox-conversation-scroll';

    function pin(scroller) {
        if (!scroller) return;
        scroller.dataset.pinned = '1';
        scroller.scrollTop = scroller.scrollHeight;
    }

    function pinCurrent() {
        pin(document.getElementById(SCROLLER));
    }

    document.addEventListener('htmx:afterSettle', function (evt) {
        var target = evt.detail && evt.detail.target;
        if (!target || typeof target.closest !== 'function') return;
        if (target.closest('#inbox-detail-panel') || target.querySelector('#' + SCROLLER)) {
            pinCurrent();
        }
    });

    /* load does not bubble; listen in the capture phase for thread media. */
    document.addEventListener('load', function (evt) {
        var el = evt.target;
        if (!el || typeof el.closest !== 'function') return;
        var scroller = el.closest('#' + SCROLLER);
        if (scroller && scroller.dataset.pinned) scroller.scrollTop = scroller.scrollHeight;
    }, true);

    /* Attachment media from the platform CDN expires. Show the "open it in
     * the app" hint only for media that failed to load. error does not bubble
     * either, and the CSP blocks inline onerror handlers. */
    function revealHint(media) {
        var box = media.closest('[data-inbox-attachment]');
        var hint = box && box.querySelector('[data-attachment-hint]');
        if (!hint || !hint.hidden) return;
        hint.hidden = false;
        var scroller = media.closest('#' + SCROLLER);
        if (scroller && scroller.dataset.pinned) scroller.scrollTop = scroller.scrollHeight;
    }

    document.addEventListener('error', function (evt) {
        var el = evt.target;
        if (!el || typeof el.matches !== 'function' || !el.matches('img, video, audio')) return;
        revealHint(el);
    }, true);

    /* Media that failed before this script ran (full page load) fired its
     * error event unheard; find those by their state instead. */
    function revealFailedHints(root) {
        var media = (root || document).querySelectorAll('[data-inbox-attachment] img, [data-inbox-attachment] video, [data-inbox-attachment] audio');
        for (var i = 0; i < media.length; i++) {
            var el = media[i];
            var failed = el.tagName === 'IMG' ? el.complete && el.naturalWidth === 0 : el.error !== null;
            if (failed) revealHint(el);
        }
    }

    function release(evt) {
        var el = evt.target;
        if (!el || typeof el.closest !== 'function') return;
        var scroller = el.closest('#' + SCROLLER);
        if (scroller) delete scroller.dataset.pinned;
    }
    ['wheel', 'touchmove', 'keydown', 'mousedown'].forEach(function (type) {
        document.addEventListener(type, release, { passive: true, capture: true });
    });

    function init() {
        revealFailedHints();
        pinCurrent();
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', init);
    } else {
        init();
    }
})();
