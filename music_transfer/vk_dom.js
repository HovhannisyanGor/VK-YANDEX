(config) => {
    const rowSelector = '[data-audio-id][data-testentitytag="audio"], .audio_row';
    const rowsIn = (node) => Array.from(node.querySelectorAll(rowSelector))
        .filter(row => row.getClientRects().length && !row.parentElement.closest(rowSelector));

    const text = (node) => (node?.innerText || node?.textContent || '').replace(/\s+/g, ' ').trim();

    function collectionSection() {
        const sections = Array.from(document.querySelectorAll('section')).filter(section => {
            if (rowsIn(section).length < 2) return false;
            return Array.from(section.querySelectorAll('h1,h2,h3,h4,[role="heading"],span'))
                .some(heading => heading.getClientRects().length && !heading.closest(rowSelector)
                    && /^(?:Треки|Мои треки|Мои аудиозаписи)(?:\s+[\d ]+)?$/i.test(text(heading)));
        });
        return sections.length === 1 ? sections[0] : null;
    }

    function groupOf(row) {
        const recognized = row.closest('.audio_page__audio_rows, .audio_page__audios_list, [role="list"], [role="listbox"]');
        if (recognized && rowsIn(recognized).length >= 2) return recognized;
        // Look for siblings of rendered rows without spanning separate sections of the page.
        let group = row.parentElement;
        for (let depth = 0; group && depth < 6; depth++, group = group.parentElement) {
            if (group.matches('body, main, [role="main"]')) break;
            if (rowsIn(group).length >= 2) return group;
        }
        return row.parentElement;
    }

    function scrollBox(root) {
        for (let node = root; node && node !== document.body; node = node.parentElement) {
            const overflow = getComputedStyle(node).overflowY;
            if (['auto', 'scroll', 'overlay'].includes(overflow) && node.clientHeight > 40 && node.scrollHeight > node.clientHeight + 4) return node;
        }
        return document.scrollingElement;
    }

    function startScroll(root) {
        const box = scrollBox(root);
        box.style.setProperty("overflow-anchor", "none", "important");
        box.style.setProperty("scroll-behavior", "auto", "important");
        box.scrollTop = 0;
        return box;
    }

    if (config.action === "find_collection") return Boolean(collectionSection());

    if (config.action === "choose") {
        const rows = rowsIn(document);
        const groups = [...new Set(rows.map(groupOf))].filter(node => rowsIn(node).length > 1);
        const button = document.createElement('button');
        button.type = "button";
        button.textContent = 'Для выгрузки выберите любую песню из полного списка «Мои треки»';
        button.style.cssText = 'position:fixed;top:14px;left:50%;transform:translateX(-50%);z-index:2147483647;'
            + 'background:#172554;color:#fff;padding:12px;border:0;border-radius:8px;font:15px system-ui;';
        document.body.append(button);
        const legacyRoot = groups.length === 1 && groups[0].matches('.audio_page__audio_rows') ? groups[0] : null;
        let root = config.auto ? collectionSection() || legacyRoot : null;
        const listener = (ev) => {
            const row = ev.target.closest?.(rowSelector);
            if (!row) return;
            ev.preventDefault();
            ev.stopImmediatePropagation();
            root = groupOf(row);
            state.root = root;
            state.box = startScroll(root);
            button.remove();
            window.removeEventListener('click', listener, true);
        };
        const state = {root, box: root && startScroll(root)};
        window.__musicTransfer = state;
        if (root) {
            button.remove();
        } else {
            window.addEventListener('click', listener, true);
        }
        return Boolean(root);
    }

    const state = window.__musicTransfer;
    if (!state?.root) return {waiting: true};
    if (!state.root.isConnected) return {detached: true};
    const {root, box} = state;
    if (config.action === "scroll") {
        return new Promise(resolve => {
            const onScroll = () => {
                requestAnimationFrame(() => requestAnimationFrame(resolve));
            };
            const eventTarget = box === document.scrollingElement ? document : box;
            eventTarget.addEventListener("scroll", onScroll, {once: true});
            box.scrollTop += config.amount;
            setTimeout(() => {
                eventTarget.removeEventListener("scroll", onScroll);
                resolve();
            }, 550);
        });
    }
    const rows = rowsIn(root).map(row => {
        const read = selector => text(row.querySelector(selector));
        const links = Array.from(row.querySelectorAll('a[href]'));
        const titleLink = links.find(a => /^\/audio-?\d+_\d+\/?$/.test(a.pathname) && text(a));
        const artistNode = row.querySelector('[class*="MusicTrackRow_Authors"], .audio_row__performers');
        const artistLinks = links.filter(a => /^\/artist\//.test(a.pathname) && text(a)).map(text);
        const artistText = text(artistNode) || read('.vkit-1MRRxA.vkuiTypography__host');
        const typography = Array.from(row.querySelectorAll('.vkuiTypography__host'))
            .filter(node => !node.closest('a') && !node.contains(titleLink) && !node.contains(artistNode));
        const fallbackDuration = typography.map(text).find(value => /^\d+(?::[0-5]\d){1,2}$/.test(value));
        const linkId = titleLink?.pathname.match(/^\/audio(-?\d+_\d+)\/?$/)?.[1];
        const id = row.getAttribute('data-audio-id') || row.getAttribute('data-full-id') || linkId || '';
        return {
            id: /^-?\d+(?:_\d+)?$/.test(id) ? id : linkId || null,
            entry: row.getAttribute('aria-posinset') || (!id && row.getAttribute('data-index')) || '',
            title: read('[data-testid="track-title"], [class*="MusicTrackRow_Title"], .audio_row__title_inner, .audio_row__title')
                || text(titleLink) || read('.vkit-bC5yeH .vkuiTypography__host'),
            artists: artistText ? [artistText] : artistLinks,
            duration: read('[data-testid="track-duration"], [class*="MusicTrackRow_Duration"], .audio_row__duration, .vkit-s6OAGS')
                || fallbackDuration || '',
            version: read('[class*="MusicTrackRow_Subtitle"], .audio_row__title_subtitle'),
        };
    });
    const loader = root.parentElement.querySelector('.CatalogBlock__autoListLoader, [role="progressbar"]');
    return {
        rows, view: box.clientHeight, top: box.scrollTop, end: box.scrollHeight - box.clientHeight,
        busy: Boolean(loader?.getClientRects().length && getComputedStyle(loader).visibility !== 'hidden'),
    };
}
