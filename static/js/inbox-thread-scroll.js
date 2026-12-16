/* Open inbox conversations on their newest message.
 *
 * The message panel's #inbox-conversation-scroll is the scrollport for the
 * thread. Whenever htmx swaps the panel (opening a message, changing status,
 * saving a draft) or appends a sent reply to it, scroll it to the bottom.
 * Media that finishes loading afterwards grows the thread, so keep it pinned
 * to the bottom until the person scrolls it themselves.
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

    function release(evt) {
        var el = evt.target;
        if (!el || typeof el.closest !== 'function') return;
        var scroller = el.closest('#' + SCROLLER);
        if (scroller) delete scroller.dataset.pinned;
    }
    ['wheel', 'touchmove', 'keydown', 'mousedown'].forEach(function (type) {
        document.addEventListener(type, release, { passive: true, capture: true });
    });

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', pinCurrent);
    } else {
        pinCurrent();
    }
})();
