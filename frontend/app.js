// ==========================================================================
// JOBRADAR CORE STATE & EVENT HANDLER (VANILLA JS ES6)
// ==========================================================================

const API_BASE = window.location.protocol === "file:"
    ? "http://localhost:8000"
    : window.location.origin;

/**
 * fetch-Wrapper, der das Session-Cookie immer mitschickt (auch wenn API_BASE
 * eine absolute URL ist, z. B. beim Öffnen über file://). Same-Origin sendet
 * Cookies ohnehin automatisch — credentials:'include' macht es robust.
 * @param {string} url
 * @param {RequestInit} [options]
 * @returns {Promise<Response>}
 */
function apiFetch(url, options = {}) {
    return fetch(url, { credentials: "include", ...options });
}

function escapeHtml(str) {
    if (str == null) return '';
    return String(str)
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;');
}

/**
 * t-122: Gibt die URL nur zurück, wenn sie http(s) ist, sonst ''.
 * Job-Links und Firmen-Websites stammen aus gecrawlten Seiten; ein
 * "javascript:"-Link würde per window.open/href im Dashboard ausgeführt.
 */
function safeUrl(url) {
    if (typeof url !== 'string' || !url) return '';
    try {
        const u = new URL(url);
        return (u.protocol === 'http:' || u.protocol === 'https:') ? u.href : '';
    } catch (e) {
        return '';
    }
}

function openJobUrl(url) {
    const safe = safeUrl(url);
    if (safe) window.open(safe, '_blank', 'noopener');
    return Boolean(safe);
}

/**
 * Rendert ein kleines Herkunfts-Badge pro Job (U5/R5):
 * "Karriereseite" (lokales Hauptangebot) vs. "Bundesagentur" (Netz).
 * @param {string} source - "career_page" | "bundesagentur"
 * @returns {string} HTML-Span
 */
function sourceBadge(source) {
    const isBa = source === 'bundesagentur';
    const label = isBa ? 'Bundesagentur' : 'Karriereseite';
    const color = isBa ? 'var(--text-muted, #888)' : 'var(--primary, #6c5ce7)';
    return `<span class="origin-badge" title="Herkunft: ${label}" `
        + `style="font-size:0.65rem;font-weight:600;color:${color};`
        + `border:1px solid ${color};border-radius:6px;padding:1px 5px;margin-left:6px;`
        + `vertical-align:middle;white-space:nowrap;">${label}</span>`;
}

/** U4/R3: Badge für Personaldienstleister/Zeitarbeit (getaggt + im Ranking abgewertet). */
function staffingBadge(isStaffing) {
    if (!isStaffing) return "";
    const color = "var(--warning, #e67e22)";
    return `<span class="origin-badge" title="Personaldienstleister/Zeitarbeit — der Job ist beim Kunden, nicht beim Vermittler. Im Ranking abgewertet." `
        + `style="font-size:0.65rem;font-weight:600;color:${color};`
        + `border:1px solid ${color};border-radius:6px;padding:1px 5px;margin-left:6px;`
        + `vertical-align:middle;white-space:nowrap;">Zeitarbeit</span>`;
}

/**
 * Creates a debounced version of a function that delays execution until
 * after `wait` milliseconds have elapsed since the last invocation.
 * @param {Function} fn - The function to debounce.
 * @param {number} wait - Milliseconds to wait before executing.
 * @returns {Function} The debounced function.
 */
function debounce(fn, wait) {
    let timer;
    return function (...args) {
        clearTimeout(timer);
        timer = setTimeout(() => fn.apply(this, args), wait);
    };
}

// --- MAGIC STRING CONSTANTS ---

/** @type {Object<string, string>} Application status constants for job pipeline stages. */
const STATUS = {
    NEW: 'new',
    APPLIED: 'applied',
    INTERVIEWING: 'interviewing',
    REJECTED: 'rejected',
    ARCHIVE: 'archive'
};

/** @type {Object<string, string>} Tab identifier constants for main navigation. */
const TABS = {
    DASHBOARD: 'dashboard',
    SCREENER: 'screener',
    KANBAN: 'kanban',
    PROFILE: 'profile'
};

// Zentrales State-Objekt der Anwendung (Reaktiver Single-Source-of-Truth)
const state = {
    activeTab: TABS.DASHBOARD,
    jobs: [],
    userProfile: null,
    selectedJob: null,
    activeTaskId: null,
    searchRunning: false,
    searchWs: null,          // aktiver Such-WebSocket, damit handleLogout ihn schließen kann (fe-1)
    _cachedAllJobs: null,    // ungefilterter Job-Cache für lokale Filter / Offline-Modus
    onboardingSkills: [],
    profileSkills: [],
    clarificationBypassed: false,
    searchFilters: {
        query: "",
        minScore: 0,
        status: "",
        company: "",
        city: "",
        sort: "display_score_desc"
    }
};

// --- TOAST NOTIFICATION SYSTEM ---

/**
 * Displays a temporary styled toast notification in the top-right corner of the screen.
 * Automatically removes itself after the CSS animation completes (3 seconds).
 * @param {string} message - The notification message to display.
 * @param {('success'|'error'|'info')} [type='info'] - The visual style of the toast.
 * @returns {void}
 */
function showToast(message, type = 'info') {
    const container = document.getElementById('toast-container');
    if (!container) {
        console.warn('[Toast] Container #toast-container not found in DOM.');
        return;
    }

    const toast = document.createElement('div');
    toast.className = `toast ${type}`;
    toast.textContent = message;
    container.appendChild(toast);

    // Remove toast after animation completes (slideIn 0.3s + visible 2.2s + fadeOut 0.5s = 3s)
    setTimeout(() => {
        if (toast.parentNode) toast.parentNode.removeChild(toast);
    }, 3000);
}

// --- HINTERGRUND-SUCHE: BANNER & BENACHRICHTIGUNGEN ---

/**
 * Fragt einmalig die Erlaubnis für Browser-Benachrichtigungen an, damit der Nutzer
 * auch bei minimiertem/inaktivem Tab erfährt, wenn die Suche fertig ist.
 */
function requestNotifyPermission() {
    try {
        if ("Notification" in window && Notification.permission === "default") {
            Notification.requestPermission().catch(() => {});
        }
    } catch (e) { /* Notifications nicht unterstützt — egal, Toast reicht */ }
}

/**
 * Zeigt eine Benachrichtigung: immer als In-App-Toast, zusätzlich als Browser-Notification
 * falls erlaubt (sichtbar auch wenn der Tab nicht im Vordergrund ist).
 * @param {string} title
 * @param {string} body
 * @param {('success'|'error'|'info')} [type='info']
 */
function notifyUser(title, body, type = "info") {
    showToast(body || title, type);
    try {
        if ("Notification" in window && Notification.permission === "granted") {
            new Notification(title, { body: body || "", icon: "" });
        }
    } catch (e) { /* still fine — toast already shown */ }
}

// Claude-Style „Effort"-Raster: gedithertes Pixel-Grid + herumfliegende Partikel
const BG_GRID_COLS = 42;
const BG_GRID_ROWS = 3;
const BG_PARTICLE_COUNT = 32;
// Bayer 4×4 Ordered-Dither-Schwellen (0..1) für den weichen Pixel-Verlauf
const BAYER4 = [
    [0, 8, 2, 10],
    [12, 4, 14, 6],
    [3, 11, 1, 9],
    [15, 7, 13, 5],
].map(row => row.map(v => (v + 0.5) / 16));

/** Baut das geditherte Pixel-Raster (ROWS×COLS) + den Füllstand-Knopf (wie Claude). */
function buildBgSquares() {
    const wrap = document.getElementById("bg-search-squares");
    if (!wrap) return;
    wrap.style.setProperty("--cols", BG_GRID_COLS);
    wrap.innerHTML = "";
    for (let r = 0; r < BG_GRID_ROWS; r++) {
        for (let c = 0; c < BG_GRID_COLS; c++) {
            const sq = document.createElement("div");
            sq.className = "bg-square";
            sq.dataset.r = r;
            sq.dataset.c = c;
            wrap.appendChild(sq);
        }
    }
    const knob = document.createElement("div");
    knob.className = "bg-knob";
    knob.id = "bg-knob";
    knob.style.left = "0%";
    wrap.appendChild(knob);
}

/** Streut kleine Lichtpartikel in den Banner, die dauerhaft nach oben treiben. */
function buildBgParticles() {
    const banner = document.getElementById("bg-search-banner");
    if (!banner) return;
    const existing = banner.querySelector(".bg-particles");
    if (existing) existing.remove();
    const layer = document.createElement("div");
    layer.className = "bg-particles";
    for (let i = 0; i < BG_PARTICLE_COUNT; i++) {
        const p = document.createElement("span");
        p.className = "bg-particle";
        const size = 1.5 + Math.random() * 2.5; // kleiner: ~1.5–4px
        p.style.left = (Math.random() * 100) + "%";
        p.style.width = size + "px";
        p.style.height = size + "px";
        p.style.animationDuration = (2.2 + Math.random() * 2.8) + "s";
        p.style.animationDelay = (-Math.random() * 5) + "s"; // negativ → sofort über den ganzen Verlauf verteilt
        p.style.setProperty("--dx", (Math.random() * 40 - 20).toFixed(1) + "px");
        layer.appendChild(p);
    }
    banner.prepend(layer);
}

/** Zeigt den Hintergrund-Such-Banner im laufenden Zustand. */
function showBgSearchBanner() {
    const banner = document.getElementById("bg-search-banner");
    if (!banner) return;
    banner.classList.remove("done", "failed");
    banner.style.display = "flex";
    const title = document.getElementById("bg-search-title");
    const close = document.getElementById("bg-search-close");
    if (title) title.innerText = "Suche läuft im Hintergrund…";
    if (close) close.style.display = "none";
    buildBgSquares();
    buildBgParticles();
    updateBgSearchBanner(0, "Wird gestartet…");
    if (window.lucide) lucide.createIcons();
}

/** Füllt das geditherte Raster nach Fortschritt (Dichteverlauf) und bewegt den Knopf. */
function updateBgSearchBanner(progress, stepText) {
    const percent = document.getElementById("bg-search-percent");
    const step = document.getElementById("bg-search-step");
    const wrap = document.getElementById("bg-search-squares");
    const p = Math.max(0, Math.min(100, progress)) / 100;
    if (wrap) {
        const cols = BG_GRID_COLS;
        wrap.querySelectorAll(".bg-square").forEach(sq => {
            const c = +sq.dataset.c, r = +sq.dataset.r;
            const cf = cols > 1 ? c / (cols - 1) : 0; // horizontale Position 0..1
            const thr = BAYER4[r % 4][c % 4];
            // Durchgehendes Dither über die VOLLE Breite (wie Claudes „Aufwand"-Balken):
            // links dünn → rechts dicht; hell bis zum Knopf, dahinter blasse Vorschau.
            if (cf >= thr) {
                const before = p > 0 && cf <= p;
                const a = before ? (0.5 + cf * 0.5) : (0.13 + cf * 0.17);
                sq.style.background = `rgba(150, 120, 255, ${a.toFixed(3)})`;
                sq.style.boxShadow = (before && cf > 0.82) ? "0 0 4px rgba(124,92,255,0.75)" : "none";
            } else {
                sq.style.background = "rgba(255,255,255,0.035)"; // „aus"-Pixel des Dithers, sehr dezent
                sq.style.boxShadow = "none";
            }
        });
        const knob = document.getElementById("bg-knob");
        if (knob) {
            knob.style.left = (p * 100).toFixed(1) + "%";
            knob.style.display = (p > 0.005 && p < 0.999) ? "block" : "none";
        }
    }
    if (percent) percent.innerText = `${progress}%`;
    if (step && stepText) step.innerText = stepText;
}

