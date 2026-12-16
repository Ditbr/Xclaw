(() => {
    if (window !== window.top || typeof window.xclawExport !== 'object' || window.__xclawDownloadJson) return;
    const limit = 8 * 1024 * 1024;
    let transferring = false;

    window.__xclawDownloadJson = async url => {
        if (transferring || !url.startsWith('blob:' + location.origin + '/')) return;
        transferring = true;
        try {
            const response = await fetch(url);
            const blob = await response.blob();
            if (blob.type.split(';')[0] !== 'application/json' || blob.size > limit) {
                window.xclawExport.postMessage('invalid');
                return;
            }
            const text = await blob.text();
            window.xclawExport.postMessage('begin');
            for (let offset = 0; offset < text.length; offset += 65536) {
                window.xclawExport.postMessage('+' + text.slice(offset, offset + 65536));
            }
            window.xclawExport.postMessage('finish');
        } catch {
            window.xclawExport.postMessage('invalid');
        } finally {
            transferring = false;
        }
    };

    document.addEventListener('click', event => {
        const link = event.target instanceof Element ? event.target.closest('a[download]') : null;
        if (!link || !link.href.startsWith('blob:' + location.origin + '/') ||
            !link.download.toLowerCase().endsWith('.json')) return;
        event.preventDefault();
        window.__xclawDownloadJson(link.href);
    }, true);
})();
