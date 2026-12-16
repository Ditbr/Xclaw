(() => {
    'use strict';

    const STYLE_ID = 'xclaw-napcat-mobile-style';
    const ROOT_FLAG = 'data-xclaw-napcat-mobile';
    const QR_CLASS = 'xclaw-qr-target';
    const SCROLL_CLASS = 'xclaw-scroll-x';
    const WRAP_CLASS = 'xclaw-wrap-row';
    const NARROW_MAX = 640;
    const VIEWPORT = 'width=device-width, initial-scale=1.0, maximum-scale=3.0, user-scalable=yes, viewport-fit=cover';
    const SVG_NS = 'http://www.w3.org/2000/svg';
    const QR_HINT = /qr|二维码|扫码|scan/i;
    const AVATAR_HINT = /avatar|头像/i;
    const HINT_ATTRS = ['id', 'class', 'alt', 'title', 'aria-label', 'data-testid', 'name'];
    const MIN_QR_EDGE = 100;
    const MARK_MIN_EDGE = 120;
    const MARK_MAX_EDGE = 420;
    const RATIO_MIN = 0.85;
    const RATIO_MAX = 1.15;
    const OUT_SIZE = 640;
    const QUIET_ZONE = 48;
    const SCROLL_SELECTOR = 'table, pre, [class*="logs"], [class*="log-"], [class*="console"], [class*="terminal"], [class*="code"]';
    const FLEX_BAR_SELECTOR = '[class*="flex-row"], header, .flex.items-center.gap-2, .flex.gap-3, .flex.justify-start, [class*="ml-auto"][class*="flex"]';
    const CODE_BLOCK_SELECTOR = 'table, pre, code, [class*="terminal"], [class*="console"]';
    const PROTECTED_SELECTOR = '[role="tablist"], [role="dialog"], [aria-modal="true"], [data-slot="backdrop"], [data-slot="wrapper"]';

    const CSS = `
html, body, #root {
    max-width: 100vw !important;
    overflow-x: clip !important;
}

body {
    padding-bottom: calc(16px + env(safe-area-inset-bottom, 0px));
}

img, svg, canvas, video {
    max-width: 100%;
}

pre, .${SCROLL_CLASS} {
    max-width: 100%;
    overflow-x: auto;
    -webkit-overflow-scrolling: touch;
    overscroll-behavior-x: contain;
}

.${QR_CLASS} {
    display: block;
    margin-left: auto;
    margin-right: auto;
    padding: 12px;
    box-sizing: border-box;
    background: #FFFFFF !important;
    border-radius: 14px;
    box-shadow: 0 2px 12px rgba(15, 23, 42, .08);
    max-width: min(260px, calc(100vw - 64px)) !important;
    height: auto !important;
}

@media (max-width: 640px) {
    [role="dialog"], section[role="dialog"], .max-w-md, .max-w-lg, form {
        max-width: calc(100vw - 24px) !important;
        margin-left: auto;
        margin-right: auto;
        box-sizing: border-box;
    }

    [role="dialog"], section[role="dialog"], .max-w-md, .max-w-lg {
        border-radius: 16px;
        padding-left: 16px;
        padding-right: 16px;
    }

    input, textarea, select {
        font-size: 16px !important;
    }

    input:not([type="checkbox"]):not([type="radio"]):not([type="range"]):not([type="color"]):not([type="file"]),
    button,
    [role="button"] {
        min-height: 44px;
    }

    :is([class*="flex-row"], header, .flex.items-center.gap-2, .flex.gap-3, .flex.justify-start, .${WRAP_CLASS}):not([role="tablist"]):not([role="tablist"] *) {
        flex-wrap: wrap !important;
        max-width: 100% !important;
        min-width: 0 !important;
        box-sizing: border-box;
    }

    :is([class*="ml-auto"][class*="flex"], .ml-auto.flex):not([role="tablist"]):not([role="tablist"] *) {
        margin-left: 0 !important;
        width: 100% !important;
        flex-wrap: wrap !important;
        justify-content: flex-start !important;
        box-sizing: border-box;
    }

    :is([class*="ml-auto"][class*="flex"], .ml-auto.flex) > * {
        max-width: 100% !important;
        box-sizing: border-box;
    }

    [data-slot="base"],
    [data-slot="mainWrapper"],
    [data-slot="trigger"],
    [data-slot="innerWrapper"],
    [data-slot="value"] {
        min-width: 0 !important;
        max-width: 100% !important;
        box-sizing: border-box;
    }

    [data-slot="value"] {
        overflow-x: auto;
        -webkit-overflow-scrolling: touch;
    }

    [data-slot="value"] > .flex,
    [data-slot="value"] > div {
        flex-wrap: wrap !important;
        max-width: 100% !important;
        min-width: 0 !important;
    }

    :is([class*="w-["], [class*="min-w-["], [class*="max-w-"]):not(svg):not(img):not(canvas):not(video):not([data-slot="avatar"]):not([role="dialog"]):not(.max-w-md):not(.max-w-lg):not(.${QR_CLASS}) {
        max-width: 100% !important;
        box-sizing: border-box;
    }

    [class*="min-w-["]:not(svg):not(img):not(canvas):not(video):not([data-slot="avatar"]):not(.${QR_CLASS}) {
        min-width: 0 !important;
    }

    [role="tabpanel"], [class*="shadow-"], main, section {
        max-width: 100% !important;
        min-width: 0 !important;
        box-sizing: border-box;
    }

    .xterm, .xterm-viewport, .xterm-screen, .xterm-rows, .xterm-helper-textarea {
        max-width: 100% !important;
        box-sizing: border-box;
    }

    .xterm-viewport {
        overflow-x: hidden !important;
        overflow-y: auto !important;
    }

    [class*="logs"], [class*="log-"], [class*="console"], [class*="terminal"] {
        max-width: 100% !important;
        min-width: 0 !important;
        overflow-x: hidden;
    }

    .${SCROLL_CLASS} {
        max-width: 100% !important;
        overflow-x: auto !important;
    }
}
`;

    const hintText = element => {
        if (!element || typeof element.getAttribute !== 'function') return '';
        let text = '';
        for (let i = 0; i < HINT_ATTRS.length; i++) {
            const value = element.getAttribute(HINT_ATTRS[i]);
            if (value) text += ' ' + value;
        }
        return text;
    };

    const hasQrHint = element => {
        if (QR_HINT.test(hintText(element))) return true;
        let parent = element.parentElement;
        for (let depth = 0; parent && depth < 3; depth++, parent = parent.parentElement) {
            if (QR_HINT.test(hintText(parent))) return true;
            const text = (parent.textContent || '').trim();
            if (text.length > 0 && text.length <= 120 && QR_HINT.test(text)) return true;
        }
        return false;
    };

    const looksLikeAvatar = element => {
        let node = element;
        for (let depth = 0; node && depth < 4; depth++, node = node.parentElement) {
            if (AVATAR_HINT.test(hintText(node))) return true;
        }
        return false;
    };

    const boxOf = element => {
        const width = element.offsetWidth || 0;
        const height = element.offsetHeight || 0;
        if (width > 0 && height > 0) return { width: width, height: height };
        const rect = element.getBoundingClientRect();
        return { width: rect.width, height: rect.height };
    };

    const isNearSquare = (width, height) => {
        if (width < MIN_QR_EDGE || height < MIN_QR_EDGE) return false;
        const ratio = width / height;
        return ratio >= RATIO_MIN && ratio <= RATIO_MAX;
    };

    const isVisibleSquare = element => {
        if (!element || !element.isConnected) return false;
        const box = boxOf(element);
        if (!isNearSquare(box.width, box.height)) return false;
        const style = window.getComputedStyle(element);
        if (style.display === 'none' || style.visibility === 'hidden') return false;
        return parseFloat(style.opacity) !== 0;
    };

    const isMarkableQr = element => {
        const box = boxOf(element);
        return box.width >= MARK_MIN_EDGE && box.width <= MARK_MAX_EDGE &&
            box.height >= MARK_MIN_EDGE && box.height <= MARK_MAX_EDGE;
    };

    const ensureViewport = () => {
        let meta = document.querySelector('meta[name="viewport"]');
        if (!meta) {
            meta = document.createElement('meta');
            meta.setAttribute('name', 'viewport');
            (document.head || document.documentElement).appendChild(meta);
        }
        if (meta.getAttribute('content') !== VIEWPORT) meta.setAttribute('content', VIEWPORT);
    };

    const ensureStyle = () => {
        let style = document.getElementById(STYLE_ID);
        if (!style) {
            style = document.createElement('style');
            style.id = STYLE_ID;
            (document.head || document.documentElement).appendChild(style);
        }
        if (style.textContent !== CSS) style.textContent = CSS;
    };

    const markQrTargets = () => {
        const nodes = document.querySelectorAll('img[src^="data:image"], canvas');
        for (let i = 0; i < nodes.length; i++) {
            const node = nodes[i];
            if (node.classList.contains(QR_CLASS)) continue;
            if (looksLikeAvatar(node) || !isVisibleSquare(node) || !isMarkableQr(node)) continue;
            node.classList.add(QR_CLASS);
        }
    };

    const markScrollables = () => {
        const nodes = document.querySelectorAll(SCROLL_SELECTOR);
        for (let i = 0; i < nodes.length; i++) {
            const node = nodes[i];
            if (node.classList.contains(SCROLL_CLASS)) continue;
            if (node.scrollWidth > node.clientWidth + 1) node.classList.add(SCROLL_CLASS);
        }
    };

    const isProtected = node => {
        if (typeof node.closest !== 'function') return false;
        return node.closest(PROTECTED_SELECTOR) !== null;
    };

    const isRowFlex = node => {
        const style = window.getComputedStyle(node);
        if (!style) return false;
        if (style.display !== 'flex' && style.display !== 'inline-flex') return false;
        return style.flexDirection.indexOf('row') === 0;
    };

    const markOverflowContainers = () => {
        const viewport = window.innerWidth || document.documentElement.clientWidth || 0;
        if (!viewport || viewport > NARROW_MAX) return;
        const nodes = document.querySelectorAll(FLEX_BAR_SELECTOR + ', ' + CODE_BLOCK_SELECTOR);
        for (let i = 0; i < nodes.length; i++) {
            const node = nodes[i];
            if (!node.isConnected || isProtected(node)) continue;
            const parent = node.parentElement;
            if (parent && (parent.classList.contains(WRAP_CLASS) || parent.classList.contains(SCROLL_CLASS))) continue;
            const rect = node.getBoundingClientRect();
            if (rect.width <= 0 || rect.height <= 0) continue;
            const overflowing = rect.width > viewport + 1 || rect.right > viewport + 1 || node.scrollWidth > node.clientWidth + 1;
            if (!overflowing) continue;
            const target = isRowFlex(node) ? WRAP_CLASS : SCROLL_CLASS;
            if (!node.classList.contains(target)) node.classList.add(target);
        }
    };

    const refresh = () => {
        ensureViewport();
        ensureStyle();
        markQrTargets();
        markScrollables();
        markOverflowContainers();
    };

    const bindOnce = () => {
        const root = document.documentElement;
        if (!root || root.getAttribute(ROOT_FLAG) === '1') return;
        root.setAttribute(ROOT_FLAG, '1');
        let timer = 0;
        const schedule = () => {
            if (timer) return;
            timer = window.setTimeout(() => {
                timer = 0;
                refresh();
            }, 120);
        };
        if (typeof MutationObserver === 'function') {
            new MutationObserver(schedule).observe(root, {
                childList: true,
                subtree: true,
                attributes: true,
                attributeFilter: ['src']
            });
        }
        window.addEventListener('resize', schedule, { passive: true });
    };

    const paintQr = source => {
        const canvas = document.createElement('canvas');
        canvas.width = OUT_SIZE;
        canvas.height = OUT_SIZE;
        const context = canvas.getContext('2d');
        if (!context) return null;
        context.fillStyle = '#FFFFFF';
        context.fillRect(0, 0, OUT_SIZE, OUT_SIZE);
        context.imageSmoothingEnabled = false;
        const side = OUT_SIZE - QUIET_ZONE * 2;
        context.drawImage(source, QUIET_ZONE, QUIET_ZONE, side, side);
        return canvas.toDataURL('image/png');
    };

    const toBase64 = text => {
        const bytes = new TextEncoder().encode(text);
        let binary = '';
        for (let i = 0; i < bytes.length; i++) binary += String.fromCharCode(bytes[i]);
        return window.btoa(binary);
    };

    const readImage = image => {
        const src = image.currentSrc || image.getAttribute('src') || '';
        if (image.complete && image.naturalWidth > 0) {
            try {
                const png = paintQr(image);
                if (png) return png;
            } catch (error) {
                // tainted canvas: fall back to the original data URL below
            }
        }
        return src.startsWith('data:image/') ? src : null;
    };

    const readCanvas = canvas => {
        try {
            return paintQr(canvas);
        } catch (error) {
            return null;
        }
    };

    const readSvg = svg => {
        try {
            const clone = svg.cloneNode(true);
            const box = boxOf(svg);
            const width = Math.round(box.width) || OUT_SIZE;
            const height = Math.round(box.height) || OUT_SIZE;
            clone.setAttribute('xmlns', SVG_NS);
            clone.setAttribute('width', String(width));
            clone.setAttribute('height', String(height));
            if (!clone.getAttribute('viewBox')) clone.setAttribute('viewBox', '0 0 ' + width + ' ' + height);
            const background = document.createElementNS(SVG_NS, 'rect');
            background.setAttribute('x', '0');
            background.setAttribute('y', '0');
            background.setAttribute('width', '100%');
            background.setAttribute('height', '100%');
            background.setAttribute('fill', '#FFFFFF');
            clone.insertBefore(background, clone.firstChild);
            return 'data:image/svg+xml;base64,' + toBase64(new XMLSerializer().serializeToString(clone));
        } catch (error) {
            return null;
        }
    };

    const qrImageCandidates = () => {
        const nodes = document.querySelectorAll('img');
        const scored = [];
        for (let i = 0; i < nodes.length; i++) {
            const node = nodes[i];
            if (looksLikeAvatar(node) || !isVisibleSquare(node)) continue;
            const src = node.currentSrc || node.getAttribute('src') || '';
            if (!src.startsWith('data:image/') && !hasQrHint(node)) continue;
            const score = node.classList.contains(QR_CLASS) ? 3 : (hasQrHint(node) ? 2 : 1);
            scored.push({ node: node, score: score });
        }
        scored.sort((a, b) => b.score - a.score);
        return scored.map(item => item.node);
    };

    const visibleSquares = selector => {
        const nodes = document.querySelectorAll(selector);
        const list = [];
        for (let i = 0; i < nodes.length; i++) {
            const node = nodes[i];
            if (!looksLikeAvatar(node) && isVisibleSquare(node)) list.push(node);
        }
        return list;
    };

    window.__xclawNapCatExtractQR = () => {
        try {
            const images = qrImageCandidates();
            for (let i = 0; i < images.length; i++) {
                const result = readImage(images[i]);
                if (result) return result;
            }
            const canvases = visibleSquares('canvas');
            for (let i = 0; i < canvases.length; i++) {
                const result = readCanvas(canvases[i]);
                if (result) return result;
            }
            const svgs = visibleSquares('svg');
            for (let i = 0; i < svgs.length; i++) {
                const result = readSvg(svgs[i]);
                if (result) return result;
            }
            return null;
        } catch (error) {
            return null;
        }
    };

    const isVisibleInput = input => {
        if (!input.isConnected || input.disabled) return false;
        if (input.offsetWidth <= 0 || input.offsetHeight <= 0) return false;
        const style = window.getComputedStyle(input);
        if (style.display === 'none' || style.visibility === 'hidden') return false;
        return parseFloat(style.opacity) !== 0;
    };

    const tokenScore = input => {
        const type = (input.getAttribute('type') || '').toLowerCase();
        if (type === 'password') return 5;
        if (/token/i.test(input.getAttribute('name') || '')) return 4;
        const placeholder = input.getAttribute('placeholder') || '';
        if (/token/i.test(placeholder)) return 3;
        if (/密钥|密码/.test(placeholder)) return 2;
        return 0;
    };

    const findTokenInput = () => {
        const inputs = document.querySelectorAll('input');
        const plain = [];
        let best = null;
        let bestScore = 0;
        for (let i = 0; i < inputs.length; i++) {
            const input = inputs[i];
            if (!isVisibleInput(input)) continue;
            const type = (input.getAttribute('type') || 'text').toLowerCase();
            if (type === 'text' || type === 'password') plain.push(input);
            const score = tokenScore(input);
            if (score > bestScore) {
                best = input;
                bestScore = score;
            }
        }
        if (best) return best;
        return plain.length === 1 ? plain[0] : null;
    };

    window.__xclawNapCatFillToken = token => {
        try {
            const input = findTokenInput();
            if (!input) return 'not_found';
            const value = token == null ? '' : String(token);
            const descriptor = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value');
            if (descriptor && typeof descriptor.set === 'function') descriptor.set.call(input, value);
            else input.value = value;
            input.focus();
            input.dispatchEvent(new Event('input', { bubbles: true }));
            input.dispatchEvent(new Event('change', { bubbles: true }));
            return 'filled';
        } catch (error) {
            return 'not_found';
        }
    };

    refresh();
    bindOnce();
})();