/** Setzt den Banner auf Erfolg/Fehler und blendet ihn nach kurzer Zeit aus. */
function setBgSearchDone(success, message) {
    const banner = document.getElementById("bg-search-banner");
    if (!banner) return;
    banner.classList.add(success ? "done" : "failed");
    const title = document.getElementById("bg-search-title");
    const icon = banner.querySelector(".bg-search-icon i");
    const close = document.getElementById("bg-search-close");
    if (title) title.innerText = success ? "Suche abgeschlossen" : "Suche fehlgeschlagen";
    if (icon) icon.setAttribute("data-lucide", success ? "check-circle-2" : "alert-triangle");
    if (close) close.style.display = "block";
    const step = document.getElementById("bg-search-step");
    if (step && message) step.innerText = message;
    if (success) {
        // Raster einfarbig grün füllen (leichte Dither-Textur bleibt) + 100 %.
        const wrap = document.getElementById("bg-search-squares");
        if (wrap) wrap.querySelectorAll(".bg-square").forEach(sq => {
            const r = +sq.dataset.r, c = +sq.dataset.c;
            const thr = BAYER4[r % 4][c % 4];
            sq.style.background = `rgba(52, 211, 153, ${(0.55 + (1 - thr) * 0.4).toFixed(3)})`;
            sq.style.boxShadow = "none";
        });
        const percent = document.getElementById("bg-search-percent");
        if (percent) percent.innerText = "100%";
    }
    if (window.lucide) lucide.createIcons();
    hideBgSearchBanner(success ? 8000 : 12000);
}

/** Blendet den Banner aus (optional nach Verzögerung). */
let _bgBannerHideTimer = null;
function hideBgSearchBanner(delayMs = 0) {
    if (_bgBannerHideTimer) clearTimeout(_bgBannerHideTimer);
    _bgBannerHideTimer = setTimeout(() => {
        const banner = document.getElementById("bg-search-banner");
        if (banner) banner.style.display = "none";
    }, delayMs);
}

/** Baut ein kleines „Chip" für die Trichter-Ansicht des Reports. */
function _reportChip(icon, value, label, muted = false) {
    const color = muted ? "var(--text-muted,#94a3b8)" : "var(--text,#e2e8f0)";
    return `<span style="display:inline-flex; align-items:center; gap:.4rem; padding:.35rem .6rem;
                 border:1px solid rgba(148,163,184,.25); border-radius:.6rem; font-size:.85rem; color:${color};">
                <i data-lucide="${icon}" style="width:15px;height:15px;"></i>
                <strong>${value}</strong> ${label}
            </span>`;
}

/**
 * Zeigt den bleibenden Such-Report im Dashboard. Erscheint nach jedem Lauf und bleibt
 * stehen (kein Auto-Ausblenden), damit klar ist, DASS und MIT WELCHEM ERGEBNIS die
 * Suche endete — und bei 0 Treffern, WO es auf 0 fiel (Firmen/Stellen/Matching).
 * @param {boolean} ok - true bei Abschluss, false bei Fehler.
 * @param {string} message - Schluss-/Fehlermeldung vom Backend.
 * @param {Object} [stats] - Trichter-Zahlen (companies, jobs_found, jobs_saved, jobs_skipped_low, job_count, min_score).
 */
function renderSearchReport(ok, message, stats) {
    const box = document.getElementById("search-report");
    if (!box) return;
    const titleSpan = document.querySelector("#search-report-title span");
    const funnel = document.getElementById("search-report-funnel");
    const hint = document.getElementById("search-report-hint");
    const meta = state.searchReportMeta || {};

    // Titelzeile: Begriff · Ort · Umkreis · Uhrzeit
    const bits = [];
    if (meta.term) bits.push(meta.term);
    if (meta.where) bits.push(meta.where);
    if (meta.radius) bits.push(`${meta.radius} km`);
    const when = new Date().toLocaleTimeString("de-DE", { hour: "2-digit", minute: "2-digit" });
    const ctx = bits.length ? `„${bits.join(" · ")}" ` : "";
    if (titleSpan) titleSpan.innerText = ok ? `Suchlauf fertig — ${ctx}(${when})` : `Suche fehlgeschlagen ${ctx}`;
    box.style.borderLeftColor = ok ? "var(--purple, #8b5cf6)" : "var(--danger, #ef4444)";

    // Fehlerfall: nur die Meldung, kein Trichter.
    if (!ok) {
        if (funnel) funnel.innerHTML = "";
        if (hint) hint.innerText = message || "Bei der Suche ist ein Fehler aufgetreten.";
        box.style.display = "block";
        if (window.lucide) lucide.createIcons();
        return;
    }

    // Ohne stats (z.B. Backend noch nicht neu gestartet): nur die Schlussmeldung.
    if (!stats) {
        if (funnel) funnel.innerHTML = "";
        if (hint) hint.innerText = message || "Suche abgeschlossen.";
        box.style.display = "block";
        if (window.lucide) lucide.createIcons();
        return;
    }

    // Neue (berufsfeld-first) Trichter-Felder mit Rückwärtskompat zum alten Schema.
    const inventory = stats.inventory != null ? stats.inventory : (stats.jobs_found || 0);
    const evaluated = stats.jobs_evaluated != null ? stats.jobs_evaluated : inventory;
    const saved = stats.jobs_saved || 0;
    const skipped = stats.jobs_skipped_low || 0;
    const total = stats.job_count != null ? stats.job_count : saved;
    const minScore = stats.min_score != null ? stats.min_score : 20;

    if (funnel) {
        funnel.innerHTML = [
            _reportChip("layers", inventory, "lokale Stellen im Radius"),
            _reportChip("bot", evaluated, "KI-bewertet"),
            _reportChip("check-circle-2", saved, "passend gespeichert"),
            skipped ? _reportChip("filter", skipped, `aussortiert (<${minScore}%)`, true) : "",
        ].join("");
    }

    // Diagnostischer Hinweis: WO fiel es auf 0?
    let msg;
    if (total > 0) {
        msg = `✅ ${total} Treffer im Dashboard — viel Erfolg beim Durchschauen!`;
    } else if (inventory === 0) {
        msg = "Im Umkreis wurden keine passenden Stellen gefunden. Tipp: den Radius vergrößern oder einen breiteren Beruf wählen.";
    } else if (saved === 0) {
        msg = `${inventory} lokale Stellen geprüft, aber keine passte gut genug zu deinem Profil (alle unter ${minScore}%). Tipp: Profil/Freitext schärfen, einen breiteren Beruf oder größeren Radius wählen.`;
    } else {
        msg = message || "Suche abgeschlossen.";
    }
    if (hint) hint.innerText = msg;

    box.style.display = "block";
    if (window.lucide) lucide.createIcons();
}

// Initialisierung bei Dokumentenladung
document.addEventListener("DOMContentLoaded", async () => {
    // Initialisiere Lucide-Icons
    lucide.createIcons();
    
    // Skills tag managers keydown event listener
    const onboardingSkillsInput = document.getElementById("onboarding-skills-input");
    if (onboardingSkillsInput) {
        onboardingSkillsInput.addEventListener("keydown", (e) => {
            if (e.key === "Enter" || e.key === ",") {
                e.preventDefault();
                addOnboardingSkill(onboardingSkillsInput.value);
                onboardingSkillsInput.value = "";
            }
        });
    }

    const profileSkillsInput = document.getElementById("profile-skills-input");
    if (profileSkillsInput) {
        profileSkillsInput.addEventListener("keydown", (e) => {
            if (e.key === "Enter" || e.key === ",") {
                e.preventDefault();
                addProfileSkill(profileSkillsInput.value);
                profileSkillsInput.value = "";
            }
        });
    }
    
    // Keyboard Support: Enter-Taste auf Target-Role-Filter löst Neuberechnung aus
    const roleInput = document.getElementById('target-role-filter');
    if (roleInput) {
        roleInput.addEventListener('keydown', (e) => {
            if (e.key === 'Enter') recalculateScores();
        });
    }

    // Modal: ESC-Taste und Backdrop-Klick schließen das Modal
    document.addEventListener('keydown', (e) => {
        if (e.key === 'Escape') closeModal();
    });
    const detailModal = document.getElementById('detail-modal');
    if (detailModal) {
        detailModal.addEventListener('click', (e) => {
            if (e.target === detailModal) closeModal();
        });
    }

    // Globale Suche mit Debounce (300ms)
    const globalSearchInput = document.getElementById('global-search');
    if (globalSearchInput) {
        const debouncedSearch = debounce((val) => handleGlobalSearch(val), 300);
        globalSearchInput.removeAttribute('oninput');
        globalSearchInput.addEventListener('input', (e) => debouncedSearch(e.target.value));
    }
    
    // Beruf-Klarstellung und Autocomplete bei Eingabe
    const professionInput = document.getElementById("profession");
    const clarificationDiv = document.getElementById("profession-clarification");
    if (professionInput && clarificationDiv) {
        const handleProfessionInput = debounce(async (e) => {
            const query = e.target.value.trim();
            if (query.length < 3) {
                clarificationDiv.classList.add("hidden");
                clarificationDiv.innerHTML = "";
                return;
            }
            try {
                const response = await apiFetch(`${API_BASE}/api/clarify-profession?q=${encodeURIComponent(query)}`);
                const data = await response.json();
                if (data.is_ambiguous && data.suggestions && data.suggestions.length > 0) {
                    clarificationDiv.innerHTML = `<div class="suggestion-header">⚠️ Mehrdeutig - Meintest du:</div>`;
                    data.suggestions.forEach(s => {
                        const item = document.createElement("div");
                        item.className = "suggestion-item";
                        item.innerHTML = `
                            <div class="suggestion-role">${escapeHtml(s.role)}</div>
                            <div class="suggestion-desc">${escapeHtml(s.description)}</div>
                        `;
                        item.onclick = (event) => {
                            event.stopPropagation();
                            professionInput.value = s.role;
                            clarificationDiv.classList.add("hidden");
                            clarificationDiv.innerHTML = "";
                            
                            // Automatisch gefundene Skills dem Profil hinzufügen
                            if (s.synonyms && s.synonyms.length > 0) {
                                s.synonyms.forEach(syn => {
                                    addOnboardingSkill(syn);
                                });
                            }
                        };
                        clarificationDiv.appendChild(item);
                    });
                    clarificationDiv.classList.remove("hidden");
                } else {
                    clarificationDiv.classList.add("hidden");
                    clarificationDiv.innerHTML = "";
                }
            } catch (err) {
                console.error("Fehler bei Beruf-Klarstellung:", err);
            }
        }, 400);

        professionInput.addEventListener("input", handleProfessionInput);

        // Schließen bei Klick außerhalb des Dropdowns
        document.addEventListener("click", (e) => {
            if (!professionInput.contains(e.target) && !clarificationDiv.contains(e.target)) {
                clarificationDiv.classList.add("hidden");
            }
        });
    }

    // Zuerst Auth prüfen: ohne gültige Session erscheint der Login/Register-Screen.
    const authed = await checkAuth();
    if (!authed) {
        showScreen("auth-screen");
        switchAuthMode("login");
        return;
    }

    // Eingeloggt: bestehendes Profil/Jobs laden und passenden Screen wählen.
    await proceedAfterAuth();
});

