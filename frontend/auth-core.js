/**
 * auth-core.js
 * Core authentication and authorization functionality
 * Include this in any page that requires authentication
 */

// Decide API base once, then reuse everywhere
(function () {
  const fromHead = (typeof window !== 'undefined' && window.API_BASE) ? window.API_BASE : null;
  const isLocal = ['localhost', '127.0.0.1'].includes(window.location.hostname);

  // IMPORTANT: do NOT include "/app" here
  const resolvedBase = fromHead
    || (isLocal ? 'http://localhost:8000' : window.location.origin);

  // Initialize shared auth state
  window.authState = {
    apiKey: null,
    userInfo: null,
    API_BASE: resolvedBase
  };

  // Optional DEBUG
  console.log('[auth-core] API_BASE =', window.authState.API_BASE);
})();
/**
 * Initialize authentication on page load
 * Checks for API key and validates current user
 */
async function initAuth() {
    // Check for API key in localStorage
    authState.apiKey = localStorage.getItem('apiKey');

    // ADD DEBUG LOGGING:
    console.log('[auth-core] initAuth called');
    console.log('[auth-core] API key from localStorage:', authState.apiKey);
    console.log('[auth-core] API_BASE:', authState.API_BASE);

    if (!authState.apiKey) {
        // No API key - redirect to login
        redirectToLogin();
        return null;
    }

    // Validate API key and get user info
    try {
        const response = await fetch(`${authState.API_BASE}/api/current-user`, {
            headers: {
                'X-API-Key': authState.apiKey
            }
        });

        if (!response.ok) {
            if (response.status === 401) {
                // Invalid API key - clear and redirect to login
                localStorage.removeItem('apiKey');
                localStorage.removeItem('userInfo');
                redirectToLogin();
                return null;
            }
            throw new Error('Failed to authenticate');
        }

        authState.userInfo = await response.json();

        // Update stored user info
        localStorage.setItem('userInfo', JSON.stringify(authState.userInfo));

        return authState.userInfo;

    } catch (error) {
        console.error('Authentication error:', error);
        showAccessDenied('Authentication failed. Please log in again.');
        return null;
    }
}

/**
 * Redirect to login page with current page as return destination
 */
function redirectToLogin() {
  const currentPath = window.location.pathname + window.location.search;
  // base path = current directory, e.g. /SavingsEngine/frontend/
  const base = window.location.pathname.replace(/[^/]+$/, '');
  window.location.href = `${base}login.html?redirect=${encodeURIComponent(currentPath)}`;
}

/**
 * Check if current user has access to this page
 * @param {string[]} allowedTiers - Array of tier names allowed to access this page
 * @param {boolean} requiresClientScope - Whether this page requires a client_scope
 * @returns {boolean} - True if user has access, false otherwise
 */
function checkPageAccess(allowedTiers, requiresClientScope = false) {
    if (!authState.userInfo) {
        console.error('User info not loaded');
        showAccessDenied('Please log in to access this page.');
        return false;
    }

    const userTier = authState.userInfo.tier;

    // Check tier access
    if (!allowedTiers.includes(userTier)) {
        showAccessDenied(`Access denied. This page requires ${allowedTiers.join(' or ')} access.`);
        return false;
    }

    // Check client scope if required
    if (requiresClientScope && !authState.userInfo.client_scope) {
        showAccessDenied('Access denied. No client scope assigned.');
        return false;
    }

    return true;
}

/**
 * Wrapper for fetch that automatically includes API key
 */
async function authenticatedFetch(url, options = {}) {
    if (!authState.apiKey) {
        throw new Error('No API key available');
    }

    const isFormData = options.body instanceof FormData;

    const defaultOptions = {
        headers: {
            'X-API-Key': authState.apiKey,
            ...(isFormData ? {} : { 'Content-Type': 'application/json' }),
            ...(options.headers || {})
        }
    };

    const mergedOptions = { ...options, headers: defaultOptions.headers };

    try {
        const response = await fetch(url, mergedOptions);

        if (response.status === 401) {
            localStorage.removeItem('apiKey');
            localStorage.removeItem('userInfo');
            redirectToLogin();
            throw new Error('Session expired');
        }

        return response;
    } catch (error) {
        console.error('Fetch error:', error);
        throw error;
    }
}

/**
 * Show access denied message and hide page content
 */
