// nav.js — shared navigation component

function initNav(tier) {
    const placeholder = document.getElementById('nav-placeholder');
    if (!placeholder) return;

    placeholder.innerHTML = `
        <nav class="navbar">
            <div class="nav-container">
                <a href="/match.html" class="nav-brand">
                    <img src="using_logo.png" alt="Chargg">
                </a>
                <button class="nav-toggle" id="navToggle">☰</button>
                <ul class="nav-menu" id="nav-menu">
                    <li class="nav-item">
                        <a href="/match.html" class="nav-link">Match</a>
                    </li>
                    <li class="nav-item">
                        <a href="/match-sorter.html" class="nav-link">Compare</a>
                    </li>
                    <li class="nav-item">
                        <a href="/quote-viewer.html" class="nav-link">Quote</a>
                    </li>
                    <li class="nav-item" id="batchNavItem">
                        <a href="/batch-upload.html" class="nav-link">Batch</a>
                    </li>
                    <li class="nav-item" id="installerNavItem">
                        <a href="/installer-admin.html" class="nav-link">Installers</a>
                    </li>
                </ul>
            </div>
        </nav>
    `;

    // Set active link based on current page
    const currentPage = window.location.pathname.split('/').pop() || 'match.html';
    document.querySelectorAll('.nav-link').forEach(link => {
        const linkPage = link.getAttribute('href').replace(/^\//, '');
        if (linkPage === currentPage) {
            link.classList.add('active');
        }
    });

    // Hide batch and installer for regular users
    if (tier !== 'superadmin' && tier !== 'client_admin') {
        const batchEl = document.getElementById('batchNavItem');
        const installerEl = document.getElementById('installerNavItem');
        if (batchEl) batchEl.style.display = 'none';
        if (installerEl) installerEl.style.display = 'none';
    }

    // Mobile toggle
    document.getElementById('navToggle').addEventListener('click', () => {
        document.getElementById('nav-menu').classList.toggle('active');
    });
    document.querySelectorAll('.nav-link').forEach(link => {
        link.addEventListener('click', () => {
            document.getElementById('nav-menu').classList.remove('active');
        });
    });

    applyClientBranding();
}

// Swaps the nav logo for the current user's own client branding. Centralized
// here (rather than copy-pasted per page, which is how this drifted before —
// several pages applied it, several others silently never did) so every page
// that calls initNav() gets it automatically, including future ones.
//
// Reads authState as an ambient global, same as every page's own fetch calls
// already do (authState.API_BASE etc.) — no parameter needed here either.
//
// GET /api/client-branding/<id> now always returns a real logo_url, never
// null and never the old "using_logo.png" sentinel: either a genuine stored
// http(s) URL, or this client's own /api/client-logo/<partner>/<client> —
// which 404s if nothing's been uploaded, rendering as a broken image. That's
// deliberate (see the backend's own docstring), so this function always sets
// img.src unconditionally rather than guarding on "is this the default".
async function applyClientBranding() {
    try {
        const scope = authState?.userInfo?.client_scope;
        const clientId = Array.isArray(scope) ? scope[0] : scope;
        if (!clientId) return; // superadmin/partner_admin/no personal client — nothing to brand

        const resp = await authenticatedFetch(`${authState.API_BASE}/api/client-branding/${encodeURIComponent(clientId)}`);
        if (!resp.ok) return;
        const data = await resp.json();

        const img = document.querySelector('.nav-brand img');
        if (img && data.logo_url) {
            img.src = data.logo_url;
            img.alt = (data.company_name || 'Chargg') + ' logo';
            img.style.display = ''; // some pages (resi-match.html, resi-results.html) start this hidden behind a text wordmark

            // Those same pages keep a plain-text fallback sibling for users
            // with no client-specific logo at all (no img element existed
            // there before this); once a real client's branding resolves,
            // hide the text so the two don't show at once. A no-op on pages
            // that never had this element (match.html etc. only ever had
            // the <img>, nothing to hide).
            const textFallback = document.querySelector('.nav-brand .resi-brand-text');
            if (textFallback) textFallback.style.display = 'none';
        }
    } catch (err) {
        console.warn('Could not apply client branding:', err);
    }
}