// --- AUTH: LOGIN / REGISTRIERUNG / LOGOUT (U2) ---

let authMode = "login"; // "login" | "register"

/**
 * Schaltet die Auth-Ansicht zwischen Anmelden und Registrieren um.
 * @param {("login"|"register")} mode
 */
function switchAuthMode(mode) {
    authMode = mode;
    const loginTab = document.getElementById("auth-tab-login");
    const registerTab = document.getElementById("auth-tab-register");
    const label = document.getElementById("auth-submit-label");
    const pw = document.getElementById("auth-password");
    if (mode === "register") {
        registerTab?.classList.replace("btn-outline", "btn-primary");
        loginTab?.classList.replace("btn-primary", "btn-outline");
        if (label) label.innerText = "Konto erstellen";
        if (pw) pw.setAttribute("autocomplete", "new-password");
    } else {
        loginTab?.classList.replace("btn-outline", "btn-primary");
        registerTab?.classList.replace("btn-primary", "btn-outline");
        if (label) label.innerText = "Anmelden";
        if (pw) pw.setAttribute("autocomplete", "current-password");
    }
}

/**
 * Verarbeitet das Auth-Formular (Login oder Registrierung) und leitet bei
 * Erfolg ins Onboarding bzw. — falls schon Jobs existieren — ins Dashboard.
 * @param {Event} event
 */
async function handleAuthSubmit(event) {
    event.preventDefault();
    const email = document.getElementById("auth-email")?.value.trim();
    const password = document.getElementById("auth-password")?.value || "";
    if (!email || !password) {
        showToast("Bitte E-Mail und Passwort eingeben.", "error");
        return;
    }
    const body = new URLSearchParams();
    body.append("email", email);
    body.append("password", password);

    try {
        // Bei Registrierung erst anlegen, dann direkt einloggen.
        if (authMode === "register") {
            const reg = await apiFetch(`${API_BASE}/api/register`, { method: "POST", body });
            if (!reg.ok) {
                const err = await reg.json().catch(() => ({}));
                showToast(err.detail || "Registrierung fehlgeschlagen.", "error");
                return;
            }
        }
        const res = await apiFetch(`${API_BASE}/api/login`, { method: "POST", body });
        if (!res.ok) {
            const err = await res.json().catch(() => ({}));
            showToast(err.detail || "Anmeldung fehlgeschlagen.", "error");
            return;
        }
        showToast("Willkommen bei JobRadar!", "success");
        await proceedAfterAuth();
    } catch (err) {
        console.error("Auth-Fehler:", err);
        showToast("Server nicht erreichbar.", "error");
    }
}

/**
 * Nach erfolgreichem Login: bestehendes Profil/Jobs laden und passenden
 * Screen wählen (Dashboard, wenn schon Treffer da sind, sonst Onboarding).
 */
async function proceedAfterAuth() {
    await fetchUserProfile();
    await fetchJobs();
    if (state.jobs.length > 0) {
        showScreen("main-screen");
        switchTab(TABS.DASHBOARD);
    } else {
        showScreen("onboarding-screen");
    }
}

/**
 * Meldet den Nutzer ab (server-seitige Session-Invalidierung) und kehrt zum
 * Auth-Screen zurück.
 */
async function handleLogout() {
    try {
        await apiFetch(`${API_BASE}/api/logout`, { method: "POST" });
    } catch (err) {
        console.error("Logout-Fehler:", err);
    }
    // fe-1: Laufenden Such-WebSocket schließen, damit job_scored-Events von Nutzer A
    // (Socket war server-seitig an dessen user_id gebunden) NICHT ins Dashboard von
    // Nutzer B einsickern. Da es eine SPA ist (kein Reload), überlebt der Socket sonst
    // Logout→Login. Zusätzlich allen suchbezogenen State zurücksetzen.
    if (state.searchWs) {
        try { state.searchWs.close(); } catch (e) { /* egal */ }
        state.searchWs = null;
    }
    state.activeTaskId = null;
    state.searchRunning = false;
    state.jobs = [];
    state._cachedAllJobs = null;
    state.userProfile = null;
    showScreen("auth-screen");
    switchAuthMode("login");
}

/**
 * Prüft beim Start, ob bereits eine gültige Session besteht.
 * @returns {Promise<boolean>}
 */
async function checkAuth() {
    try {
        const res = await apiFetch(`${API_BASE}/api/me`);
        return res.ok;
    } catch (err) {
        return false;
    }
}

// --- SCREEN-WECHSEL & DIALOG-STEUERUNG ---

/**
 * Switches the visible screen by toggling the 'active' class on screen containers.
 * Only one screen is visible at a time.
 * @param {string} screenId - The DOM id of the screen element to activate.
 * @returns {void}
 */
function showScreen(screenId) {
    document.querySelectorAll(".screen").forEach(s => s.classList.remove("active"));
    const target = document.getElementById(screenId);
    if (target) target.classList.add("active");
}

/**
 * Switches the active navigation tab, updates sidebar highlighting, and triggers
 * the appropriate render function for the selected tab's content.
 * @param {string} tabId - The tab identifier (use TABS constants).
 * @returns {void}
 */
function switchTab(tabId) {
    state.activeTab = tabId;
    
    // Sidebar-Menü-Aktivierung anpassen
    document.querySelectorAll(".menu-item").forEach(item => {
        item.classList.remove("active");
        const tabAttr = item.getAttribute("data-tab");
        const onclickAttr = item.getAttribute("onclick") || "";
        if (tabAttr === tabId || onclickAttr.includes(tabId)) {
            item.classList.add("active");
        }
    });

    // Content-Tabs aktivieren
    document.querySelectorAll(".tab-content").forEach(tab => {
        tab.classList.remove("active");
    });
    const targetTab = document.getElementById(`tab-${tabId}`);
    if (targetTab) targetTab.classList.add("active");

    // Daten je nach Tab neu rendern
    if (tabId === TABS.DASHBOARD) renderDashboard();
    if (tabId === TABS.SCREENER) renderScreener();
    if (tabId === TABS.KANBAN) renderKanban();
    if (tabId === TABS.PROFILE) renderProfileTab();
}

/**
 * Handles work model radio button toggling, updating the active visual state
 * and showing/hiding location-specific input fields.
 * @param {HTMLInputElement} radio - The radio input element that was changed.
 * @returns {void}
 */
function toggleLocationFields(radio) {
    // Entferne active-Klasse von allen Radio-Cards
    document.querySelectorAll(".radio-card").forEach(card => {
        card.classList.remove("active");
    });
    // Füge active-Klasse zur aktuell ausgewählten Radio-Card hinzu
    const parentCard = radio.closest(".radio-card");
    if (parentCard) parentCard.classList.add("active");

    const locFields = document.getElementById("location-fields");
    if (locFields) {
        if (radio.value === "remote") {
            locFields.classList.add("hidden");
        } else {
            locFields.classList.remove("hidden");
        }
    }
}

// --- SKILLS TAG INPUT MANAGER ---

/**
 * Adds a skill tag to the onboarding skills list.
 * @param {string} skill - The skill to add.
 */
function addOnboardingSkill(skill) {
    skill = skill.trim();
    if (skill && !state.onboardingSkills.includes(skill)) {
        state.onboardingSkills.push(skill);
        renderOnboardingSkills();
    }
}

/**
 * Removes a skill tag from the onboarding skills list.
 * @param {string} skill - The skill to remove.
 */
function removeOnboardingSkill(skill) {
    state.onboardingSkills = state.onboardingSkills.filter(s => s !== skill);
    renderOnboardingSkills();
}

/**
 * Renders the onboarding skills tag chips.
 */
function renderOnboardingSkills() {
    const container = document.getElementById("onboarding-skills-tags");
    if (!container) return;
    container.innerHTML = "";
    state.onboardingSkills.forEach(skill => {
        const span = document.createElement("span");
        span.className = "pill-badge purple";
        span.style.cursor = "pointer";
        span.style.display = "inline-flex";
        span.style.alignItems = "center";
        span.style.gap = "6px";
        span.style.padding = "4px 8px";
        span.style.borderRadius = "4px";
        // Skill als Text, nicht als HTML (kommt aus CV-Analyse und Nutzereingabe).
        span.textContent = `${skill} `;
        const icon = document.createElement("i");
        icon.setAttribute("data-lucide", "x");
        icon.style.cssText = "width: 12px; height: 12px; opacity: 0.8;";
        span.appendChild(icon);
        span.onclick = () => removeOnboardingSkill(skill);
        container.appendChild(span);
    });
    lucide.createIcons();
}

/**
 * Adds a skill tag to the profile skills list.
 * @param {string} skill - The skill to add.
 */
function addProfileSkill(skill) {
    skill = skill.trim();
    if (skill && !state.profileSkills.includes(skill)) {
        state.profileSkills.push(skill);
        renderProfileSkills();
    }
}

/**
 * Removes a skill tag from the profile skills list.
 * @param {string} skill - The skill to remove.
 */
function removeProfileSkill(skill) {
    state.profileSkills = state.profileSkills.filter(s => s !== skill);
    renderProfileSkills();
}

/**
 * Renders the profile skills tag chips.
 */
function renderProfileSkills() {
    const container = document.getElementById("profile-skills-tags");
    if (!container) return;
    container.innerHTML = "";
    state.profileSkills.forEach(skill => {
        const span = document.createElement("span");
        span.className = "pill-badge purple";
        span.style.cursor = "pointer";
        span.style.display = "inline-flex";
        span.style.alignItems = "center";
        span.style.gap = "6px";
        span.style.padding = "4px 8px";
        span.style.borderRadius = "4px";
        // Skill als Text, nicht als HTML (kommt aus CV-Analyse und Nutzereingabe).
        span.textContent = `${skill} `;
        const icon = document.createElement("i");
        icon.setAttribute("data-lucide", "x");
        icon.style.cssText = "width: 12px; height: 12px; opacity: 0.8;";
        span.appendChild(icon);
        span.onclick = () => removeProfileSkill(skill);
        container.appendChild(span);
    });
    lucide.createIcons();
}

// --- ONBOARDING FORM SUBMISSION & WEBSOCKET PROGRESS ---

/**
 * Handles the onboarding form submission: collects form data, opens a WebSocket
 * connection for real-time progress updates, and triggers the deep-research pipeline.
 * @param {Event} event - The form submit event.
 * @returns {Promise<void>}
 */