function showAccessDenied(message) {
    // Hide main content, but only if there's a real <main> landmark — most
    // pages here have none, and falling back to hiding document.body would
    // also hide the denied overlay itself, since it's appended to body too.
    const mainContent = document.querySelector('main');
    if (mainContent) {
        mainContent.style.display = 'none';
    }

    // Backdrop so the page underneath isn't visible or interactive even
    // when there was no <main> to hide.
    let backdrop = document.getElementById('accessDeniedBackdrop');
    if (!backdrop) {
        backdrop = document.createElement('div');
        backdrop.id = 'accessDeniedBackdrop';
        backdrop.style.cssText = `
            position: fixed;
            inset: 0;
            background: rgba(0, 0, 0, 0.5);
            z-index: 9998;
        `;
        document.body.appendChild(backdrop);
    }

    // Create access denied message if not exists
    let deniedDiv = document.getElementById('accessDenied');
    if (!deniedDiv) {
        deniedDiv = document.createElement('div');
        deniedDiv.id = 'accessDenied';
        deniedDiv.style.cssText = `
            position: fixed;
            top: 50%;
            left: 50%;
            transform: translate(-50%, -50%);
            background: white;
            padding: 40px;
            border-radius: 12px;
            box-shadow: 0 4px 20px rgba(0,0,0,0.1);
            text-align: center;
            max-width: 500px;
            z-index: 9999;
        `;
        document.body.appendChild(deniedDiv);
    }

    deniedDiv.innerHTML = `
        <div style="font-size: 48px; margin-bottom: 20px;">🔒</div>
        <h2 style="margin-bottom: 16px; color: #333;">Access Denied</h2>
        <p style="color: #666; margin-bottom: 24px;">${message}</p>
        <button onclick="logout()" style="
            background: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
            color: white;
            border: none;
            padding: 12px 24px;
            border-radius: 8px;
            font-size: 14px;
            font-weight: 600;
            cursor: pointer;
            margin-right: 10px;
        ">Sign Out</button>
        <button onclick="window.location.href='/'" style="
            background: #f0f0f0;
            color: #333;
            border: none;
            padding: 12px 24px;
            border-radius: 8px;
            font-size: 14px;
            font-weight: 600;
            cursor: pointer;
        ">Go to Home</button>
    `;
}

/**
 * Logout user - clear credentials and redirect to login
 */
function logout() {
    localStorage.removeItem('apiKey');
    localStorage.removeItem('userInfo');
    window.location.href = 'login.html';
}

/**
 * Create and insert user info badge in page header
 * Call this after successful authentication
 */
function createUserInfoBadge() {
    if (!authState.userInfo) return;

    // Find or create header
    let header = document.querySelector('header');
    if (!header) {
        header = document.createElement('header');
        header.style.cssText = `
            background: #f8f9fa;
            border-bottom: 1px solid #dee2e6;
            padding: 12px 20px;
            display: flex;
            justify-content: space-between;
            align-items: center;
        `;
        document.body.insertBefore(header, document.body.firstChild);
    }

    // Create user badge
    const badge = document.createElement('div');
    badge.style.cssText = `
        display: flex;
        align-items: center;
        gap: 16px;
        margin-left: auto;
    `;

    const tierColors = {
        superadmin: '#dc3545',
        client_admin: '#fd7e14',
        user: '#28a745'
    };

    badge.innerHTML = `
        <div style="display: flex; align-items: center; gap: 8px;">
            <div style="
                background: ${tierColors[authState.userInfo.tier] || '#6c757d'};
                color: white;
                padding: 4px 12px;
                border-radius: 12px;
                font-size: 12px;
                font-weight: 600;
                text-transform: uppercase;
            ">${authState.userInfo.tier.replace('_', ' ')}</div>
            <span style="color: #495057; font-size: 14px;">
                ${authState.userInfo.name}
            </span>
        </div>
        <button onclick="logout()" style="
            background: #6c757d;
            color: white;
            border: none;
            padding: 6px 16px;
            border-radius: 6px;
            font-size: 13px;
            cursor: pointer;
            transition: background 0.2s;
        " onmouseover="this.style.background='#5a6268'" 
           onmouseout="this.style.background='#6c757d'">
            Sign Out
        </button>
    `;

    header.appendChild(badge);
}

/**
 * Check whether the current user's access_scope (residential | business | both)
 * permits a page that requires a specific scope. Pass null for pages that don't
 * care about the residential/business split (admin pages, etc).
 *
 * Superadmin is exempt — they manage the whole system, across every
 * client, so it doesn't make sense to lock them out of either side.
 * client_admin is NOT exempt: a client admin can legitimately be scoped
 * to residential-only or business-only, same as a regular user.
 */
function hasScopeAccess(requiredScope) {
    if (!requiredScope) return true;
    if (authState.userInfo.tier === 'superadmin' || authState.userInfo.tier === 'partner_admin') return true;
    const scope = authState.userInfo.access_scope || 'residential';
    return scope === 'both' || scope === requiredScope;
}

/**
 * Main initialization function
 * Call this in every page that requires authentication
 * @param {string|null} requiredScope - 'residential', 'business', or null if this page isn't scope-restricted
 */
async function initAuthenticatedPage(allowedTiers, requiresClientScope = false, requiredScope = null) {
    // Initialize auth and get user info
    const userInfo = await initAuth();

    if (!userInfo) {
        // initAuth handles redirect to login if needed
        return false;
    }

    // Check page-specific access
    const hasAccess = checkPageAccess(allowedTiers, requiresClientScope);

    if (!hasAccess) {
        return false;
    }

    if (!hasScopeAccess(requiredScope)) {
        showAccessDenied(`Access denied. This page requires ${requiredScope} access.`);
        return false;
    }

    // Create user badge
    createUserInfoBadge();

    return true;
}