async function handleOnboarding(event) {
    if (event) event.preventDefault();
    
    const workModelRadio = document.querySelector('input[name="work_model"]:checked');
    if (!workModelRadio) return;
    const workModel = workModelRadio.value;

    const industryInput = document.getElementById("industry");
    const professionInput = document.getElementById("profession");
    const cityInput = document.getElementById("city");
    const radiusInput = document.getElementById("radius");

    const industry = industryInput ? industryInput.value : "IT";
    const profession = professionInput ? professionInput.value.trim() : "";
    const city = workModel === "remote" ? "" : (cityInput ? cityInput.value : "");
    const radius = workModel === "remote" ? 0 : (radiusInput ? radiusInput.value : 0);

    // 0. PRÜFUNG AUF MEHRDEUTIGKEIT DES BERUFS VOR DEM ABSENDEN
    if (profession && !state.clarificationBypassed) {
        try {
            const form = document.getElementById("onboarding-form");
            const submitBtn = form ? form.querySelector('button[type="submit"]') : null;
            let originalBtnHtml = "";
            if (submitBtn) {
                originalBtnHtml = submitBtn.innerHTML;
                submitBtn.innerHTML = `<i data-lucide="loader-2" class="spin" style="width: 18px; height: 18px;"></i> <span>Prüfe Beruf...</span>`;
                lucide.createIcons();
                submitBtn.disabled = true;
            }

            const response = await apiFetch(`${API_BASE}/api/clarify-profession?q=${encodeURIComponent(profession)}`);
            const data = await response.json();

            if (submitBtn) {
                submitBtn.innerHTML = originalBtnHtml;
                lucide.createIcons();
                submitBtn.disabled = false;
            }

            if (data.is_ambiguous && data.suggestions && data.suggestions.length > 0) {
                showClarificationModal(profession, data.suggestions, () => {
                    state.clarificationBypassed = true;
                    handleOnboarding(null);
                }, !!data.is_family);
                return;
            }
        } catch (e) {
            console.error("Fehler bei Beruf-Klarstellung:", e);
        }
    }

    state.clarificationBypassed = false;

    // Falls bereits Ergebnisse existieren: fragen, ob die alte Suche gelöscht wird.
    // (Löschen = übersichtlicher/weniger Speicher; Behalten = mehrere Suchen vergleichen.)
    // WICHTIG: kein blockierender Fetch hier — state.jobs ist beim Laden bereits befüllt,
    // sonst würde die sofortige Navigation ins Dashboard verzögert.
    let clearPrevious = true;
    if (Array.isArray(state.jobs) && state.jobs.length > 0) {
        clearPrevious = confirm(
            "Du hast bereits Suchergebnisse.\n\n" +
            "• OK = vorherige Ergebnisse löschen (übersichtlicher, spart Platz)\n" +
            "• Abbrechen = behalten und die neuen Treffer ergänzen"
        );
    }

    // 1. Direkt ins Dashboard — die Suche läuft ab jetzt im Hintergrund weiter.
    //    Der Nutzer kann sofort stöbern und wird benachrichtigt, sobald sie fertig ist.
    state.searchRunning = true;
    // Such-Eckdaten für den Abschluss-Report festhalten (Begriff + Umkreis).
    state.searchReportMeta = {
        term: profession || industry || "",
        where: workModel === "remote" ? "Remote" : (city || ""),
        radius: workModel === "remote" ? 0 : Number(radius) || 0,
        startedAt: Date.now(),
    };
    // Alten Report ausblenden, solange der neue Lauf läuft.
    const _oldReport = document.getElementById("search-report");
    if (_oldReport) _oldReport.style.display = "none";
    // Ergebnisse der vorherigen Suche leeren, sonst zeigt das Dashboard veraltete Jobs
    // (z.B. alte Stadt), während die neue Suche im Hintergrund läuft.
    state.jobs = [];
    state._cachedAllJobs = null;
    showScreen("main-screen");
    showBgSearchBanner();
    switchTab(TABS.DASHBOARD);
    requestNotifyPermission();

    // Verstecktes Terminal-Log für Fallback-/Debug-Ausgaben weiter befüllbar halten
    const terminal = document.getElementById("terminal-body");
    if (terminal) {
        terminal.innerHTML = '<div class="log-line info">Verbinde mit Deep-Research Pipeline...</div>';
    }

    // 2. Öffne WebSocket für Echtzeit-Fortschritt
    // Einen evtl. noch offenen Socket einer vorherigen Suche zuerst schließen, damit
    // nur ein aktiver Kanal existiert (verhindert doppeltes Rendern beim Neustart).
    if (state.searchWs) {
        try { state.searchWs.close(); } catch (e) { /* egal */ }
        state.searchWs = null;
    }
    const wsProtocol = window.location.protocol === "https:" ? "wss" : "ws";
    const wsHost = window.location.protocol === "file:" ? "localhost:8000" : window.location.host;
    const ws = new WebSocket(`${wsProtocol}://${wsHost}/api/ws/progress`);
    // Socket auf dem State ablegen, damit handleLogout ihn gezielt schließen kann (fe-1).
    state.searchWs = ws;

    let wsConnected = false;
    
    // Setze ein Timeout von 4 Sekunden. Falls der WebSocket nicht verbindet, versuchen wir den HTTP-Pipeline-Start trotzdem
    const connectionTimeout = setTimeout(() => {
        if (!wsConnected) {
            console.warn("[WebSocket] Verbindungstimeout. Versuche Direktübermittlung...");
            appendLog("Verbindung zum Echtzeit-Kanal verzögert. Starte Pipeline direkt...", "info");
            startAPIPipeline();
        }
    }, 4000);

    ws.onmessage = (event) => {
        try {
            const data = JSON.parse(event.data);
            updateProgress(data);
        } catch (e) {
            console.warn('[WebSocket] Nachricht konnte nicht geparst werden:', event.data, e);
        }
    };

    ws.onclose = () => {
        console.log("[WebSocket] Pipeline-Verbindung geschlossen.");
    };

    ws.onerror = (err) => {
        console.error("[WebSocket] Fehler beim Verbindungsaufbau:", err);
        appendLog("FastAPI-Server antwortet nicht. Bitte stelle sicher, dass start.bat läuft und das Terminal aktiv ist!", "error");
        clearTimeout(connectionTimeout);
        state.searchRunning = false;
        // Ohne Echtzeit-Kanal kann der Banner keinen Fortschritt zeigen → ehrlich melden.
        setBgSearchDone(false, "Echtzeit-Verbindung fehlgeschlagen. Die Suche läuft evtl. weiter — Seite später neu laden.");
        showToast("Keine Echtzeit-Verbindung zum Server. Läuft start.bat?", "error");
        startAPIPipeline();
    };

    async function startAPIPipeline() {
        if (wsConnected) return; // Bereits über onopen gestartet
        
        const formData = new FormData();
        formData.append("city", city || "Remote");
        formData.append("radius_km", radius);
        formData.append("industry", industry);
        formData.append("profession", profession);
        formData.append("work_model", workModel);
        formData.append("skills", JSON.stringify(state.onboardingSkills));
        formData.append("clear_previous", clearPrevious);

        try {
            const response = await apiFetch(`${API_BASE}/api/onboarding`, {
                method: "POST",
                body: formData
            });
            const data = await response.json();
            // task_id aus der RESPONSE pinnen, BEVOR Events verarbeitet werden (rel-1).
            // updateProgress verwirft jedes Event mit abweichender task_id.
            state.activeTaskId = data.task_id;
        } catch (e) {
            appendLog(`Kritischer API-Verbindungsfehler: ${e.message}. Läuft der Backend-Server auf Port 8000?`, "error");
        }
    }

    ws.onopen = async () => {
        console.log("[WebSocket] Verbindung hergestellt. Starte API Onboarding...");
        wsConnected = true;
        clearTimeout(connectionTimeout);
        
        const formData = new FormData();
        formData.append("city", city || "Remote");
        formData.append("radius_km", radius);
        formData.append("industry", industry);
        formData.append("profession", profession);
        formData.append("work_model", workModel);
        formData.append("skills", JSON.stringify(state.onboardingSkills));
        formData.append("clear_previous", clearPrevious);

        try {
            const response = await apiFetch(`${API_BASE}/api/onboarding`, {
                method: "POST",
                body: formData
            });
            const data = await response.json();
            // task_id aus der RESPONSE pinnen, BEVOR Events verarbeitet werden (rel-1).
            // updateProgress verwirft jedes Event mit abweichender task_id.
            state.activeTaskId = data.task_id;
        } catch (e) {
            appendLog(`Kritischer API-Verbindungsfehler: ${e.message}`, "error");
        }
    };
}

/**
 * Appends a styled log line to the terminal output panel, auto-scrolling to the bottom.
 * @param {string} message - The log message text.
 * @param {('info'|'success'|'error')} [type='info'] - The log line visual style.
 * @returns {void}
 */
function appendLog(message, type = "info") {
    const logBox = document.getElementById("terminal-body");
    if (!logBox) return;
    
    const div = document.createElement("div");
    div.className = `log-line ${type}`;
    div.innerText = message;
    logBox.appendChild(div);
    logBox.scrollTop = logBox.scrollHeight;
}

/**
 * Processes real-time progress updates from the WebSocket, updating the progress bar,
 * logging messages, and transitioning to the dashboard upon completion.
 * @param {Object} data - The progress payload from the WebSocket.
 * @param {string} data.task_id - The identifier for the running task.
 * @param {number} data.progress - The completion percentage (0-100).
 * @param {string} data.step - The current pipeline step name.
 * @param {string} data.message - The human-readable progress message.
 * @returns {void}
 */
function updateProgress(data) {
    // fe-1: Ist der Auth-Screen aktiv (keine eingeloggte Session sichtbar), darf ein
    // verspätet eintreffendes Event nie in die Auth-/Folge-Nutzer-Ansicht rendern.
    const authScreen = document.getElementById("auth-screen");
    if (authScreen && authScreen.classList.contains("active")) return;

    // rel-1: KEINE Null-Adoption mehr. activeTaskId wird aus der /api/onboarding-RESPONSE
    // gepinnt. Jedes Event mit abweichender (oder vor dem Pinnen eintreffender) task_id
    // wird verworfen; früh verpasste Jobs holt der finale 'completed'-fetchJobs-Reconcile nach.
    if (state.activeTaskId === null || data.task_id !== state.activeTaskId) {
        return;
    }

    // U6/R11: Einströmende Treffer noch WÄHREND des Laufs ans Dashboard hängen,
    // statt erst bei `completed` alles auf einmal nachzuladen. Das Event ist pro
    // Nutzer geroutet (Backend, U3) — der Client sieht nie fremde job_scored-Events.
    if (data.type === "job_scored" && data.job) {
        appendStreamedJob(data.job);
        return;
    }

    const fill = document.getElementById("search-progress-fill");
    const percentText = document.getElementById("search-progress-percent");
    
    if (fill && percentText) {
        fill.style.width = `${data.progress}%`;
        percentText.innerText = `${data.progress}%`;
    }

    // Hintergrund-Banner im Dashboard aktualisieren
    if (data.step !== "completed" && data.step !== "failed") {
        updateBgSearchBanner(data.progress, data.message);
    }

    // Log in Terminal ausgeben
    let logType = "info";
    if (data.step === "completed") logType = "success";
    if (data.step === "failed") logType = "error";

    appendLog(data.message, logType);

    // Zwischen-Qualitätswarnung als dezenter Hinweis
    if (data.step === "quality_warning") {
        showToast(data.message, "info");
    }

    // Suche beendet: Daten nachladen, Dashboard aktualisieren, benachrichtigen
    if (data.step === "completed") {
        state.searchRunning = false;
        setBgSearchDone(true, data.message);
        notifyUser("JobRadar – Suche fertig", data.message || "Deine Suche ist abgeschlossen.", "success");
        // Bleibender Report (verschwindet nicht wie Banner/Toast).
        renderSearchReport(true, data.message, data.stats);
        setTimeout(async () => {
            await fetchJobs();
            await fetchUserProfile();
            // Aktuell sichtbaren Tab neu rendern, damit die Ergebnisse erscheinen
            switchTab(state.activeTab || TABS.DASHBOARD);
        }, 800);
        state.activeTaskId = null;
    } else if (data.step === "failed") {
        state.searchRunning = false;
        setBgSearchDone(false, data.message);
        notifyUser("JobRadar – Suche fehlgeschlagen", data.message || "Bei der Suche ist ein Fehler aufgetreten.", "error");
        renderSearchReport(false, data.message, data.stats);
        state.activeTaskId = null;
    }
}

/**
 * Appends a single streamed `job_scored` result to the dashboard live, before the
 * run finishes (U6/R11). De-dupes by URL so a re-scored job (backend upsert on
 * (user_id, url)) updates in place instead of duplicating. The `completed` handler
 * later runs the authoritative fetchJobs() reconcile (sort/dedupe/freshness).
 * @param {Object} job - The lightweight job payload from the job_scored event.
 * @returns {void}
 */
function appendStreamedJob(job) {
    if (!job || !job.url) return;

    // fe-1: Während der Auth-Screen aktiv ist (kein eingeloggter Nutzer sichtbar) keine
    // Jobs rendern — so kann ein verspätetes Event nie in die Auth-/Folge-Nutzer-Ansicht.
    const authScreen = document.getElementById("auth-screen");
    if (authScreen && authScreen.classList.contains("active")) return;

    // Auf eine vorhandene (Teil-)Karte mit gleicher URL prüfen → aktualisieren.
    const idx = state.jobs.findIndex(j => j.url === job.url);
    const merged = {
        // Default-Felder, damit Renderer (Screener/Kanban/Dashboard) nicht auf
        // fehlende Werte stolpern; das finale fetchJobs() füllt den Rest nach.
        // fe-3: id ist nur Fallback — die echte persistierte job.id aus dem Payload
        // (via ...job) überschreibt diesen Default, damit Zeilen-Aktionen
        // (openModal/changeJobStatus/Drag) den richtigen Job treffen.
        id: null,
        company_city: "",
        created_at: new Date().toISOString(),
        fit_score: 0,
        // U4: dieselbe Vermittler-Demotion wie der finale fetchJobs-Reconcile, damit ein
        // Zeitarbeit-Treffer schon live korrekt einsortiert ist (nicht erst nach Abschluss).
        display_score: Math.max(0, (job.fit_score || 0) - (job.is_staffing ? 15 : 0)),
        source_count: 1,
        freshness_factor: 1.0,
        ...(idx >= 0 ? state.jobs[idx] : {}),
        ...job,
    };

    // fe-3: Echte id absichern. Bevorzuge eine vorhandene id aus dem Payload; sonst eine
    // schon zuvor erfasste id der bestehenden Karte. Nur als Fallback null — ein späteres
    // Event ohne/mit null-id darf eine bereits gültige id nicht überschreiben.
    if (job.id == null && idx >= 0 && state.jobs[idx] && state.jobs[idx].id != null) {
        merged.id = state.jobs[idx].id;
    }

    if (idx >= 0) {
        state.jobs[idx] = merged;
    } else {
        state.jobs.push(merged);
    }

    // Nur den aktuell sichtbaren Tab neu zeichnen — günstig und live.
    if (state.activeTab === TABS.DASHBOARD) renderDashboard();
    else if (state.activeTab === TABS.SCREENER) renderScreener();
    else if (state.activeTab === TABS.KANBAN) renderKanban();
}

// --- API DATA FETCHING ---

/**
 * Fetches all jobs from the API with the current search filters applied,
 * performs local filtering (company, city), sorts results, and updates the global state.
 * Falls back to client-side filtering of cached jobs if the backend is unreachable.
 * @returns {Promise<void>}
 */
async function fetchJobs() {
    let url = `${API_BASE}/api/jobs?min_score=${state.searchFilters.minScore}&limit=500&offset=0`;
    if (state.searchFilters.query) url += `&q=${encodeURIComponent(state.searchFilters.query)}`;
    if (state.searchFilters.status) url += `&status=${state.searchFilters.status}`;

    let allJobs = null;

    try {
        const response = await apiFetch(url);
        allJobs = await response.json();
        // Backend erreichbar: Offline-Banner entfernen falls vorhanden
        const offlineBanner = document.getElementById('offline-banner');
        if (offlineBanner) offlineBanner.remove();
    } catch (e) {
        console.warn("[JobRadar] Backend nicht erreichbar, nutze lokalen Cache für Suche:", e.message);
        
        // Offline-Fallback: Lokale Client-Side-Suche auf gecachten Jobs
        if (state._cachedAllJobs && state._cachedAllJobs.length > 0) {
            allJobs = state._cachedAllJobs.filter(j => {
                // Min-Score Filter
                if ((j.fit_score || 0) < state.searchFilters.minScore) return false;
                // Status Filter
                if (state.searchFilters.status && j.status !== state.searchFilters.status) return false;
                // Textsuche (lokal, case-insensitive)
                if (state.searchFilters.query) {
                    const q = state.searchFilters.query.toLowerCase();
                    const searchable = `${j.title || ''} ${j.company_name || ''} ${j.raw_text || ''}`.toLowerCase();
                    if (!searchable.includes(q)) return false;
                }
                return true;
            });
            
            // Offline-Banner anzeigen
            if (!document.getElementById('offline-banner')) {
                const banner = document.createElement('div');
                banner.id = 'offline-banner';
                banner.style.cssText = 'position:fixed;bottom:16px;left:50%;transform:translateX(-50%);background:rgba(255,160,0,0.15);border:1px solid rgba(255,160,0,0.4);color:#ffa000;padding:8px 20px;border-radius:8px;font-size:0.8rem;z-index:9999;backdrop-filter:blur(10px);';
                banner.innerHTML = '⚡ Offline-Modus: Suche läuft lokal auf gecachten Daten';
                document.body.appendChild(banner);
            }
        } else {
            // Kein Cache vorhanden: state.jobs unverändert lassen
            return;
        }
    }
    
    if (allJobs === null) return;
    
    // Vollständigen ungefilterter Datensatz für Offline-Cache merken
    if (!state.searchFilters.query && !state.searchFilters.status && state.searchFilters.minScore === 0) {
        state._cachedAllJobs = allJobs;
    }
    
    // Lokale Filter anwenden
    if (state.searchFilters.company) {
        const compLower = state.searchFilters.company.toLowerCase();
        allJobs = allJobs.filter(j => j.company_name && j.company_name.toLowerCase().includes(compLower));
    }
    
    if (state.searchFilters.city) {
        const cityLower = state.searchFilters.city.toLowerCase();
        allJobs = allJobs.filter(j => j.company_city && j.company_city.toLowerCase().includes(cityLower));
    }
    
    // Sortierung anwenden
    if (state.searchFilters.sort === "display_score_desc") {
        allJobs.sort((a, b) => (b.display_score || 0) - (a.display_score || 0));
    } else if (state.searchFilters.sort === "score_desc") {
        allJobs.sort((a, b) => (b.fit_score || 0) - (a.fit_score || 0));
    } else if (state.searchFilters.sort === "date_desc") {
        allJobs.sort((a, b) => new Date(b.created_at || 0) - new Date(a.created_at || 0));
    } else if (state.searchFilters.sort === "company_asc") {
        allJobs.sort((a, b) => (a.company_name || "").localeCompare(b.company_name || ""));
    } else if (state.searchFilters.sort === "title_asc") {
        allJobs.sort((a, b) => (a.title || "").localeCompare(b.title || ""));
    }
    
    state.jobs = allJobs;
}


/**
 * Fetches the user profile from the API and updates the sidebar profile badge.
 * @returns {Promise<void>}
 */
async function fetchUserProfile() {
    try {
        const response = await apiFetch(`${API_BASE}/api/user-profile`);
        const data = await response.json();
        if (data.profile) {
            state.userProfile = data.profile;
            fillProfileFields();
        }
    } catch (e) {
        console.error("Fehler beim Abrufen des Benutzerprofils:", e);
    }
}

/**
 * Updates a job's application status via the API and re-renders the currently active tab.
 * @param {number|string} jobId - The unique identifier of the job to update.
 * @param {string} newStatus - The new status value (use STATUS constants).
 * @returns {Promise<void>}
 */
async function changeJobStatus(jobId, newStatus) {
    // fe-3: Null/NaN-id darf nie ein Status-Update am falschen/keinem Job auslösen.
    if (jobId == null || jobId === 'null' || (typeof jobId === 'number' && Number.isNaN(jobId))) return;
    const job = state.jobs.find(j => String(j.id) === String(jobId));
    if (!job) return;
    const prevStatus = job.status;
    if (prevStatus === newStatus) return;

    // Optimistisch verschieben: die Karte landet SOFORT in der Zielspalte (kein
    // Warten auf den Server, kein „springt zurück" bei langsamer Antwort).
    job.status = newStatus;
    renderKanban();

    try {
        const response = await apiFetch(`${API_BASE}/api/jobs/${jobId}/status?status=${newStatus}`, {
            method: "PUT"
        });
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        // Erfolg: auch die übrigen aktiven Ansichten aktualisieren.
        if (state.activeTab === TABS.SCREENER) renderScreener();
        if (state.activeTab === TABS.DASHBOARD) renderDashboard();
    } catch (e) {
        // Fehlschlag NICHT verschlucken: zurücksetzen + sichtbarer Hinweis.
        job.status = prevStatus;
        renderKanban();
        console.error("Status-Update fehlgeschlagen:", e);
        alert("Status konnte nicht gespeichert werden – bist du noch eingeloggt? (Details in der Browser-Konsole)");
    }
}

// --- RENDER DYNAMICS ---

/**
 * Renders the dashboard view with aggregate statistics (total jobs, average score,
 * unique companies) and the top job recommendations list.
 * @returns {void}
 */
function renderDashboard() {
    const totalJobs = state.jobs.length;
    const avgScore = totalJobs > 0 
        ? Math.round(state.jobs.reduce((acc, j) => acc + j.fit_score, 0) / totalJobs) 
        : 0;
    
    // Zähle gescannte KMUs (einzigartige Firmen-IDs)
    const uniqueCompanies = new Set(state.jobs.map(j => j.company_id)).size;
    
    const statTotalEl = document.getElementById("stat-total-jobs");
    const statAvgEl = document.getElementById("stat-avg-score");
    const statCompEl = document.getElementById("stat-total-companies");

    if (statTotalEl) statTotalEl.innerText = totalJobs;
    if (statAvgEl) statAvgEl.innerText = `${avgScore}%`;
    if (statCompEl) statCompEl.innerText = uniqueCompanies;
    
    // Top-Empfehlungen zeichnen (Fit-Score >= 75)
    const recsList = document.getElementById("recommendations-list");
    if (!recsList) return;
    recsList.innerHTML = "";
    
    const topJobs = [...state.jobs].filter(j => j.fit_score >= 75).slice(0, 3);
    
    if (topJobs.length === 0) {
        // Während eine Suche im Hintergrund läuft: nicht "nichts gefunden" suggerieren
        if (state.searchRunning) {
            recsList.innerHTML = '<p class="text-muted text-center py-4"><i data-lucide="radar" class="spin" style="width:16px;height:16px;vertical-align:middle;"></i> Suche läuft – passende Stellen erscheinen hier automatisch, sobald sie gefunden sind…</p>';
            if (window.lucide) lucide.createIcons();
        } else {
            recsList.innerHTML = '<p class="text-muted text-center py-4">Aktuell keine herausragenden Job-Empfehlungen vorhanden. Erhöhe deine Suchreichweite!</p>';
        }
        return;
    }
    
    topJobs.forEach(job => {
        const div = document.createElement("div");
        div.className = "rec-card";
        div.onclick = () => {
            openJobUrl(job.url);
        };
        
        const isHigh = job.fit_score >= 85 ? "high-match" : "";
        
        div.innerHTML = `
            <div class="rec-main">
                <div class="rec-badge-score ${isHigh}">${job.fit_score}%</div>
                <div class="rec-details">
                    <h3>${escapeHtml(job.title)}${sourceBadge(job.source)}${staffingBadge(job.is_staffing)}</h3>
                    <p>${escapeHtml(job.company_name)} &bull; ${escapeHtml(job.company_city)}</p>
                </div>
            </div>
            <div class="rec-actions" style="margin-left: auto; display: flex; align-items: center; gap: 12px; z-index: 10;">
                <button class="action-btn rec-eye-btn" title="KI-Analyse ansehen" style="background: rgba(255,255,255,0.05); border: 1px solid rgba(255,255,255,0.1); border-radius: 6px; padding: 6px; cursor: pointer;">
                    <i data-lucide="eye" style="width: 16px; height: 16px; color: var(--text-main);"></i>
                </button>
                <i data-lucide="external-link" class="text-muted" style="width: 16px; height: 16px;"></i>
            </div>
        `;
        
        // Event-Listener für den Info-Auge-Button programmatisch binden und Klick-Propagierung stoppen
        const eyeBtn = div.querySelector(".rec-eye-btn");
        if (eyeBtn) {
            eyeBtn.onclick = (e) => {
                e.stopPropagation();
                openModal(job.id);
            };
        }
        
        recsList.appendChild(div);
    });
    
    lucide.createIcons();

    // Dynamische Timeline aktualisieren
    renderActivityTimeline();
}

/**
 * Renders the job screener table view with all filtered jobs,
 * including status toggle buttons and action controls per row.
 * @returns {void}
 */
function renderScreener() {
    const tbody = document.getElementById("jobs-table-body");
    if (!tbody) return;
    tbody.innerHTML = "";
    
    if (state.jobs.length === 0) {
        tbody.innerHTML = '<tr><td colspan="7" class="text-center text-muted py-4">Keine passenden Stellen gefunden. Passe deine Suchfilter an.</td></tr>';
        return;
    }
    
    state.jobs.forEach(job => {
        const tr = document.createElement("tr");
        tr.style.cursor = "pointer";
        tr.onclick = (e) => {
            // Öffne Stellen-URL direkt im neuen Tab, wenn nicht auf die Aktionsschaltflächen geklickt wurde
            if (!e.target.closest(".action-row") && !e.target.closest("button")) {
                if (!openJobUrl(job.url)) {
                    openModal(job.id);
                }
            }
        };

        const dateFormatted = new Date(job.created_at).toLocaleDateString("de-DE");
        const scoreClass = job.fit_score >= 80 ? "high" : "";
        const freshnessLabel = job.freshness_factor >= 1.0 ? "🟢" : job.freshness_factor >= 0.6 ? "🟡" : "🔴";
        const confirmedBadge = job.source_count >= 2
            ? `<span title="${job.source_count} Quellen bestätigt" style="font-size:0.7rem;color:var(--success);margin-left:4px;">✓×${job.source_count}</span>`
            : "";
        const originBadge = sourceBadge(job.source) + staffingBadge(job.is_staffing);
        const salaryText = job.salary_min
            ? (job.salary_max
                ? `${Math.round(job.salary_min / 1000)}–${Math.round(job.salary_max / 1000)}k €`
                : `ab ${Math.round(job.salary_min / 1000)}k €`)
            : "";
        
        // Haken-Status-Schaltfläche (Checkbox-Verhalten)
        const isApplied = job.status === STATUS.APPLIED;
        const toggleBtn = isApplied
            ? `<button class="action-btn success-btn" onclick="changeJobStatus(${job.id}, '${STATUS.NEW}')" title="Als 'Neu' markieren">
                   <i data-lucide="check-square" style="width: 16px; height: 16px; color: var(--success);"></i>
               </button>`
            : `<button class="action-btn" onclick="changeJobStatus(${job.id}, '${STATUS.APPLIED}')" title="Als 'Beworben' markieren">
                   <i data-lucide="square" style="width: 16px; height: 16px;"></i>
               </button>`;
        
        tr.innerHTML = `
            <td><strong>${escapeHtml(job.title)}</strong>${confirmedBadge}${originBadge}</td>
            <td>${escapeHtml(job.company_name)}</td>
            <td>${escapeHtml(job.company_city)}</td>
            <td>
                <span class="badge-score-inline ${scoreClass}">${job.fit_score}%</span>
            </td>
            <td>${salaryText ? `<span style="font-size:0.8rem;color:var(--success);">${salaryText}</span>` : '–'}</td>
            <td>${freshnessLabel} ${dateFormatted}</td>
            <td class="action-row">
                <button class="action-btn" onclick="openModal(${job.id})" title="Details ansehen">
                    <i data-lucide="eye" style="width: 16px; height: 16px;"></i>
                </button>
                ${toggleBtn}
            </td>
        `;
        tbody.appendChild(tr);
    });
    
    lucide.createIcons();
}

// --- KANBAN BOARD SYSTEM (WITH NATIVE HTML5 DRAG & DROP) ---

/**
 * Renders the Kanban board by distributing jobs into status columns
 * (new, applied, interviewing, rejected) with draggable card elements.
 * @returns {void}
 */
function renderKanban() {
    const columns = [STATUS.NEW, STATUS.APPLIED, STATUS.INTERVIEWING, STATUS.REJECTED];
    
    columns.forEach(col => {
        const colContainer = document.getElementById(`cards-${col}`);
        const badge = document.getElementById(`badge-${col}`);
        if (!colContainer || !badge) return;
        colContainer.innerHTML = "";
        
        const filtered = state.jobs.filter(j => j.status === col);
        badge.innerText = filtered.length;
        
        filtered.forEach(job => {
            const card = document.createElement("div");
            card.className = "kanban-card";
            card.draggable = true;
            card.ondragstart = (e) => handleDragStart(e, job.id);
            
            card.innerHTML = `
                <h4>${escapeHtml(job.title)}</h4>
                <p>${escapeHtml(job.company_name)}</p>
                <div class="kanban-card-footer">
                    <span class="badge-score-inline ${job.fit_score >= 80 ? 'high' : ''}">${job.fit_score}% Match</span>
                    <button class="action-btn" onclick="openModal(${job.id})">
                        <i data-lucide="eye" style="width: 14px; height: 14px;"></i>
                    </button>
                </div>
            `;
            colContainer.appendChild(card);
        });
    });
    
    lucide.createIcons();
}

/**
 * Handles the dragstart event for Kanban cards, storing the job ID in the data transfer.
 * @param {DragEvent} e - The native drag event.
 * @param {number|string} jobId - The unique identifier of the dragged job.
 * @returns {void}
 */
function handleDragStart(e, jobId) {
    // fe-3: Karten mit null/NaN-id (z.B. noch unvollständig gestreamt) nicht ziehbar —
    // sonst landet ein leerer/falscher Wert im DataTransfer und der Drop trifft daneben.
    if (jobId == null || jobId === 'null' || (typeof jobId === 'number' && Number.isNaN(jobId))) {
        e.preventDefault();
        return;
    }
    e.dataTransfer.setData("text/plain", String(jobId)); // DataTransfer erwartet String
    e.dataTransfer.effectAllowed = "move";
    // Visuelles Feedback: Quell-Karte dimmen
    if (e.target.classList) e.target.classList.add('dragging');
}

/**
 * Prevents the default browser behavior to allow dropping on Kanban columns.
 * Adds visual drag-over feedback to the drop target.
 * @param {DragEvent} e - The native dragover event.
 * @returns {void}
 */
function allowDrop(e) {
    e.preventDefault();
    // dropEffect explizit setzen — sonst lehnen manche Browser den Drop ab,
    // obwohl effectAllowed="move" gesetzt ist (Karte „springt zurück").
    if (e.dataTransfer) e.dataTransfer.dropEffect = "move";
    const cards = e.currentTarget;
    if (cards && !cards.classList.contains('drag-over')) {
        cards.classList.add('drag-over');
    }
}

/**
 * Handles the dragleave event to remove visual feedback when drag exits a Kanban column.
 * @param {DragEvent} e - The native dragleave event.
 * @returns {void}
 */
function handleDragLeave(e) {
    const cards = e.currentTarget;
    if (cards) {
        cards.classList.remove('drag-over');
    }
}

/**
 * Handles the drop event on a Kanban column, updating the dropped job's status.
 * @param {DragEvent} e - The native drop event.
 * @param {string} targetStatus - The status of the target column (use STATUS constants).
 * @returns {void}
 */
function handleDrop(e, targetStatus) {
    e.preventDefault();
    // Entferne Drag-Over-Feedback von allen Spalten
    document.querySelectorAll('.kanban-cards').forEach(c => c.classList.remove('drag-over'));
    document.querySelectorAll('.kanban-card.dragging').forEach(c => c.classList.remove('dragging'));
    // fe-3: id robust parsen und null/NaN abfangen, bevor ein Status-Update am
    // falschen/keinem Job ausgelöst wird.
    const raw = e.dataTransfer.getData("text/plain");
    const jobId = parseInt(raw, 10);
    if (raw === "" || raw === "null" || Number.isNaN(jobId)) return;
    changeJobStatus(jobId, targetStatus);
}

// --- MEIN PROFIL PORTAL PANEL ---

/**
 * Renders the profile tab skills tags.
 */
function renderProfileTab() {
    renderProfileSkills();
}

/**
 * Prefills all profile form fields from state.userProfile data.
 */
function fillProfileFields() {
    if (!state.userProfile) return;
    
    // UI Profil Badge aktualisieren
    const profileNameEl = document.getElementById("profile-name");
    if (profileNameEl) {
        profileNameEl.innerText = state.userProfile.name || state.userProfile.profession || "Kandidat";
    }

    // Header KI-Fokus Filter vorbefüllen, falls leer
    const roleFilter = document.getElementById("target-role-filter");
    if (roleFilter && !roleFilter.value) {
        roleFilter.value = state.userProfile.profession || "";
    }

    // Onboarding-Skills syncen, falls vorhanden
    if (state.onboardingSkills.length === 0) {
        state.onboardingSkills = state.userProfile.skills || [];
        renderOnboardingSkills();
    }

    // Profil-Formularfelder befüllen
    const nameInput = document.getElementById("profile-name-input");
    const emailInput = document.getElementById("profile-email-input");
    const professionInput = document.getElementById("profile-profession-input");
    const cityInput = document.getElementById("profile-city-input");
    const radiusInput = document.getElementById("profile-radius-input");
    const workModelSelect = document.getElementById("profile-workmodel-select");
    const experienceSelect = document.getElementById("profile-experience-select");
    const prioritiesInput = document.getElementById("profile-priorities-input");

    if (nameInput) nameInput.value = state.userProfile.name || "";
    if (emailInput) emailInput.value = state.userProfile.email || "";
    if (professionInput) professionInput.value = state.userProfile.profession || state.userProfile.target_roles?.[0] || "";
    if (cityInput) cityInput.value = state.userProfile.locations?.[0] || "";
    if (radiusInput) radiusInput.value = state.userProfile.radius_km || 25;
    if (workModelSelect) workModelSelect.value = state.userProfile.work_model || "remote";
    if (experienceSelect) experienceSelect.value = state.userProfile.experience_level || "";
    if (prioritiesInput) prioritiesInput.value = state.userProfile.priorities_text || "";

    state.profileSkills = state.userProfile.skills || [];
    renderProfileSkills();
}

/**
 * Sends the manual profile updates to the backend API.
 * Triggers fit-scores recalculation for all stored jobs in real-time.
 */
async function saveUserProfile() {
    const nameInput = document.getElementById("profile-name-input");
    const emailInput = document.getElementById("profile-email-input");
    const professionInput = document.getElementById("profile-profession-input");
    const cityInput = document.getElementById("profile-city-input");
    const radiusInput = document.getElementById("profile-radius-input");
    const workModelSelect = document.getElementById("profile-workmodel-select");
    const experienceSelect = document.getElementById("profile-experience-select");
    const prioritiesInput = document.getElementById("profile-priorities-input");
    const saveBtn = document.getElementById("btn-save-profile");

    const payload = {
        name: nameInput ? nameInput.value.trim() : "",
        email: emailInput ? emailInput.value.trim() : "",
        profession: professionInput ? professionInput.value.trim() : "",
        city: cityInput ? cityInput.value.trim() : "",
        radius_km: radiusInput ? parseInt(radiusInput.value) : 25,
        work_model: workModelSelect ? workModelSelect.value : "remote",
        skills: state.profileSkills,
        languages: state.userProfile?.languages || ["Deutsch"],
        experience_summary: state.userProfile?.experience_summary || "",
        experience_level: experienceSelect ? experienceSelect.value : "",
        // Clientseitig auf 500 Zeichen begrenzt; serverseitig erneut hart gekappt (U4)
        priorities_text: prioritiesInput ? prioritiesInput.value.trim().slice(0, 500) : ""
    };

    if (saveBtn) {
        saveBtn.disabled = true;
        saveBtn.innerHTML = '<i data-lucide="refresh-cw" class="spin" style="width: 14px; height: 14px;"></i> <span>Berechne Scores neu...</span>';
        lucide.createIcons();
    }

    try {
        const response = await apiFetch(`${API_BASE}/api/user-profile`, {
            method: "POST",
            headers: {
                "Content-Type": "application/json"
            },
            body: JSON.stringify(payload)
        });

        if (!response.ok) {
            throw new Error("Fehler beim Speichern des Profils.");
        }

        const data = await response.json();
        state.userProfile = data.profile;
        
        // Onboarding-Skills syncen
        state.onboardingSkills = [...state.profileSkills];
        renderOnboardingSkills();
        
        // Felder neu befüllen
        fillProfileFields();

        // Jobs neu laden und aktuellen Tab aktualisieren
        await fetchJobs();
        switchTab(state.activeTab);

        showToast("Profil erfolgreich gespeichert und alle Job Fit-Scores neu berechnet!", "success");
    } catch (e) {
        console.error(e);
        showToast("Fehler beim Speichern des Profils: " + e.message, "error");
    } finally {
        if (saveBtn) {
            saveBtn.disabled = false;
            saveBtn.innerHTML = '<i data-lucide="save"></i> <span>Änderungen speichern & Scores anpassen</span>';
            lucide.createIcons();
        }
    }
}

// --- FILTER & GLOBAL SEARCH EVENTS ---

/**
 * Handles real-time global search input, re-fetching and re-rendering filtered jobs.
 * @param {string} val - The current search query string.
 * @returns {Promise<void>}
 */
async function handleGlobalSearch(val) {
    state.searchFilters.query = val;
    await fetchJobs();
    if (state.activeTab === TABS.SCREENER) renderScreener();
    if (state.activeTab === TABS.DASHBOARD) renderDashboard();
    if (state.activeTab === TABS.KANBAN) renderKanban();
}

/**
 * Handles the minimum fit-score range slider, updating the filter label and re-fetching jobs.
 * @param {string} val - The new minimum score value from the range input.
 * @returns {Promise<void>}
 */
async function handleScoreFilter(val) {
    const scoreValEl = document.getElementById("filter-score-val");
    if (scoreValEl) scoreValEl.innerText = val;
    state.searchFilters.minScore = parseInt(val);
    await fetchJobs();
    renderScreener();
}

/**
 * Handles the status dropdown filter change, re-fetching and re-rendering the screener.
 * @param {string} val - The selected status filter value.
 * @returns {Promise<void>}
 */
async function handleStatusFilter(val) {
    state.searchFilters.status = val;
    await fetchJobs();
    renderScreener();
}

/**
 * Handles the company text filter input, re-fetching and re-rendering the screener.
 * @param {string} val - The company name filter string.
 * @returns {Promise<void>}
 */
function handleCompanyFilter(val) {
    state.searchFilters.company = val;
    applyLocalFiltersAndRender();
}

/**
 * Handles the city text filter input. Client-side only — no API call needed.
 * @param {string} val - The city name filter string.
 */
function handleCityFilter(val) {
    state.searchFilters.city = val;
    applyLocalFiltersAndRender();
}

/**
 * Handles the sort dropdown change. Client-side only — no API call needed.
 * @param {string} val - The selected sort order value.
 */
function handleSortFilter(val) {
    state.searchFilters.sort = val;
    applyLocalFiltersAndRender();
}

/**
 * Applies company/city/sort filters on the cached job list and re-renders.
 * Used for filters that don't need a server round-trip.
 */
function applyLocalFiltersAndRender() {
    if (!state._cachedAllJobs) return;
    let jobs = [...state._cachedAllJobs];

    if (state.searchFilters.minScore > 0)
        jobs = jobs.filter(j => (j.fit_score || 0) >= state.searchFilters.minScore);
    if (state.searchFilters.status)
        jobs = jobs.filter(j => j.status === state.searchFilters.status);
    if (state.searchFilters.company) {
        const c = state.searchFilters.company.toLowerCase();
        jobs = jobs.filter(j => j.company_name && j.company_name.toLowerCase().includes(c));
    }
    if (state.searchFilters.city) {
        const c = state.searchFilters.city.toLowerCase();
        jobs = jobs.filter(j => j.company_city && j.company_city.toLowerCase().includes(c));
    }

    if (state.searchFilters.sort === "display_score_desc")
        jobs.sort((a, b) => (b.display_score || 0) - (a.display_score || 0));
    else if (state.searchFilters.sort === "score_desc")
        jobs.sort((a, b) => (b.fit_score || 0) - (a.fit_score || 0));
    else if (state.searchFilters.sort === "date_desc")
        jobs.sort((a, b) => new Date(b.created_at || 0) - new Date(a.created_at || 0));
    else if (state.searchFilters.sort === "company_asc")
        jobs.sort((a, b) => (a.company_name || "").localeCompare(b.company_name || ""));
    else if (state.searchFilters.sort === "title_asc")
        jobs.sort((a, b) => (a.title || "").localeCompare(b.title || ""));

    state.jobs = jobs;
    renderScreener();
}

// --- DETAIL MODAL CONTROL ---

/**
 * Opens the job detail modal for the specified job, populating all fields
 * including title, company info, fit score, pros/cons analysis, and red flags.
 * @param {number|string} jobId - The unique identifier of the job to display.
 * @returns {void}
 */
function openModal(jobId) {
    // fe-3: Null/NaN-id darf nie auf einen (falschen) Job wirken.
    if (jobId == null || jobId === 'null' || (typeof jobId === 'number' && Number.isNaN(jobId))) return;
    const job = state.jobs.find(j => String(j.id) === String(jobId));
    if (!job) return;
    
    state.selectedJob = job;
    
    const titleEl = document.getElementById("modal-job-title");
    const companyEl = document.getElementById("modal-company-name");
    const locationEl = document.getElementById("modal-company-location");
    const fitScoreEl = document.getElementById("modal-fit-score");
    const rawTextEl = document.getElementById("modal-raw-text");

    if (titleEl) titleEl.innerText = job.title;
    if (companyEl) companyEl.innerText = job.company_name;
    if (locationEl) locationEl.innerText = job.company_city;
    if (fitScoreEl) fitScoreEl.innerText = job.fit_score;
    if (rawTextEl) rawTextEl.innerText = job.raw_text;
    
    // Website-Link setzen
    const webBtn = document.getElementById("modal-website-link");
    if (webBtn) {
        const website = safeUrl(job.company_website);
        if (website) {
            webBtn.href = website;
            webBtn.classList.remove("hidden");
        } else {
            webBtn.href = "#";
            webBtn.classList.add("hidden");
        }
    }

    // Pros/Cons rendern
    const prosList = document.getElementById("modal-pros-list");
    const consList = document.getElementById("modal-cons-list");

    if (prosList) {
        prosList.innerHTML = "";
        const pros = job.matching_reasons.pros || [];
        if (pros.length === 0) {
            prosList.innerHTML = '<li>Gute Übereinstimmung mit deinem Kriterienprofil.</li>';
        } else {
            pros.forEach(p => {
                const li = document.createElement("li");
                li.innerText = p;
                prosList.appendChild(li);
            });
        }
    }

    if (consList) {
        consList.innerHTML = "";
        const cons = job.matching_reasons.cons || [];
        if (cons.length === 0) {
            consList.innerHTML = '<li>Keine signifikanten Lücken festgestellt.</li>';
        } else {
            cons.forEach(c => {
                const li = document.createElement("li");
                li.innerText = c;
                consList.appendChild(li);
            });
        }
    }

    // Red flags rendern
    const rFlagsContainer = document.getElementById("modal-red-flags-container");
    const rFlagsList = document.getElementById("modal-red-flags-list");
    const redFlags = job.matching_reasons.red_flags || [];

    if (rFlagsList) rFlagsList.innerHTML = "";
    
    if (rFlagsContainer) {
        if (redFlags.length === 0) {
            rFlagsContainer.classList.add("hidden");
        } else {
            rFlagsContainer.classList.remove("hidden");
            if (rFlagsList) {
                redFlags.forEach(rf => {
                    const li = document.createElement("li");
                    li.innerText = rf;
                    rFlagsList.appendChild(li);
                });
            }
        }
    }

    // Modal aktivieren
    const modal = document.getElementById("detail-modal");
    if (modal) modal.classList.add("active");
    lucide.createIcons();
}

/**
 * Closes the job detail modal by removing the active class.
 * @returns {void}
 */
function closeModal() {
    const modal = document.getElementById("detail-modal");
    if (modal) modal.classList.remove("active");
}

/**
 * Switches between tabs within the detail modal (e.g. KI-Analyse vs. Stellentext).
 * @param {Event} event - The click event from the tab button.
 * @param {string} contentId - The DOM id of the modal tab content to activate.
 * @returns {void}
 */
function switchModalTab(event, contentId) {
    // Buttons toggeln
    document.querySelectorAll(".modal-tab-btn").forEach(btn => btn.classList.remove("active"));
    event.currentTarget.classList.add("active");
    
    // Content-Bereiche toggeln
    document.querySelectorAll(".modal-tab-content").forEach(c => c.classList.remove("active"));
    const targetContent = document.getElementById(contentId);
    if (targetContent) targetContent.classList.add("active");
}


/**
 * Resets the entire application state and UI back to the onboarding screen,
 * clearing all jobs, selections, and form data.
 * @returns {void}
 */
function resetApp() {
    state.jobs = [];
    state.selectedJob = null;
    state.activeTaskId = null;

    const form = document.getElementById("onboarding-form");
    if (form) form.reset();

    const fileNameEl = document.getElementById("selected-file-name");
    if (fileNameEl) {
        fileNameEl.innerText = "Keine Datei ausgewählt";
        fileNameEl.style.color = "var(--text-muted)";
    }
    
    // Radio-Card Aktiv-Klassen auf Standard (Remote) zurücksetzen
    document.querySelectorAll(".radio-card").forEach(card => {
        card.classList.remove("active");
    });
    const defaultRadio = document.querySelector('input[name="work_model"][value="remote"]');
    if (defaultRadio) {
        const parentCard = defaultRadio.closest(".radio-card");
        if (parentCard) parentCard.classList.add("active");
        toggleLocationFields(defaultRadio);
    }
    
    showScreen("onboarding-screen");
}

// ==========================================================================
// DYNAMISCHE AKTIVITÄTS-TIMELINE
// ==========================================================================

/**
 * Renders a dynamic activity timeline based on actual job data,
 * replacing the hardcoded static timeline content.
 * @returns {void}
 */
function renderActivityTimeline() {
    const timeline = document.getElementById("activity-timeline");
    if (!timeline) return;
    timeline.innerHTML = "";

    const activities = [];

    // Zähle Status-basierte Aktivitäten
    const applied = state.jobs.filter(j => j.status === STATUS.APPLIED);
    const interviewing = state.jobs.filter(j => j.status === STATUS.INTERVIEWING);
    const rejected = state.jobs.filter(j => j.status === STATUS.REJECTED);
    const totalJobs = state.jobs.length;
    const highMatches = state.jobs.filter(j => j.fit_score >= 80);

    if (interviewing.length > 0) {
        activities.push({
            icon: "message-circle",
            title: `${interviewing.length} Gespräch${interviewing.length > 1 ? 'e' : ''} aktiv`,
            desc: interviewing.slice(0, 2).map(j => j.company_name || j.title).join(", ")
        });
    }

    if (applied.length > 0) {
        activities.push({
            icon: "send",
            title: `${applied.length} Bewerbung${applied.length > 1 ? 'en' : ''} versendet`,
            desc: applied.slice(0, 2).map(j => j.company_name || j.title).join(", ")
        });
    }

    if (highMatches.length > 0) {
        activities.push({
            icon: "star",
            title: `${highMatches.length} Top-Match${highMatches.length > 1 ? 'es' : ''}`,
            desc: `Stellen mit ≥80% Fit-Score gefunden`
        });
    }

    if (totalJobs > 0) {
        activities.push({
            icon: "search",
            title: `${totalJobs} Stellen analysiert`,
            desc: `Letzte Suche abgeschlossen`
        });
    }

    if (rejected.length > 0) {
        activities.push({
            icon: "x-circle",
            title: `${rejected.length} Absage${rejected.length > 1 ? 'n' : ''}`,
            desc: "Anti-Pattern-Learning aktiv"
        });
    }

    // Fallback wenn keine Aktivitäten
    if (activities.length === 0) {
        activities.push({
            icon: "check",
            title: "System bereit",
            desc: "Starte eine Suche, um Aktivitäten zu sehen."
        });
    }

    activities.forEach(act => {
        const item = document.createElement("div");
        item.className = "timeline-item";
        item.innerHTML = `
            <div class="timeline-badge"><i data-lucide="${act.icon}"></i></div>
            <div class="timeline-content">
                <h4>${escapeHtml(act.title)}</h4>
                <p>${escapeHtml(act.desc)}</p>
            </div>
        `;
        timeline.appendChild(item);
    });

    lucide.createIcons();
}

// ==========================================================================
// KI-SCORES RECALCULATION ENGINE (DYNAMISCHES MATCH-FILTERING)
// ==========================================================================

/**
 * Triggers a server-side recalculation of all job fit scores based on a user-specified
 * target role. Shows a loading spinner on the button and refreshes all views on success.
 * @returns {Promise<void>}
 */
async function recalculateScores() {
    const input = document.getElementById("target-role-filter");
    const btn = document.getElementById("btn-recalculate");
    
    if (!input || !btn) return;
    
    const targetRole = input.value.trim();
    if (!targetRole) {
        showToast("Bitte gib eine Fokus-Jobbezeichnung ein!", "info");
        return;
    }
    
    // UI Loading-Zustand aktivieren
    const originalText = btn.innerHTML;
    btn.disabled = true;
    btn.innerHTML = '<i data-lucide="refresh-cw" class="spin" style="width: 14px; height: 14px;"></i> <span>Berechne...</span>';
    lucide.createIcons();
    
    try {
        const response = await apiFetch(`${API_BASE}/api/jobs/recalculate-fit`, {
            method: "POST",
            headers: {
                "Content-Type": "application/json"
            },
            body: JSON.stringify({ target_role: targetRole })
        });
        
        if (!response.ok) {
            const errData = await response.json();
            throw new Error(errData.detail || "Fehler bei der Neuberechnung.");
        }
        
        // 1. Jobs und Profil neu laden
        await fetchJobs();
        await fetchUserProfile();
        
        // 2. Aktiven Tab neu rendern, um die neuen Scores anzuzeigen
        switchTab(state.activeTab);
        
        showToast(`KI-Fit-Scores wurden erfolgreich auf '${targetRole}' angepasst!`, "success");
    } catch (e) {
        console.error("Fehler bei der Score-Neuberechnung:", e);
        showToast(`Fehler beim Aktualisieren der Scores: ${e.message}`, "error");
    } finally {
        // UI Zustand wiederherstellen
        btn.disabled = false;
        btn.innerHTML = originalText;
        lucide.createIcons();
    }
}

/**
 * Zeigt einen ansprechenden Modal-Dialog im Glassmorphismus-Design,
 * um eine mehrdeutige Berufsbezeichnung zu hinterfragen.
 * @param {string} originalProfession - Die ursprüngliche Eingabe des Users.
 * @param {Array<Object>} suggestions - Die Vorschläge zur Präzisierung.
 * @param {Function} onProceed - Callback, der nach Auswahl oder Abbruch aufgerufen wird.
 */
function showClarificationModal(originalProfession, suggestions, onProceed, isFamily = false) {
    const existing = document.getElementById("clarification-modal");
    if (existing) existing.remove();

    const modal = document.createElement("div");
    modal.id = "clarification-modal";
    modal.style.cssText = `
        position: fixed;
        top: 0; left: 0; width: 100vw; height: 100vh;
        background: rgba(5, 7, 12, 0.85);
        backdrop-filter: blur(12px);
        -webkit-backdrop-filter: blur(12px);
        z-index: 10000;
        display: flex;
        align-items: center;
        justify-content: center;
        opacity: 0;
        transition: opacity 0.3s ease;
    `;

    const content = document.createElement("div");
    content.className = "glass-card";
    content.style.cssText = `
        width: 90%;
        max-width: 600px;
        padding: 35px;
        position: relative;
        text-align: center;
        display: flex;
        flex-direction: column;
        gap: 20px;
        transform: translateY(20px);
        transition: transform 0.3s cubic-bezier(0.34, 1.56, 0.64, 1);
    `;

    const title = document.createElement("h2");
    title.style.cssText = "font-size: 1.6rem; color: #fff; margin-bottom: 5px; display: flex; align-items: center; justify-content: center; gap: 10px;";
    title.innerHTML = isFamily
        ? `<i data-lucide="layers" class="text-purple" style="width: 28px; height: 28px;"></i> Verwandte Rollen`
        : `<i data-lucide="help-circle" class="text-purple" style="width: 28px; height: 28px;"></i> Beruf präzisieren`;

    const desc = document.createElement("p");
    desc.style.cssText = "color: var(--text-muted); font-size: 0.95rem; line-height: 1.5;";
    desc.innerHTML = isFamily
        ? `Deine Eingabe <strong style="color: #fff;">"${escapeHtml(originalProfession)}"</strong> deckt mehrere verwandte Rollen ab. Wir suchen die <strong style="color:#fff;">ganze Familie zusammen</strong> und ranken nach deinem Profil — du musst dich nicht festlegen. Optional kannst du auf eine Variante eingrenzen:`
        : `Deine Eingabe <strong style="color: #fff;">"${escapeHtml(originalProfession)}"</strong> ist mehrdeutig. Welches Berufsbild meintest du?`;

    const list = document.createElement("div");
    list.style.cssText = "display: flex; flex-direction: column; gap: 12px; margin-top: 10px; text-align: left;";

    suggestions.forEach(s => {
        const card = document.createElement("div");
        card.style.cssText = `
            background: rgba(255, 255, 255, 0.02);
            border: 1px solid var(--border-glass);
            border-radius: var(--radius-sm);
            padding: 16px;
            cursor: pointer;
            transition: var(--transition-smooth);
        `;
        
        card.innerHTML = `
            <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 4px;">
                <span style="font-weight: 600; font-size: 1.05rem; color: #fff;">${escapeHtml(s.role)}</span>
                <i data-lucide="arrow-right" class="text-purple" style="width: 16px; height: 16px; transition: transform 0.2s;"></i>
            </div>
            <div style="font-size: 0.8rem; color: var(--text-muted); line-height: 1.4;">${escapeHtml(s.description)}</div>
        `;

        card.onmouseenter = () => {
            card.style.background = "rgba(139, 92, 246, 0.12)";
            card.style.borderColor = "var(--primary)";
            card.style.transform = "translateX(6px)";
            const icon = card.querySelector("i");
            if (icon) icon.style.transform = "translateX(4px)";
        };
        card.onmouseleave = () => {
            card.style.background = "rgba(255, 255, 255, 0.02)";
            card.style.borderColor = "var(--border-glass)";
            card.style.transform = "none";
            const icon = card.querySelector("i");
            if (icon) icon.style.transform = "none";
        };

        card.onclick = () => {
            const input = document.getElementById("profession");
            if (input) input.value = s.role;
            
            if (s.synonyms && s.synonyms.length > 0) {
                s.synonyms.forEach(syn => addOnboardingSkill(syn));
            }

            modal.style.opacity = "0";
            content.style.transform = "translateY(20px)";
            setTimeout(() => {
                modal.remove();
                onProceed();
            }, 300);
        };

        list.appendChild(card);
    });

    const bypassBtn = document.createElement("button");
    if (isFamily) {
        // Familie: „zusammen suchen" ist die empfohlene Standard-Aktion (prominent, zuerst).
        bypassBtn.className = "btn btn-primary";
        bypassBtn.style.cssText = "font-size: 0.95rem; padding: 12px 22px; align-self: center; display: inline-flex; align-items: center; gap: 8px;";
        bypassBtn.innerHTML = `<i data-lucide="search" style="width: 18px; height: 18px;"></i> Ganze Familie zusammen suchen`;
    } else {
        bypassBtn.className = "btn btn-outline";
        bypassBtn.style.cssText = "margin-top: 15px; font-size: 0.9rem; padding: 10px 20px;";
        bypassBtn.textContent = `Trotzdem mit "${originalProfession}" fortfahren`;
    }
    bypassBtn.onclick = () => {
        modal.style.opacity = "0";
        content.style.transform = "translateY(20px)";
        setTimeout(() => {
            modal.remove();
            onProceed();
        }, 300);
    };

    content.appendChild(title);
    content.appendChild(desc);
    if (isFamily) content.appendChild(bypassBtn);   // empfohlene Aktion zuerst
    content.appendChild(list);
    if (!isFamily) content.appendChild(bypassBtn);
    modal.appendChild(content);
    document.body.appendChild(modal);

    setTimeout(() => {
        modal.style.opacity = "1";
        content.style.transform = "none";
        lucide.createIcons();
    }, 50);
}
