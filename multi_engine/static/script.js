(() => {
    const STORAGE_KEY = "me_dash_v1_state";
    const REFRESH_KEY = "me_dash_v1_fx_init";
    const GIST_CFG_KEY = "me_dash_v1_gist_cfg";
    const GIST_META_KEY = "me_dash_v1_gist_meta";
    const GIST_FILENAME = "multi_engine_state.json";
    const RENDER_API_BASE = "https://investment-c52f.onrender.com";
    let PAYLOAD = null;
    let ACTIVE_TAB = "us";
    let IS_FLASK = true;
    let SYNCED_FROM_RENDER = false;
    let INPUTS_BOUND = false;
    let SYNC_POLL_TIMER = null;
    let GIST_ETAG = null;
    let CLOUD_PUSH_TIMER = null;
    let CLOUD_POLL_TIMER = null;
    let LAST_CLOUD_PULL_AT = 0;
    let CLOUD_SYNC_PROMISE = null;
    let CLOUD_SYNC_BOUND = false;
    let DRAWERS_AUTO_OPENED = false;
    let TOGGLE_ALL_BOUND = false;

    const DEFAULT_STATE = {
        usStock: 120000,
        usCash: 65000,
        twStock: 1800000,
        twCash: 2200000,
        fx: 32.5,
        ibitValUsd: 0,
        ibitShareUsPool: true,
        ustMaturity: "",
        ustLadder: ["", "", ""],
        posMnq: 0,
        posTmf: 0,
        pos1oz: 0,
        pos10y: 0,
        posMcl: 0,
        heldUs: "",
        heldTw: "",
        newCashUs: 0,
        newCashTw: 0,
        screenerMode: "rebalance",
        holdInputModeUs: "value",
        holdInputModeTw: "value",
        autoSyncUsPool: false,
        autoSyncTwPool: false,
        _updatedAt: 0,
    };

    function loadGistCfg() {
        try {
            const raw = localStorage.getItem(GIST_CFG_KEY);
            if (!raw) return null;
            const obj = JSON.parse(raw);
            if (obj && typeof obj.token === "string" && obj.token.trim()) {
                return { token: obj.token.trim(), gistId: String(obj.gistId || "").trim() };
            }
            return null;
        } catch {
            return null;
        }
    }

    function saveGistCfg(cfg) {
        try {
            if (!cfg || !cfg.token) {
                localStorage.removeItem(GIST_CFG_KEY);
            } else {
                localStorage.setItem(GIST_CFG_KEY, JSON.stringify({
                    token: cfg.token.trim(),
                    gistId: String(cfg.gistId || "").trim(),
                }));
            }
        } catch {
            // ignore storage errors
        }
    }

    function base64UrlEncodeUtf8(str) {
        const bytes = new TextEncoder().encode(str);
        let bin = "";
        bytes.forEach((b) => { bin += String.fromCharCode(b); });
        return btoa(bin).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
    }

    function base64UrlDecodeUtf8(b64u) {
        let s = b64u.replace(/-/g, "+").replace(/_/g, "/");
        while (s.length % 4) s += "=";
        const bin = atob(s);
        const bytes = Uint8Array.from(bin, (c) => c.charCodeAt(0));
        return new TextDecoder().decode(bytes);
    }

    function loadGistMeta() {
        try {
            const raw = localStorage.getItem(GIST_META_KEY);
            if (!raw) return { lastSyncedUpdatedAt: "", localDirty: false };
            const obj = JSON.parse(raw);
            return {
                lastSyncedUpdatedAt: typeof obj?.lastSyncedUpdatedAt === "string" ? obj.lastSyncedUpdatedAt : "",
                localDirty: Boolean(obj?.localDirty),
            };
        } catch {
            return { lastSyncedUpdatedAt: "", localDirty: false };
        }
    }

    function saveGistMeta(meta) {
        try {
            if (!meta) {
                localStorage.removeItem(GIST_META_KEY);
            } else {
                localStorage.setItem(GIST_META_KEY, JSON.stringify({
                    lastSyncedUpdatedAt: String(meta.lastSyncedUpdatedAt || ""),
                    localDirty: Boolean(meta.localDirty),
                }));
            }
        } catch {
            // ignore storage errors
        }
    }

    function enqueueCloudSync(taskFn, { skipIfBusy = false } = {}) {
        if (skipIfBusy && CLOUD_SYNC_PROMISE) {
            return Promise.resolve(false);
        }
        const run = () => Promise.resolve().then(taskFn);
        const next = CLOUD_SYNC_PROMISE ? CLOUD_SYNC_PROMISE.then(run, run) : run();
        const tracked = next.finally(() => {
            if (CLOUD_SYNC_PROMISE === tracked) {
                CLOUD_SYNC_PROMISE = null;
            }
        });
        CLOUD_SYNC_PROMISE = tracked;
        return next;
    }

    let gistCfg = loadGistCfg();
    let gistMeta = loadGistMeta();
    let pairedFromHash = false;

    function consumePairingHash() {
        const hash = window.location.hash || "";
        const m = hash.match(/(?:^#|&)sync=([A-Za-z0-9\-_]+)/);
        if (!m) return;
        try {
            const parsed = JSON.parse(base64UrlDecodeUtf8(m[1]));
            const t = String(parsed?.t || "").trim();
            const g = String(parsed?.g || "").trim();
            if (t && g) {
                gistCfg = { token: t, gistId: g };
                saveGistCfg(gistCfg);
                gistMeta = { lastSyncedUpdatedAt: "", localDirty: false };
                saveGistMeta(gistMeta);
                GIST_ETAG = null;
                pairedFromHash = true;
            }
        } catch {
            // ignore invalid pairing hash
        } finally {
            try {
                window.history.replaceState(null, "", window.location.pathname + window.location.search);
            } catch {
                // ignore history errors
            }
        }
    }

    consumePairingHash();

    function loadState() {
        try {
            const raw = localStorage.getItem(STORAGE_KEY);
            if (!raw) return { ...DEFAULT_STATE, ustLadder: ["", "", ""] };
            const st = { ...DEFAULT_STATE, ...JSON.parse(raw) };
            return normalizeUstLadder(st);
        } catch {
            return { ...DEFAULT_STATE, ustLadder: ["", "", ""] };
        }
    }

    function saveState(st, opts = {}) {
        if (!opts.preserveTimestamp) {
            st._updatedAt = Date.now();
        }
        try {
            localStorage.setItem(STORAGE_KEY, JSON.stringify(st));
        } catch {
            // ignore storage quota errors
        }
        if (!opts.skipCloudPush) {
            gistMeta.localDirty = true;
            saveGistMeta(gistMeta);
            scheduleCloudPush();
        }
    }

    function computeUstMaturityStatus(dateStr) {
        const raw = String(dateStr || "").trim();
        if (!/^\d{4}-\d{2}-\d{2}$/.test(raw)) return null;
        const [yy, mm, dd] = raw.split("-").map(Number);
        const target = new Date(yy, mm - 1, dd);
        if (Number.isNaN(target.getTime()) || target.getFullYear() !== yy || target.getMonth() !== mm - 1 || target.getDate() !== dd) {
            return null;
        }
        const now = new Date();
        const today = new Date(now.getFullYear(), now.getMonth(), now.getDate());
        const daysLeft = Math.round((target.getTime() - today.getTime()) / 86400000);
        if (daysLeft <= 0) {
            return {
                dateStr: raw,
                daysLeft,
                phase: "deadline",
                statusClass: "bear",
                badge: daysLeft === 0 ? "🚨 今日到期" : `🚨 已逾期 ${Math.abs(daysLeft)} 天`,
                pillCls: "danger",
                pillText: daysLeft === 0 ? "US-T 今日到期" : "US-T 已到期",
            };
        }
        if (daysLeft <= 7) {
            return {
                dateStr: raw,
                daysLeft,
                phase: "go",
                statusClass: "warning",
                badge: `🎯 餘 ${daysLeft} 天到期`,
                pillCls: "warn",
                pillText: `US-T 餘 ${daysLeft}天`,
            };
        }
        if (daysLeft <= 14) {
            return {
                dateStr: raw,
                daysLeft,
                phase: "watch",
                statusClass: "neutral",
                badge: `📅 餘 ${daysLeft} 天`,
                pillCls: "ok",
                pillText: `US-T 餘 ${daysLeft}天`,
            };
        }
        return {
            dateStr: raw,
            daysLeft,
            phase: "hold",
            statusClass: "bull",
            badge: `🟢 餘 ${daysLeft} 天`,
            pillCls: "ok",
            pillText: `US-T 餘 ${daysLeft}天`,
        };
    }

    function normalizeUstLadder(st) {
        if (!st || typeof st !== "object") return st;
        const arr = Array.isArray(st.ustLadder)
            ? [0, 1, 2].map((i) => String(st.ustLadder[i] || "").trim())
            : ["", "", ""];
        const hasAny = arr.some((d) => /^\d{4}-\d{2}-\d{2}$/.test(d));
        if (!hasAny && /^\d{4}-\d{2}-\d{2}$/.test(String(st.ustMaturity || "").trim())) {
            arr[0] = String(st.ustMaturity).trim();
        }
        st.ustLadder = arr;
        const status = computeUstLadderStatus(arr);
        st.ustMaturity = status.nearest ? status.nearest.dateStr : "";
        return st;
    }

    function computeUstLadderPlan(usCash) {
        const cash = Math.max(0, Number(usCash) || 0);
        if (cash < 10000) {
            return { tooSmall: true, oneRungOnly: false, cashBuffer: cash, tbillTotal: 0, rungs: [0, 0, 0], bufPct: cash > 0 ? 100 : 0 };
        }
        if (cash < 15000) {
            const tbillTotal = Math.floor((cash - 5000) / 1000) * 1000;
            const cashBuffer = cash - tbillTotal;
            return {
                tooSmall: false,
                oneRungOnly: true,
                cashBuffer,
                tbillTotal,
                rungs: [tbillTotal, 0, 0],
                bufPct: cash > 0 ? (cashBuffer / cash) * 100 : 0,
            };
        }
        const targetBufRatio = cash < 50000 ? 0.25 : (cash <= 75000 ? 0.20 : 0.18);
        const minBuf = cash >= 50000 ? 10000 : 5000;
        const maxBuf = Math.max(minBuf, cash - 3000);
        const rawBuf = Math.min(maxBuf, Math.max(minBuf, Math.round((cash * targetBufRatio) / 1000) * 1000));
        const tbillTotal = Math.floor(Math.max(0, cash - rawBuf) / 1000) * 1000;
        const cashBuffer = cash - tbillTotal;
        const k = Math.floor(tbillTotal / 1000);
        const base = Math.floor(k / 3);
        const remK = k % 3;
        const rungs = [
            (base + (remK >= 1 ? 1 : 0)) * 1000,
            (base + (remK >= 2 ? 1 : 0)) * 1000,
            base * 1000,
        ];
        return {
            tooSmall: false,
            oneRungOnly: false,
            cashBuffer,
            tbillTotal,
            rungs,
            bufPct: cash > 0 ? (cashBuffer / cash) * 100 : 0,
        };
    }

    function computeUstLadderStatus(ladder) {
        const arr = Array.isArray(ladder) ? ladder : ["", "", ""];
        const entries = [0, 1, 2].map((i) => {
            const st = computeUstMaturityStatus(arr[i] || "");
            if (!st) return null;
            return { ...st, idx: i + 1, label: `第${i + 1}筆` };
        });
        const active = entries.filter(Boolean).sort((a, b) => a.daysLeft - b.daysLeft);
        return { entries, active, nearest: active[0] || null };
    }

    function updateUstLadderUi() {
        const cash = Math.max(0, Number(state.usCash) || 0);
        const plan = computeUstLadderPlan(cash);
        const status = computeUstLadderStatus(state.ustLadder);
        for (let i = 0; i < 3; i += 1) {
            const bEl = document.getElementById(`ust-badge-${i + 1}`);
            const st = status.entries[i];
            if (bEl) {
                if (!st) {
                    bEl.textContent = "未設定";
                    bEl.className = "badge neutral font-mono";
                } else {
                    bEl.textContent = st.daysLeft <= 0 ? (st.daysLeft === 0 ? "今日到期" : `逾期${Math.abs(st.daysLeft)}天`) : `餘 ${st.daysLeft}天`;
                    bEl.className = `badge ${st.statusClass} font-mono`;
                }
            }
            const aEl = document.getElementById(`ust-amt-${i + 1}`);
            if (aEl) {
                const amt = plan.rungs[i] || 0;
                if (plan.tooSmall) {
                    aEl.textContent = "建議 先留現金";
                } else if (amt <= 0) {
                    aEl.textContent = "暫免拆筆";
                } else {
                    aEl.textContent = `建議 US$ ${fmtNum(amt, 0)}`;
                }
            }
        }
        const planEl = document.getElementById("ust-ladder-plan");
        if (planEl) {
            const sat = PAYLOAD?.ibit_satellite;
            const ibitIdle = Boolean(sat && !sat.active_signal_on && (Number(state.ibitValUsd) || 0) <= 0);
            const ibitNote = ibitIdle
                ? "<br>🛰️ IBIT 空手期間：預備 5% 資金可直接併入此梯隊領息（BTC 翻多再等月底到期或賣 1 筆即可）。"
                : "";
            if (plan.tooSmall) {
                planEl.innerHTML = `👑 期貨池低於 <b>US$ 10,000</b>：建議全留純現金緩衝（<b>US$ ${fmtNum(plan.cashBuffer, 0)}</b>），免拆美債省手續費。${ibitNote}`;
            } else if (plan.oneRungOnly) {
                planEl.innerHTML = `👑 建議純現金緩衝 <b>US$ ${fmtNum(plan.cashBuffer, 0)} (${plan.bufPct.toFixed(0)}%)</b> ＋ 單筆 1～3M US-T <b>US$ ${fmtNum(plan.tbillTotal, 0)}</b>（&lt;$15k 先買 1 筆省 $5 費）。${ibitNote}`;
            } else {
                planEl.innerHTML = `👑 平衡配置（以美股池現金+T-Bills <b>US$ ${fmtNum(cash, 0)}</b> 試算）：純現金緩衝 <b>US$ ${fmtNum(plan.cashBuffer, 0)} (${plan.bufPct.toFixed(0)}%)</b> ＋ US-T 梯隊 <b>US$ ${fmtNum(plan.tbillTotal, 0)}</b>（<b>${plan.rungs.map((x) => `$${Math.round(x / 1000)}k`).join(" / ")}</b>，到期順延 3M）。${ibitNote}`;
            }
        }
    }

    function syncIbitControlsFromState(skipEl = null) {
        const val = Number(state.ibitValUsd) || 0;
        ["in-ibit-val-top", "in-ibit-val"].forEach((id) => {
            const el = document.getElementById(id);
            if (!el || el === skipEl || document.activeElement === el) return;
            el.value = val;
        });
        const shared = Boolean(state.ibitShareUsPool);
        ["chk-ibit-share-us-top", "chk-ibit-share-us"].forEach((id) => {
            const el = document.getElementById(id);
            if (!el || el === skipEl) return;
            el.checked = shared;
        });
    }

    function syncDomInputsToState() {
        const fieldMap = [
            ["in-us-stock", "usStock"],
            ["in-us-cash", "usCash"],
            ["in-tw-stock", "twStock"],
            ["in-tw-cash", "twCash"],
            ["in-fx", "fx"],
            ["pos-mnq", "posMnq"],
            ["pos-tmf", "posTmf"],
            ["pos-1oz", "pos1oz"],
            ["pos-10y", "pos10y"],
            ["pos-mcl", "posMcl"],
        ];
        fieldMap.forEach(([id, key]) => {
            const el = document.getElementById(id);
            if (!el) return;
            const raw = String(el.value ?? "").trim();
            if (raw === "") return;
            const v = parseFloat(raw);
            if (Number.isFinite(v)) {
                state[key] = v;
            }
        });
        const ibitTopEl = document.getElementById("in-ibit-val-top");
        const ibitDrawerEl = document.getElementById("in-ibit-val");
        const ibitSrc = (document.activeElement === ibitDrawerEl && ibitDrawerEl)
            ? ibitDrawerEl
            : (ibitTopEl || ibitDrawerEl);
        if (ibitSrc) {
            const raw = String(ibitSrc.value ?? "").trim();
            if (raw !== "") {
                const v = parseFloat(raw);
                if (Number.isFinite(v) && v >= 0) {
                    state.ibitValUsd = v;
                }
            }
        }
        const chkTopEl = document.getElementById("chk-ibit-share-us-top");
        const chkDrawerEl = document.getElementById("chk-ibit-share-us");
        const chkSrc = (document.activeElement === chkDrawerEl && chkDrawerEl)
            ? chkDrawerEl
            : (chkTopEl || chkDrawerEl);
        if (chkSrc) {
            state.ibitShareUsPool = Boolean(chkSrc.checked);
        }
        const ustArr = [0, 1, 2].map((i) => {
            const el = document.getElementById(`in-ust-mat-${i + 1}`);
            return el ? String(el.value || "").trim() : String((state.ustLadder || [])[i] || "").trim();
        });
        state.ustLadder = ustArr;
        normalizeUstLadder(state);
    }

    function formatSyncSnapshotSummary(obj) {
        const o = obj || state;
        const parts = [
            `美股 ${fmtNum(Number(o.usStock) || 0, 0)}`,
            `美現 ${fmtNum(Number(o.usCash) || 0, 0)}`,
            `台股 ${fmtNum(Number(o.twStock) || 0, 0)}`,
            `台現 ${fmtNum(Number(o.twCash) || 0, 0)}`,
            `MNQ ${Number(o.posMnq) || 0}`,
            `TMF ${Number(o.posTmf) || 0}`,
            `1OZ ${Number(o.pos1oz) || 0}`,
            `10Y ${Number(o.pos10y) || 0}`,
            `MCL ${Number(o.posMcl) || 0}`,
        ];
        const ibit = Number(o.ibitValUsd) || 0;
        if (ibit > 0) parts.push(`IBIT ${fmtNum(ibit, 0)}`);
        const ustList = Array.isArray(o.ustLadder)
            ? o.ustLadder.map((d) => String(d || "").trim()).filter(Boolean)
            : (o.ustMaturity ? [String(o.ustMaturity).trim()] : []);
        if (ustList.length > 0) parts.push(`US-T ${ustList.join("/")}`);
        return parts.join(" / ");
    }

    function fmtServerTime(isoStr) {
        if (!isoStr) return "--";
        const d = new Date(isoStr);
        if (Number.isNaN(d.getTime())) return String(isoStr);
        const mm = String(d.getMonth() + 1).padStart(2, "0");
        const dd = String(d.getDate()).padStart(2, "0");
        const hh = String(d.getHours()).padStart(2, "0");
        const mi = String(d.getMinutes()).padStart(2, "0");
        const ss = String(d.getSeconds()).padStart(2, "0");
        return `${mm}/${dd} ${hh}:${mi}:${ss}`;
    }

    function serializeSyncState() {
        const out = {};
        Object.keys(DEFAULT_STATE).forEach((k) => {
            out[k] = state[k] !== undefined ? state[k] : DEFAULT_STATE[k];
        });
        out._updatedAt = Number(state._updatedAt) || 0;
        return out;
    }

    function fmtClockHHMM(tsMs = Date.now()) {
        const d = new Date(tsMs);
        return `${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`;
    }

    function setCloudSyncBadge(mode, text) {
        const btn = document.getElementById("cloud-sync-btn");
        if (!btn) return;
        btn.classList.remove("synced", "syncing", "error");
        if (mode === "ok") btn.classList.add("synced");
        else if (mode === "syncing") btn.classList.add("syncing");
        else if (mode === "error") btn.classList.add("error");
        btn.textContent = text;
    }

    function setSyncModalStatus(kind, msg) {
        const box = document.getElementById("sync-modal-status");
        if (!box) return;
        box.className = `sync-status-box ${kind || "info"}`;
        box.textContent = msg;
    }

    function formatGistHttpError(status, detail = "") {
        if (status === 401) return "Token 無效或已過期 (HTTP 401)，請重新建立只勾選 gist 的 Token。";
        if (status === 403) return `權限不足或達到 GitHub API 上限 (HTTP 403)${detail ? `：${detail}` : ""}`;
        if (status === 404) return "找不到這個 Secret Gist ID (HTTP 404)，請清空 Gist ID 讓系統重建或核對 ID。";
        return `GitHub 同步失敗 (HTTP ${status})${detail ? `：${detail}` : ""}`;
    }

    function applyCloudState(remote, { forceRender = false } = {}) {
        if (!remote || typeof remote !== "object") return;
        Object.keys(DEFAULT_STATE).forEach((k) => {
            if (k === "_updatedAt") return;
            if (Object.prototype.hasOwnProperty.call(remote, k) && remote[k] !== undefined) {
                state[k] = remote[k];
            }
        });
        normalizeUstLadder(state);
        state._updatedAt = Number(remote._updatedAt) || Date.now();
        if (Number.isFinite(Number(remote.fx)) && Number(remote.fx) > 0) {
            try { localStorage.setItem(REFRESH_KEY, "1"); } catch {}
        }
        saveState(state, { skipCloudPush: true, preserveTimestamp: true });

        if (!PAYLOAD) return;
        const fieldMap = [
            ["in-us-stock", "usStock"],
            ["in-us-cash", "usCash"],
            ["in-tw-stock", "twStock"],
            ["in-tw-cash", "twCash"],
            ["in-fx", "fx"],
            ["pos-mnq", "posMnq"],
            ["pos-tmf", "posTmf"],
            ["pos-1oz", "pos1oz"],
            ["pos-10y", "pos10y"],
            ["pos-mcl", "posMcl"],
            ["in-ibit-val-top", "ibitValUsd"],
            ["in-ibit-val", "ibitValUsd"],
        ];
        fieldMap.forEach(([id, key]) => {
            const el = document.getElementById(id);
            if (!el) return;
            if (forceRender || document.activeElement !== el) {
                el.value = state[key];
            }
        });
        const chkTop = document.getElementById("chk-ibit-share-us-top");
        if (chkTop) chkTop.checked = Boolean(state.ibitShareUsPool);
        [0, 1, 2].forEach((i) => {
            const el = document.getElementById(`in-ust-mat-${i + 1}`);
            if (el && (forceRender || document.activeElement !== el)) {
                el.value = (state.ustLadder || [])[i] || "";
            }
        });
        updateUstLadderUi();
        renderRolloverRadar(PAYLOAD.rollovers);
        renderIbitSatellite(PAYLOAD.ibit_satellite);
        const activeEl = document.activeElement;
        const inScreener = Boolean(activeEl && document.getElementById("screener-body")?.contains(activeEl));
        if (forceRender || !inScreener) {
            renderScreenerTab();
        }
        syncAutoPoolsFromHoldings(false, true);
        renderCalculatorOutputs();
    }

    async function findExistingSecretGist(token) {
        const r = await fetch("https://api.github.com/gists?per_page=50", {
            method: "GET",
            headers: {
                Authorization: `Bearer ${token}`,
                Accept: "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
            cache: "no-store",
        });
        if (!r.ok) {
            let msg = "";
            try { msg = (await r.json()).message || ""; } catch {}
            throw new Error(formatGistHttpError(r.status, msg));
        }
        const list = await r.json();
        if (!Array.isArray(list)) return null;
        const matches = list
            .filter((g) => g && g.id && g.files && Object.prototype.hasOwnProperty.call(g.files, GIST_FILENAME))
            .sort((a, b) => String(b.updated_at || "").localeCompare(String(a.updated_at || "")));
        if (matches.length === 0) return null;
        return {
            id: String(matches[0].id).trim(),
            updated_at: String(matches[0].updated_at || ""),
        };
    }

    async function createSecretGist(token) {
        setCloudSyncBadge("syncing", "☁️ 建立中...");
        syncDomInputsToState();
        const payloadObj = serializeSyncState();
        if (!payloadObj._updatedAt) {
            state._updatedAt = Date.now();
            payloadObj._updatedAt = state._updatedAt;
            saveState(state, { skipCloudPush: true, preserveTimestamp: true });
        }
        const r = await fetch("https://api.github.com/gists", {
            method: "POST",
            headers: {
                Authorization: `Bearer ${token}`,
                Accept: "application/vnd.github+json",
                "Content-Type": "application/json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
            body: JSON.stringify({
                description: "Multi-Engine Dashboard Portfolio State (Private)",
                public: false,
                files: {
                    [GIST_FILENAME]: {
                        content: JSON.stringify(payloadObj, null, 2),
                    },
                },
            }),
        });
        if (!r.ok) {
            let msg = "";
            try { msg = (await r.json()).message || ""; } catch {}
            throw new Error(formatGistHttpError(r.status, msg));
        }
        const data = await r.json();
        const etag = r.headers.get("ETag");
        if (etag) GIST_ETAG = etag;
        gistCfg = { token, gistId: String(data.id || "").trim() };
        saveGistCfg(gistCfg);
        gistMeta = {
            lastSyncedUpdatedAt: String(data.updated_at || ""),
            localDirty: false,
        };
        saveGistMeta(gistMeta);
        const clk = fmtClockHHMM();
        setCloudSyncBadge("ok", `☁️ 已同步 ${clk}`);
        setSyncModalStatus(
            "ok",
            `已自動建立私人 Gist（ID：${gistCfg.gistId} · 雲端 ${fmtServerTime(data.updated_at)}）並上傳目前數字｜${formatSyncSnapshotSummary(payloadObj)}。接著按「複製手機配對連結」即可配對手機！`
        );
        return gistCfg.gistId;
    }

    async function _pushCloudStateUnlocked({ silent = false } = {}) {
        if (!gistCfg || !gistCfg.token || !gistCfg.gistId) return false;
        if (CLOUD_PUSH_TIMER) {
            clearTimeout(CLOUD_PUSH_TIMER);
            CLOUD_PUSH_TIMER = null;
        }
        syncDomInputsToState();
        setCloudSyncBadge("syncing", "☁️ 上傳中...");
        try {
            const payloadObj = serializeSyncState();
            const r = await fetch(`https://api.github.com/gists/${encodeURIComponent(gistCfg.gistId)}`, {
                method: "PATCH",
                headers: {
                    Authorization: `Bearer ${gistCfg.token}`,
                    Accept: "application/vnd.github+json",
                    "Content-Type": "application/json",
                    "X-GitHub-Api-Version": "2022-11-28",
                },
                body: JSON.stringify({
                    files: {
                        [GIST_FILENAME]: {
                            content: JSON.stringify(payloadObj, null, 2),
                        },
                    },
                }),
            });
            if (!r.ok) {
                let msg = "";
                try { msg = (await r.json()).message || ""; } catch {}
                const errText = formatGistHttpError(r.status, msg);
                setCloudSyncBadge("error", "☁️ 同步失敗");
                setSyncModalStatus("err", errText);
                if (!silent) throw new Error(errText);
                return false;
            }
            const data = await r.json().catch(() => null);
            const etag = r.headers.get("ETag");
            if (etag) GIST_ETAG = etag;
            const serverUpdatedAt = String(data?.updated_at || "");
            gistMeta = {
                lastSyncedUpdatedAt: serverUpdatedAt || gistMeta.lastSyncedUpdatedAt,
                localDirty: false,
            };
            saveGistMeta(gistMeta);
            const clk = fmtClockHHMM();
            setCloudSyncBadge("ok", `☁️ 已同步 ${clk}`);
            setSyncModalStatus(
                "ok",
                `已上傳最新狀態至 Secret Gist（ID：${gistCfg.gistId} · 雲端 ${fmtServerTime(serverUpdatedAt)}）｜${formatSyncSnapshotSummary(payloadObj)}`
            );
            return true;
        } catch (err) {
            const msg = String(err?.message || err || "網路錯誤");
            setCloudSyncBadge("error", "☁️ 同步失敗");
            setSyncModalStatus("err", msg);
            if (!silent) throw err;
            return false;
        }
    }

    function pushCloudState({ silent = false } = {}) {
        return enqueueCloudSync(() => _pushCloudStateUnlocked({ silent }), { skipIfBusy: false });
    }

    async function _pullCloudStateUnlocked({ forceOverride = false, silent = false } = {}) {
        if (!gistCfg || !gistCfg.token || !gistCfg.gistId) return false;
        if (forceOverride) {
            if (CLOUD_PUSH_TIMER) {
                clearTimeout(CLOUD_PUSH_TIMER);
                CLOUD_PUSH_TIMER = null;
            }
            GIST_ETAG = null;
        }
        LAST_CLOUD_PULL_AT = Date.now();
        if (!silent) setCloudSyncBadge("syncing", "☁️ 同步中...");
        try {
            const headers = {
                Authorization: `Bearer ${gistCfg.token}`,
                Accept: "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            };
            if (!forceOverride && GIST_ETAG) {
                headers["If-None-Match"] = GIST_ETAG;
            }
            const r = await fetch(`https://api.github.com/gists/${encodeURIComponent(gistCfg.gistId)}`, {
                method: "GET",
                headers,
                cache: "no-store",
            });
            if (r.status === 304) {
                const clk = fmtClockHHMM();
                if (gistMeta.localDirty) {
                    setCloudSyncBadge("syncing", "☁️ 待上傳...");
                } else {
                    setCloudSyncBadge("ok", `☁️ 已同步 ${clk}`);
                }
                return true;
            }
            if (!r.ok) {
                let msg = "";
                try { msg = (await r.json()).message || ""; } catch {}
                const errText = formatGistHttpError(r.status, msg);
                setCloudSyncBadge("error", "☁️ 同步失敗");
                setSyncModalStatus("err", errText);
                if (!silent) throw new Error(errText);
                return false;
            }
            const etag = r.headers.get("ETag");
            if (etag) GIST_ETAG = etag;
            const data = await r.json();
            const serverUpdatedAt = String(data?.updated_at || "");
            const fileObj = data?.files?.[GIST_FILENAME];
            if (!fileObj) {
                if (!silent) setSyncModalStatus("info", "雲端 Gist 尚無狀態檔，將上傳本機目前數字。");
                return await _pushCloudStateUnlocked({ silent });
            }
            let rawContent = typeof fileObj.content === "string" ? fileObj.content : "";
            if (fileObj.truncated && fileObj.raw_url) {
                const rawResp = await fetch(fileObj.raw_url, { cache: "no-store" });
                if (!rawResp.ok) {
                    const errText = formatGistHttpError(rawResp.status, "讀取完整 Gist 檔案失敗");
                    setCloudSyncBadge("error", "☁️ 同步失敗");
                    setSyncModalStatus("err", errText);
                    if (!silent) throw new Error(errText);
                    return false;
                }
                rawContent = await rawResp.text();
            }
            if (!rawContent) {
                if (!silent) setSyncModalStatus("info", "雲端 Gist 狀態檔為空，將上傳本機目前數字。");
                return await _pushCloudStateUnlocked({ silent });
            }
            const remote = JSON.parse(rawContent);
            const remoteTs = Number(remote?._updatedAt) || 0;
            const localTs = Number(state._updatedAt) || 0;
            const cloudChanged = Boolean(serverUpdatedAt && serverUpdatedAt !== gistMeta.lastSyncedUpdatedAt) || (remoteTs > localTs);
            const clk = fmtClockHHMM();
            if (forceOverride || (cloudChanged && (!gistMeta.localDirty || remoteTs >= localTs))) {
                applyCloudState(remote, { forceRender: forceOverride });
                gistMeta = {
                    lastSyncedUpdatedAt: serverUpdatedAt || gistMeta.lastSyncedUpdatedAt,
                    localDirty: false,
                };
                saveGistMeta(gistMeta);
                setCloudSyncBadge("ok", `☁️ 已同步 ${clk}`);
                setSyncModalStatus(
                    "ok",
                    `已從雲端拉取最新狀態並套用（ID：${gistCfg.gistId} · 雲端 ${fmtServerTime(serverUpdatedAt)}）｜${formatSyncSnapshotSummary(remote)}`
                );
            } else if (gistMeta.localDirty) {
                setCloudSyncBadge("syncing", "☁️ 待上傳...");
                if (!silent) {
                    setSyncModalStatus(
                        "info",
                        `本機有未上傳修改，可按「立即上傳至雲端」覆蓋雲端，或按「立即從雲端拉取」改以雲端為準（ID：${gistCfg.gistId} · 雲端 ${fmtServerTime(serverUpdatedAt)}）。`
                    );
                }
            } else {
                if (serverUpdatedAt && serverUpdatedAt !== gistMeta.lastSyncedUpdatedAt) {
                    gistMeta.lastSyncedUpdatedAt = serverUpdatedAt;
                    saveGistMeta(gistMeta);
                }
                setCloudSyncBadge("ok", `☁️ 已同步 ${clk}`);
                if (!silent) {
                    setSyncModalStatus(
                        "ok",
                        `本機與雲端已一致（ID：${gistCfg.gistId} · 雲端 ${fmtServerTime(serverUpdatedAt)}）｜${formatSyncSnapshotSummary(remote)}`
                    );
                }
            }
            return true;
        } catch (err) {
            const msg = String(err?.message || err || "網路錯誤");
            setCloudSyncBadge("error", "☁️ 同步失敗");
            setSyncModalStatus("err", msg);
            if (!silent) throw err;
            return false;
        }
    }

    function pullCloudState({ forceOverride = false, silent = false } = {}) {
        return enqueueCloudSync(
            () => _pullCloudStateUnlocked({ forceOverride, silent }),
            { skipIfBusy: silent && !forceOverride }
        );
    }

    function scheduleCloudPush() {
        if (!gistCfg || !gistCfg.token || !gistCfg.gistId) return;
        if (CLOUD_PUSH_TIMER) clearTimeout(CLOUD_PUSH_TIMER);
        setCloudSyncBadge("syncing", "☁️ 待上傳...");
        CLOUD_PUSH_TIMER = setTimeout(() => {
            CLOUD_PUSH_TIMER = null;
            pushCloudState({ silent: true });
        }, 1200);
    }

    function stopCloudAutoSync() {
        if (CLOUD_PUSH_TIMER) {
            clearTimeout(CLOUD_PUSH_TIMER);
            CLOUD_PUSH_TIMER = null;
        }
        if (CLOUD_POLL_TIMER) {
            clearInterval(CLOUD_POLL_TIMER);
            CLOUD_POLL_TIMER = null;
        }
    }

    function startCloudAutoSync() {
        stopCloudAutoSync();
        if (!gistCfg || !gistCfg.token || !gistCfg.gistId) {
            setCloudSyncBadge("idle", "☁️ 雲端同步");
            return;
        }
        pullCloudState({ silent: true });
        CLOUD_POLL_TIMER = setInterval(() => {
            if (document.visibilityState === "visible" && !CLOUD_PUSH_TIMER) {
                pullCloudState({ silent: true });
            }
        }, 30000);
    }

    function bindCloudSyncModal() {
        if (CLOUD_SYNC_BOUND) return;
        CLOUD_SYNC_BOUND = true;
        const openBtn = document.getElementById("cloud-sync-btn");
        const modal = document.getElementById("sync-modal");
        const closeBtn = document.getElementById("sync-modal-close");
        const tokenInp = document.getElementById("sync-token-input");
        const gistInp = document.getElementById("sync-gist-input");
        const saveBtn = document.getElementById("sync-save-btn");
        const pullBtn = document.getElementById("sync-pull-btn");
        const pushBtn = document.getElementById("sync-push-btn");
        const pairBtn = document.getElementById("sync-pair-btn");
        const clearBtn = document.getElementById("sync-clear-btn");
        if (!openBtn || !modal) return;

        const openModal = () => {
            if (tokenInp) tokenInp.value = gistCfg?.token || "";
            if (gistInp) gistInp.value = gistCfg?.gistId || "";
            if (gistCfg?.gistId) {
                const srvTime = gistMeta.lastSyncedUpdatedAt ? ` · 上次雲端 ${fmtServerTime(gistMeta.lastSyncedUpdatedAt)}` : "";
                setSyncModalStatus(
                    "ok",
                    `已連線至 Secret Gist（ID：${gistCfg.gistId}${srvTime}）｜本機：${formatSyncSnapshotSummary(state)}。修改任一欄位約 1 秒後自動上傳，另一台切回分頁自動更新。`
                );
            }
            modal.classList.remove("hidden");
        };
        const closeModal = () => modal.classList.add("hidden");

        openBtn.addEventListener("click", openModal);
        if (closeBtn) closeBtn.addEventListener("click", closeModal);
        modal.addEventListener("click", (e) => { if (e.target === modal) closeModal(); });
        document.addEventListener("keydown", (e) => {
            if (e.key === "Escape" && !modal.classList.contains("hidden")) closeModal();
        });

        const withBusy = async (btn, fn) => {
            if (!btn) return;
            const orig = btn.textContent;
            btn.disabled = true;
            try { await fn(); } catch (err) {
                setSyncModalStatus("err", String(err?.message || err || "操作失敗"));
            } finally {
                btn.disabled = false;
                btn.textContent = orig;
            }
        };

        const adoptModalCfgIfChanged = () => {
            const typedToken = (tokenInp?.value || "").trim();
            const typedGid = (gistInp?.value || "").trim();
            if (typedToken && typedGid) {
                const changed = !gistCfg || gistCfg.token !== typedToken || gistCfg.gistId !== typedGid;
                if (changed) {
                    const idChanged = !gistCfg || gistCfg.gistId !== typedGid;
                    gistCfg = { token: typedToken, gistId: typedGid };
                    saveGistCfg(gistCfg);
                    if (idChanged) {
                        GIST_ETAG = null;
                        gistMeta = { lastSyncedUpdatedAt: "", localDirty: gistMeta.localDirty };
                        saveGistMeta(gistMeta);
                    }
                    return true;
                }
            }
            return false;
        };

        if (saveBtn) {
            saveBtn.addEventListener("click", () => withBusy(saveBtn, async () => {
                const token = (tokenInp?.value || "").trim();
                const gid = (gistInp?.value || "").trim();
                if (!token) {
                    setSyncModalStatus("err", "請先貼上只勾選 gist 權限的 GitHub Token。");
                    return;
                }
                GIST_ETAG = null;
                if (!gid) {
                    const existing = await findExistingSecretGist(token);
                    if (existing) {
                        gistCfg = { token, gistId: existing.id };
                        saveGistCfg(gistCfg);
                        gistMeta = { lastSyncedUpdatedAt: "", localDirty: gistMeta.localDirty };
                        saveGistMeta(gistMeta);
                        if (gistInp) gistInp.value = existing.id;
                        const forcePull = !state._updatedAt && !gistMeta.localDirty;
                        await pullCloudState({ forceOverride: forcePull, silent: false });
                        setSyncModalStatus(
                            "ok",
                            `已自動找回既有私人 Gist（ID：${existing.id} · 雲端 ${fmtServerTime(existing.updated_at)}）並完成連線！`
                        );
                        startCloudAutoSync();
                    } else {
                        const newId = await createSecretGist(token);
                        if (gistInp) gistInp.value = newId;
                        startCloudAutoSync();
                    }
                } else {
                    const idChanged = !gistCfg || gistCfg.gistId !== gid;
                    gistCfg = { token, gistId: gid };
                    saveGistCfg(gistCfg);
                    if (idChanged) {
                        gistMeta = { lastSyncedUpdatedAt: "", localDirty: gistMeta.localDirty };
                        saveGistMeta(gistMeta);
                    }
                    await pullCloudState({ forceOverride: false, silent: false });
                    startCloudAutoSync();
                }
            }));
        }

        if (pullBtn) {
            pullBtn.addEventListener("click", () => withBusy(pullBtn, async () => {
                const adopted = adoptModalCfgIfChanged();
                if (!gistCfg?.token || !gistCfg?.gistId) {
                    setSyncModalStatus("err", "請先儲存有效的 Token 與 Gist ID。");
                    return;
                }
                await pullCloudState({ forceOverride: true, silent: false });
                if (adopted) startCloudAutoSync();
            }));
        }

        if (pushBtn) {
            pushBtn.addEventListener("click", () => withBusy(pushBtn, async () => {
                const adopted = adoptModalCfgIfChanged();
                if (!gistCfg?.token || !gistCfg?.gistId) {
                    setSyncModalStatus("err", "請先儲存有效的 Token 與 Gist ID。");
                    return;
                }
                if (CLOUD_PUSH_TIMER) {
                    clearTimeout(CLOUD_PUSH_TIMER);
                    CLOUD_PUSH_TIMER = null;
                }
                syncDomInputsToState();
                state._updatedAt = Date.now();
                saveState(state, { skipCloudPush: true, preserveTimestamp: true });
                await pushCloudState({ silent: false });
                if (adopted) startCloudAutoSync();
            }));
        }

        if (pairBtn) {
            pairBtn.addEventListener("click", () => withBusy(pairBtn, async () => {
                if (!gistCfg?.token || !gistCfg?.gistId) {
                    setSyncModalStatus("err", "請先按「儲存並啟用同步」建立 Gist 後再複製配對連結。");
                    return;
                }
                const encoded = base64UrlEncodeUtf8(JSON.stringify({ t: gistCfg.token, g: gistCfg.gistId }));
                const pairUrl = `${window.location.origin}${window.location.pathname}#sync=${encoded}`;
                let copied = false;
                try {
                    if (navigator.clipboard && navigator.clipboard.writeText) {
                        await navigator.clipboard.writeText(pairUrl);
                        copied = true;
                    }
                } catch {}
                if (!copied) {
                    const ta = document.createElement("textarea");
                    ta.value = pairUrl;
                    ta.style.position = "fixed";
                    ta.style.opacity = "0";
                    document.body.appendChild(ta);
                    ta.select();
                    try { copied = document.execCommand("copy"); } catch {}
                    ta.remove();
                }
                if (copied) {
                    setSyncModalStatus("ok", "已複製手機配對連結！傳給自己（如 Line Keep）在手機點開即自動配對並清除網址列金鑰。請勿分享給他人。");
                } else {
                    window.prompt("請手動複製此手機配對連結（勿外流）：", pairUrl);
                }
            }));
        }

        if (clearBtn) {
            clearBtn.addEventListener("click", () => {
                gistCfg = null;
                GIST_ETAG = null;
                gistMeta = { lastSyncedUpdatedAt: "", localDirty: false };
                saveGistCfg(null);
                saveGistMeta(null);
                stopCloudAutoSync();
                if (tokenInp) tokenInp.value = "";
                if (gistInp) gistInp.value = "";
                setCloudSyncBadge("idle", "☁️ 雲端同步");
                setSyncModalStatus("info", "已停用雲端同步（本機數字仍保留在 localStorage，雲端 Gist 未刪除）。");
            });
        }

        const onWakePull = () => {
            if (!gistCfg?.token || !gistCfg?.gistId || CLOUD_PUSH_TIMER) return;
            if (Date.now() - LAST_CLOUD_PULL_AT < 5000) return;
            pullCloudState({ silent: true });
        };
        document.addEventListener("visibilitychange", () => {
            if (document.visibilityState === "visible") onWakePull();
        });
        window.addEventListener("focus", onWakePull);
    }

    const state = loadState();

    function fmtNum(val, dec = 0) {
        if (val === null || val === undefined || !Number.isFinite(Number(val))) return "--";
        return Number(val).toLocaleString("en-US", {
            minimumFractionDigits: dec,
            maximumFractionDigits: dec,
        });
    }

    function fmtPct(val, dec = 2, showSign = false) {
        if (val === null || val === undefined || !Number.isFinite(Number(val))) return "--";
        const n = Number(val);
        const s = showSign && n > 0 ? "+" : "";
        return `${s}${n.toFixed(dec)}%`;
    }

    function escapeHtml(str) {
        return String(str ?? "")
            .replace(/&/g, "&amp;")
            .replace(/</g, "&lt;")
            .replace(/>/g, "&gt;")
            .replace(/"/g, "&quot;");
    }

    function fmtDaysAgo(dateStr, refDateStr = null) {
        if (!dateStr || !/^\d{4}-\d{2}-\d{2}$/.test(String(dateStr))) return "";
        const [y1, m1, d1] = String(dateStr).split("-").map(Number);
        const t1 = Date.UTC(y1, m1 - 1, d1);
        let t2;
        if (refDateStr && /^\d{4}-\d{2}-\d{2}$/.test(String(refDateStr))) {
            const [y2, m2, d2] = String(refDateStr).split("-").map(Number);
            t2 = Date.UTC(y2, m2 - 1, d2);
        } else {
            const now = new Date();
            t2 = Date.UTC(now.getFullYear(), now.getMonth(), now.getDate());
        }
        const diff = Math.round((t2 - t1) / 86400000);
        if (!Number.isFinite(diff) || diff < 0) return "";
        return diff === 0 ? "今天" : `${diff}天前`;
    }

    async function fetchPayload() {
        const loadingTextEl = document.querySelector("#loading-box p");
        const REMOTE_MIRROR_URL = "https://brian85812.github.io/Investment/api_multi_engine.json";
        let flaskDetected = false;
        let lastStatus = null;
        let lastDetail = "";
        const maxAttempts = 8;
        // Try Flask API first with polite backoff + 429/502/504 retry; fall back to local static JSON or CORS GitHub Pages mirror
        for (let attempt = 1; attempt <= maxAttempts; attempt += 1) {
            let r;
            try {
                r = await fetch("/api/dashboard", { cache: "no-store" });
            } catch (netErr) {
                lastDetail = String(netErr?.message || netErr || "");
                if (attempt === 1 && !flaskDetected) {
                    break;
                }
                break;
            }
            lastStatus = r.status;
            if (r.ok && r.status === 200) {
                IS_FLASK = true;
                return await r.json();
            }
            if (r.status === 404) {
                break;
            }
            IS_FLASK = true;
            flaskDetected = true;
            if (r.status === 503 || r.status === 202) {
                let body = null;
                try {
                    body = await r.json();
                } catch {
                    // ignore non-JSON body
                }
                if (body) {
                    lastDetail = body.error || body.snapshot_error || body.message || "";
                }
                if (r.status === 503 && body && body.status === "error" && body.error) {
                    break;
                }
                if (loadingTextEl) {
                    loadingTextEl.textContent = `正在抓取五大引擎最新行情，請稍候... (${attempt}/${maxAttempts})`;
                }
                await new Promise((res) => setTimeout(res, Math.min(2000 + attempt * 500, 4000)));
                continue;
            }
            if (r.status === 429 || r.status === 502 || r.status === 504) {
                lastDetail = r.status === 429 ? "伺服器流量調節中" : "伺服器冷啟動喚醒中";
                if (loadingTextEl) {
                    loadingTextEl.textContent = `${lastDetail}，稍候重試... (${attempt}/${maxAttempts})`;
                }
                const waitMs = r.status === 429 ? 3500 : Math.min(2000 + attempt * 500, 4000);
                await new Promise((res) => setTimeout(res, waitMs));
                continue;
            }
            lastDetail = `API HTTP ${r.status}`;
            break;
        }
        // Static same-origin fallback (GitHub Pages mode)
        if (!flaskDetected) {
            try {
                const r2 = await fetch("./api_multi_engine.json", { cache: "no-store" });
                if (r2.ok) {
                    IS_FLASK = false;
                    return await r2.json();
                }
            } catch {
                // fall through to remote mirror
            }
        }
        // Last-resort CORS mirror fallback so Render cold-start/rate-limit never shows a dead screen
        try {
            if (loadingTextEl) {
                loadingTextEl.textContent = "後端預熱中，正在切換至 GitHub Pages 即時鏡像快照...";
            }
            const r3 = await fetch(REMOTE_MIRROR_URL, { cache: "no-store" });
            if (r3.ok) {
                console.warn(`[Fallback] Render HTTP ${lastStatus} ${lastDetail}`);
                IS_FLASK = false;
                return await r3.json();
            }
        } catch (mirrorErr) {
            lastDetail = `${lastDetail} / mirror: ${mirrorErr?.message || mirrorErr}`.trim();
        }
        const errTag = lastStatus ? `HTTP ${lastStatus}` : "無法連線";
        throw new Error(`無法取得戰情資料（${errTag}${lastDetail ? `：${lastDetail}` : ""}）`);
    }

    function bindCalculatorInputs() {
        const map = [
            ["in-us-stock", "usStock"],
            ["in-us-cash", "usCash"],
            ["in-tw-stock", "twStock"],
            ["in-tw-cash", "twCash"],
            ["in-fx", "fx"],
            ["pos-mnq", "posMnq"],
            ["pos-tmf", "posTmf"],
            ["pos-1oz", "pos1oz"],
            ["pos-10y", "pos10y"],
            ["pos-mcl", "posMcl"],
        ];
        // Initialize FX from live quote if user has never touched it
        if (!localStorage.getItem(REFRESH_KEY) && PAYLOAD?.quotes?.USD_TWD) {
            state.fx = Number(PAYLOAD.quotes.USD_TWD);
            saveState(state, { skipCloudPush: true, preserveTimestamp: true });
        }
        map.forEach(([id, key]) => {
            const el = document.getElementById(id);
            if (!el) return;
            if (document.activeElement !== el) {
                el.value = state[key];
            }
            if (!INPUTS_BOUND) {
                const onCalcEdit = () => {
                    const v = parseFloat(el.value);
                    state[key] = Number.isFinite(v) ? v : 0;
                    if (id === "in-fx") localStorage.setItem(REFRESH_KEY, "1");
                    if (id === "in-us-stock" && state.autoSyncUsPool) {
                        state.autoSyncUsPool = false;
                        updatePoolSyncNotes();
                        const chk = document.getElementById("auto-sync-pool-chk");
                        if (chk && ACTIVE_TAB === "us") chk.checked = false;
                    }
                    if (id === "in-tw-stock" && state.autoSyncTwPool) {
                        state.autoSyncTwPool = false;
                        updatePoolSyncNotes();
                        const chk = document.getElementById("auto-sync-pool-chk");
                        if (chk && ACTIVE_TAB === "tw") chk.checked = false;
                    }
                    saveState(state);
                    renderCalculatorOutputs();
                    if (id === "in-us-stock" || id === "in-tw-stock") {
                        updateScreenerTrimHints(true);
                    }
                };
                el.addEventListener("input", onCalcEdit);
                el.addEventListener("change", onCalcEdit);
            }
        });
        const ibitTopInp = document.getElementById("in-ibit-val-top");
        if (ibitTopInp) {
            if (document.activeElement !== ibitTopInp) {
                ibitTopInp.value = Number(state.ibitValUsd) || 0;
            }
            if (!INPUTS_BOUND) {
                const onIbitTopEdit = () => {
                    const v = parseFloat(ibitTopInp.value);
                    state.ibitValUsd = Number.isFinite(v) && v >= 0 ? v : 0;
                    syncIbitControlsFromState(ibitTopInp);
                    saveState(state);
                    renderCalculatorOutputs();
                };
                ibitTopInp.addEventListener("input", onIbitTopEdit);
                ibitTopInp.addEventListener("change", onIbitTopEdit);
            }
        }
        const chkIbitTop = document.getElementById("chk-ibit-share-us-top");
        if (chkIbitTop) {
            chkIbitTop.checked = Boolean(state.ibitShareUsPool);
            if (!INPUTS_BOUND) {
                chkIbitTop.addEventListener("change", () => {
                    state.ibitShareUsPool = Boolean(chkIbitTop.checked);
                    syncIbitControlsFromState(chkIbitTop);
                    saveState(state);
                    if (PAYLOAD?.ibit_satellite) renderIbitSatellite(PAYLOAD.ibit_satellite);
                    renderCalculatorOutputs();
                });
            }
        }
        normalizeUstLadder(state);
        [0, 1, 2].forEach((i) => {
            const ustInp = document.getElementById(`in-ust-mat-${i + 1}`);
            if (!ustInp) return;
            if (document.activeElement !== ustInp) {
                ustInp.value = (state.ustLadder || [])[i] || "";
            }
            if (!INPUTS_BOUND) {
                const onUstEdit = () => {
                    if (!Array.isArray(state.ustLadder)) state.ustLadder = ["", "", ""];
                    state.ustLadder[i] = String(ustInp.value || "").trim();
                    normalizeUstLadder(state);
                    updateUstLadderUi();
                    saveState(state);
                    if (PAYLOAD?.rollovers) renderRolloverRadar(PAYLOAD.rollovers);
                    renderCalculatorOutputs();
                };
                ustInp.addEventListener("input", onUstEdit);
                ustInp.addEventListener("change", onUstEdit);
            }
        });
        updateUstLadderUi();
        INPUTS_BOUND = true;
    }

    let LAST_UST_CASH_RENDERED = null;

    function renderCalculatorOutputs() {
        if (!PAYLOAD) return;
        const fx = Math.max(1, Number(state.fx) || 32.5);
        const usStock = Math.max(0, Number(state.usStock) || 0);
        const usCash = Math.max(0, Number(state.usCash) || 0);
        updateUstLadderUi();
        if (LAST_UST_CASH_RENDERED !== usCash && PAYLOAD?.rollovers) {
            LAST_UST_CASH_RENDERED = usCash;
            renderRolloverRadar(PAYLOAD.rollovers);
        }
        const twStock = Math.max(0, Number(state.twStock) || 0);
        const twCash = Math.max(0, Number(state.twCash) || 0);

        const ibitValUsd = Math.max(0, Number(state.ibitValUsd) || 0);
        const ibitShared = Boolean(state.ibitShareUsPool);
        const usTotalUsd = usStock + usCash + (ibitShared ? ibitValUsd : 0);
        const twTotalTwd = twStock + twCash;
        const totalUsd = usTotalUsd + twTotalTwd / fx;
        const totalTwd = totalUsd * fx;

        const eqEl = document.getElementById("total-equity-summary");
        const grandTotalUsd = ibitShared ? totalUsd : (totalUsd + ibitValUsd);
        if (eqEl) {
            const satNote = ibitValUsd > 0
                ? (ibitShared
                    ? `<br><span style="color:var(--text-dim);font-size:0.7rem">含 IBIT 共用 US$ ${fmtNum(ibitValUsd, 0)} (PM 計 50% MM)</span>`
                    : `<br><span style="color:var(--text-dim);font-size:0.7rem">+ IBIT 獨立衛星 US$ ${fmtNum(ibitValUsd, 0)} (總計 US$ ${fmtNum(grandTotalUsd, 0)})</span>`)
                : "";
            const totalLabel = (ibitShared && ibitValUsd > 0) ? "總資產 (含IBIT共用)：" : "核心總資產：";
            eqEl.innerHTML = `${totalLabel}<br><b>US$ ${fmtNum(totalUsd, 0)}</b><br>≈ NT$ ${fmtNum(totalTwd, 0)}${satNote}`;
        }

        const scUs = PAYLOAD.scheme_c.us;
        const scTw = PAYLOAD.scheme_c.tw;
        const svScale = Number(PAYLOAD.semivol?.active_scale ?? 1.0);
        const quotes = PAYLOAD.quotes || {};

        // SV25_db15 Futures-First Reduction: deduct from MNQ / TMF before ever touching active stocks
        const usRawCoreNotional = usStock + usTotalUsd * Number(scUs.sc_80_target);
        const usTargetCore = usRawCoreNotional * svScale;
        const mnqTargetUsd = Math.max(0, usTargetCore - usStock);
        const usStockCutUsd = Math.max(0, usStock - usTargetCore);

        const twRawCoreNotional = twStock + twTotalTwd * Number(scTw.sc_80_target);
        const twTargetCore = twRawCoreNotional * svScale;
        const tmfTargetTwd = Math.max(0, twTargetCore - twStock);
        const twStockCutTwd = Math.max(0, twStock - twTargetCore);

        const nqPx = Number(quotes.NQ_F) || 21500;
        const twiiPx = Number(quotes.TWII) || 23000;
        const mnqUnitUsd = nqPx * 2.0;
        const tmfUnitTwd = twiiPx * 10.0;
        const mnqTargetQty = Math.round(mnqTargetUsd / mnqUnitUsd);
        const tmfTargetQty = Math.round(tmfTargetTwd / tmfUnitTwd);
        const curMnqQty = Math.round(Number(state.posMnq) || 0);
        const curTmfQty = Math.round(Number(state.posTmf) || 0);
        const mnqActNotional = mnqTargetQty * mnqUnitUsd;
        const tmfActNotional = tmfTargetQty * tmfUnitTwd;
        const mnqCurNotional = Math.abs(curMnqQty) * mnqUnitUsd;
        const tmfCurNotional = Math.abs(curTmfQty) * tmfUnitTwd;
        const mnqRiskNotional = Math.max(mnqActNotional, mnqCurNotional);
        const tmfRiskNotional = Math.max(tmfActNotional, tmfCurNotional);

        const svLast = PAYLOAD.semivol?.last_change;
        const svLastKind = svLast?.trigger_type === "emerg_down" ? "🚨急煞" : "週五";
        const svLastAgo = svLast ? fmtDaysAgo(svLast.date, PAYLOAD.semivol?.asof_date) : "";
        const svLastHtml = svLast
            ? `<div style="color:var(--text-dim);font-size:0.7rem;margin-top:2px">SV ${escapeHtml(svLast.date)} (${(svLast.from_scale * 100).toFixed(0)}%➔${(svLast.to_scale * 100).toFixed(0)}% · ${svLastKind}${svLastAgo ? ` · ${svLastAgo}` : ""})</div>`
            : "";
        const formatScLastHtml = (scCard) => {
            const lc = scCard?.last_signal_change;
            if (!lc) return `<span style="color:var(--text-dim)">--</span>${svLastHtml}`;
            const ago = fmtDaysAgo(lc.date, scCard.date);
            return `<div>SC ${escapeHtml(lc.date)} (${lc.from_lev}x➔${lc.to_lev}x${ago ? ` · ${ago}` : ""})</div>${svLastHtml}`;
        };
        const vixLast = PAYLOAD.cta?.vix_boost_last_change;
        const vixLastHtml = vixLast
            ? `<div style="color:var(--text-dim);font-size:0.7rem;margin-top:2px">VIX×${Number(vixLast.to_mult).toFixed(2)} (${escapeHtml(vixLast.date)})</div>`
            : "";

        const rows = [
            {
                sym: "MNQ",
                desc: "微那指期 (USD)",
                engine: `SC ${scUs.raw_sc_target}x×0.8 × SV ${(svScale * 100).toFixed(0)}%`,
                lastActHtml: formatScLastHtml(scUs),
                pxStr: `${fmtNum(nqPx, 0)} 點`,
                unitStr: `US$ ${fmtNum(mnqUnitUsd, 0)}`,
                targetNotional: `US$ ${fmtNum(mnqTargetUsd, 0)}`,
                targetQty: mnqTargetQty,
                curQty: Math.round(Number(state.posMnq) || 0),
                unitVal: mnqUnitUsd,
                totalAsset: usTotalUsd,
                stockAsset: usStock,
                tgtNotionalRaw: mnqTargetUsd,
                scChanged: Boolean(scUs.signal_changed_today),
            },
            {
                sym: "TMF",
                desc: "微台指期 (TWD)",
                engine: `SC ${scTw.raw_sc_target}x×0.8 × SV ${(svScale * 100).toFixed(0)}%`,
                lastActHtml: formatScLastHtml(scTw),
                pxStr: `${fmtNum(twiiPx, 0)} 點`,
                unitStr: `NT$ ${fmtNum(tmfUnitTwd, 0)}`,
                targetNotional: `NT$ ${fmtNum(tmfTargetTwd, 0)}`,
                targetQty: tmfTargetQty,
                curQty: Math.round(Number(state.posTmf) || 0),
                unitVal: tmfUnitTwd,
                totalAsset: twTotalTwd,
                stockAsset: twStock,
                tgtNotionalRaw: tmfTargetTwd,
                scChanged: Boolean(scTw.signal_changed_today),
            },
        ];

        const ctaMap = { "1OZ": "pos1oz", "10Y": "pos10y", MCL: "posMcl", MGC: "pos1oz", ZN: "pos10y" };
        const pxMap = { "1OZ": quotes.GC_F, MGC: quotes.GC_F, "10Y": quotes.TNX, ZN: quotes.ZN_F, MCL: quotes.CL_F };
        (PAYLOAD.cta?.legs || []).forEach((leg) => {
            const sym = leg.futures_symbol;
            const isDv01 = leg.sizing_mode === "dv01_yield";
            const px = Number(pxMap[sym]) || Number(leg.default_price) || (isDv01 ? 4.25 : 100);
            const unitUsd = isDv01
                ? (Number(leg.unit_notional_usd) || 13888.89)
                : px * Number(leg.multiplier);
            const tgtUsd = totalUsd * Number(leg.active_total_weight);
            const signMult = leg.direction_invert ? -1 : 1;
            const targetQty = Math.round((tgtUsd * signMult) / unitUsd);
            const curQty = Math.round(Number(state[ctaMap[sym]]) || 0);
            const wPctStr = (Number(leg.active_total_weight) * 100).toFixed(1);
            const boostScale = Number(leg.vix_boost_scale || 1.0);
            const boostNote = boostScale > 1.01 ? ` [⚡VIX>${PAYLOAD.cta?.vix_boost_thr || 20} ×${boostScale.toFixed(2)}]` : "";
            const capNote = Number(leg.max_w) >= 0.24 ? "｜債25%上限" : "";
            const engineLabel = leg.direction_invert
                ? `CTA ${wPctStr}%${boostNote}${capNote} (⚠️殖利率反向：債多=空10Y)`
                : `CTA ${wPctStr}%${boostNote} (不受煞車縮減)`;
            const legLc = leg.last_change;
            const legAgo = legLc ? fmtDaysAgo(legLc.date, leg.date) : "";
            const legLastHtml = legLc
                ? `<div>${escapeHtml(legLc.date)} (${(legLc.from_w * 100).toFixed(1)}%➔${(legLc.to_w * 100).toFixed(1)}%${legAgo ? ` · ${legAgo}` : ""})</div>${vixLastHtml}`
                : `<span style="color:var(--text-dim)">--</span>${vixLastHtml}`;
            const pxStr = isDv01 ? `${fmtNum(px, 2)}% (10Y殖利率)` : `${fmtNum(px, 2)}`;
            const unitStr = isDv01 ? `DV01 $10 ≈ US$ ${fmtNum(unitUsd, 0)}` : `US$ ${fmtNum(unitUsd, 0)}`;
            const targetNotional = leg.direction_invert
                ? `US$ ${fmtNum(tgtUsd, 0)} (等值IEF)`
                : `US$ ${fmtNum(tgtUsd, 0)}`;
            rows.push({
                sym,
                desc: leg.futures_name,
                engine: engineLabel,
                lastActHtml: legLastHtml,
                pxStr,
                unitStr,
                targetNotional,
                targetQty,
                curQty,
            });
        });

        const svChanged = Boolean(PAYLOAD.semivol?.triggered_on_latest_bar);
        const actionableFutures = [];
        const tbody = document.getElementById("orders-tbody");
        tbody.innerHTML = rows.map((r) => {
            const diff = r.targetQty - r.curQty;
            let badgeHtml = `<span class="cmd-badge hold">維持不動</span>`;
            if (diff !== 0 && (r.sym === "MNQ" || r.sym === "TMF") && r.curQty >= 0 && !r.scChanged && !svChanged && r.totalAsset > 0) {
                const curLev = (r.stockAsset + r.curQty * r.unitVal) / r.totalAsset;
                const tgtLev = (r.stockAsset + r.tgtNotionalRaw) / r.totalAsset;
                const drift = curLev - tgtLev;
                if (Math.abs(drift) <= 0.15) {
                    const dSign = drift >= 0 ? "+" : "";
                    badgeHtml = `<span class="cmd-badge warn-act">緩衝內可不動 (偏 ${dSign}${drift.toFixed(2)}x)</span>`;
                } else {
                    badgeHtml = diff > 0 ? `<span class="cmd-badge buy">買進 +${diff} 口</span>` : `<span class="cmd-badge sell">賣出 ${diff} 口</span>`;
                    actionableFutures.push({ sym: r.sym, diff });
                }
            } else if (diff > 0) {
                badgeHtml = `<span class="cmd-badge buy">買進 +${diff} 口</span>`;
                actionableFutures.push({ sym: r.sym, diff });
            } else if (diff < 0) {
                badgeHtml = `<span class="cmd-badge sell">賣出 ${diff} 口</span>`;
                actionableFutures.push({ sym: r.sym, diff });
            }
            return `
                <tr>
                    <td><b>${escapeHtml(r.sym)}</b><br><span style="color:var(--text-muted);font-size:0.72rem">${escapeHtml(r.desc)}</span></td>
                    <td style="color:var(--text-muted)">${escapeHtml(r.engine)}</td>
                    <td class="last-act-cell" style="font-size:0.74rem;line-height:1.35;white-space:nowrap">${r.lastActHtml}</td>
                    <td>${r.pxStr} / ${r.unitStr}</td>
                    <td>${r.targetNotional}</td>
                    <td><b>${r.targetQty} 口</b></td>
                    <td>${r.curQty} 口</td>
                    <td>${badgeHtml}</td>
                </tr>`;
        }).join("");

        // Margin Crash Safety Cushion (US IBKR Portfolio Margin vs TW Segregated Futures) & 4-Pool Diagnostics
        const usActTgtPct = (Number(PAYLOAD.system_params?.us_active_weight) || 0.65) * 100;
        const twActTgtPct = (Number(PAYLOAD.system_params?.tw_active_weight) || 0.45) * 100;
        const usShareActual = totalUsd > 0 ? (usTotalUsd / totalUsd) * 100 : 60;
        const twShareActual = 100 - usShareActual;
        const usActRatio = usTotalUsd > 0 ? (usStock / usTotalUsd) * 100 : usActTgtPct;
        const twActRatio = twTotalTwd > 0 ? (twStock / twTotalTwd) * 100 : twActTgtPct;
        const usIntraDeltaUsd = usStock - (usActTgtPct / 100) * usTotalUsd;
        const twIntraDeltaTwd = twStock - (twActTgtPct / 100) * twTotalTwd;

        // US IBKR Portfolio Margin: stock MM 20% + IBIT MM 50% (conservative, if shared) + MNQ MM 8% + CTA MM 8%
        const ctaSumUsd = (PAYLOAD.cta?.legs || []).reduce((acc, l) => acc + totalUsd * Math.abs(Number(l.active_total_weight)), 0);
        const ibitMmUsd = ibitShared ? (0.50 * ibitValUsd) : 0;
        const usMmUsd = 0.20 * usStock + ibitMmUsd + 0.08 * mnqRiskNotional + 0.08 * ctaSumUsd;
        const usMmPct = usTotalUsd > 0 ? (usMmUsd / usTotalUsd) * 100 : 0;
        const usPmDenom = 0.80 * usStock + (ibitShared ? 0.50 * ibitValUsd : 0) + 0.92 * mnqRiskNotional;
        const usPmCushionPct = usPmDenom > 0 ? -((usTotalUsd - usMmUsd) / usPmDenom) * 100 : -999;

        // TW Segregated Futures Margin: TMF MM 12% strictly against pure TWD futures cash
        const twMmPct = twCash > 0 ? ((0.12 * tmfRiskNotional) / twCash) * 100 : 0;
        const tmfCushionPct = tmfRiskNotional > 0 ? -((twCash / tmfRiskNotional - 0.12) / 0.88) * 100 : -999;

        const mnqSafeCls = usPmDenom <= 0
            ? "ok"
            : ((usPmCushionPct <= -15 && usMmPct <= 50) ? "ok" : ((usPmCushionPct <= -11 && usMmPct <= 65) ? "warn" : "danger"));
        const tmfSafeCls = tmfRiskNotional <= 0 ? "ok" : (tmfCushionPct <= -12 ? "ok" : (tmfCushionPct <= -10 ? "warn" : "danger"));
        const mnqBaseNote = (curMnqQty !== mnqTargetQty && mnqRiskNotional > 0)
            ? ` (按較大曝險 ${Math.max(Math.abs(curMnqQty), Math.abs(mnqTargetQty))} 口計)`
            : "";
        const tmfBaseNote = (curTmfQty !== tmfTargetQty && tmfRiskNotional > 0)
            ? ` (按較大曝險 ${Math.max(Math.abs(curTmfQty), Math.abs(tmfTargetQty))} 口計)`
            : "";
        const usPmCushionText = usPmDenom <= 0
            ? `MM ${usMmPct.toFixed(1)}% · 零風險 (無限)`
            : (`MM ${usMmPct.toFixed(1)}% · 單日股期齊崩 ` + (usPmCushionPct <= -100 ? "≤ -100% (歸零不追繳)" : fmtPct(usPmCushionPct, 2)) + mnqBaseNote);
        const tmfCushionText = tmfRiskNotional <= 0
            ? "MM 0.0% · 期貨零曝險 (無限)"
            : (`MM ${twMmPct.toFixed(1)}% · 單日緩衝 ` + (tmfCushionPct <= -100 ? "≤ -100% (歸零不追繳)" : fmtPct(tmfCushionPct, 2)) + tmfBaseNote);

        // Cross-market 60/40 (±8% Q-end/Fri hybrid band -> 52%..68%) vs Intra-market (US 65/35 ±5%, TW 45/55 ±5%)
        const crossDev = Math.abs(usShareActual - 60);
        const crossCls = crossDev <= 8 ? "ok" : "warn";
        const moveUsd = (0.60 * totalUsd - usTotalUsd);
        const crossMsg = crossDev <= 8
            ? "✅ 落於 60/40 (±8% 季末/週五帶) 內，免跨國電匯（平日薪資補偏輕市場）"
            : (moveUsd > 0
                ? `偏離 >8%（觸發跨國校準）：優先補美股約 US$ ${fmtNum(moveUsd, 0)}`
                : `偏離 >8%（觸發跨國校準）：優先補台股約 NT$ ${fmtNum(-moveUsd * fx, 0)}`);

        const usInBand = Math.abs(usActRatio - usActTgtPct) <= 5;
        const twInBand = Math.abs(twActRatio - twActTgtPct) <= 5;
        const usLo = (usActTgtPct - 5).toFixed(0);
        const usHi = (usActTgtPct + 5).toFixed(0);
        const twLo = (twActTgtPct - 5).toFixed(0);
        const twHi = (twActTgtPct + 5).toFixed(0);
        const intraCls = (usInBand && twInBand) ? "ok" : "warn";
        const intraParts = [];
        if (!usInBand) {
            intraParts.push(`美現股 ${usActRatio.toFixed(0)}% (${usIntraDeltaUsd > 0 ? "超配" : "短少"} US$ ${fmtNum(Math.abs(usIntraDeltaUsd), 0)})`);
        }
        if (!twInBand) {
            intraParts.push(`台現股 ${twActRatio.toFixed(0)}% (${twIntraDeltaTwd > 0 ? "超配" : "短少"} NT$ ${fmtNum(Math.abs(twIntraDeltaTwd), 0)})`);
        }
        const intraMsg = (usInBand && twInBand)
            ? `✅ 美 ${usLo}%～${usHi}% / 台 ${twLo}%～${twHi}% 內，免互轉`
            : `季末偏離 ±5%：${intraParts.join("；")}（補回 美${usActTgtPct.toFixed(0)}/${(100 - usActTgtPct).toFixed(0)}・台${twActTgtPct.toFixed(0)}/${(100 - twActTgtPct).toFixed(0)}）`;

        const stockCutWarn = (usStockCutUsd > 100 || twStockCutTwd > 5000)
            ? `<div class="safety-pill danger"><span class="safety-k">⚠️ SV25 深度減碼提示（期貨已歸零）</span><div class="safety-v font-mono">美股現股減 US$${fmtNum(usStockCutUsd, 0)} / 台股現股減 NT$${fmtNum(twStockCutTwd, 0)}</div></div>`
            : "";

        document.getElementById("safety-strip").innerHTML = `
            <div class="safety-pill ${mnqSafeCls}">
                <span class="safety-k">🇺🇸 美股 IBKR PM 維持率與安全墊 (MM &lt;50%｜崩盤紅線 -15%${(ibitShared && ibitValUsd > 0) ? "｜含IBIT 50%MM" : ""})</span>
                <div class="safety-v font-mono">${usPmCushionText}</div>
            </div>
            <div class="safety-pill ${tmfSafeCls}">
                <span class="safety-k">🇹🇼 台股 TMF 單日閃崩安全墊 (MM 12%｜紅線 -12%)</span>
                <div class="safety-v font-mono">${tmfCushionText}</div>
            </div>
            <div class="safety-pill ${crossCls}">
                <span class="safety-k">⚖️ 美台跨市場配比 (美 ${usShareActual.toFixed(1)}% / 台 ${twShareActual.toFixed(1)}%｜±8%預警帶 52%～68%)</span>
                <div class="safety-v">${crossMsg}</div>
            </div>
            <div class="safety-pill ${intraCls}">
                <span class="safety-k">🧩 池內現股/現金比 (美 ${usActRatio.toFixed(0)}% / 台 ${twActRatio.toFixed(0)}%｜目標 美${usActTgtPct.toFixed(0)}/台${twActTgtPct.toFixed(0)} ±5%)</span>
                <div class="safety-v">${intraMsg}</div>
            </div>
            ${stockCutWarn}
        `;

        updateIbitSatelliteCalc(PAYLOAD.ibit_satellite);

        renderUserDriftBanner({
            fx,
            usStock,
            usCash,
            twStock,
            twCash,
            usTotalUsd,
            twTotalTwd,
            totalUsd,
            grandTotalUsd,
            ibitValUsd,
            usShareActual,
            crossDev,
            moveUsd,
            usActRatio,
            twActRatio,
            usActTgtPct,
            twActTgtPct,
            usIntraDeltaUsd,
            twIntraDeltaTwd,
            usInBand,
            twInBand,
            usStockCutUsd,
            twStockCutTwd,
            actionableFutures,
        });
    }

    function renderSchemeCard(elId, card, label) {
        const el = document.getElementById(elId);
        const stateCls = card.in_trend ? "bull" : (card.deep_bear_active ? "bear" : "warning");
        const delta = Number(card.final_target_lev) - Number(card.final_yesterday_lev);
        const deltaStr = Math.abs(delta) < 0.005 ? "維持不變" : `${delta > 0 ? "+" : ""}${delta.toFixed(2)}x`;
        const deltaCls = Math.abs(delta) < 0.005 ? "neutral" : (delta > 0 ? "bull" : "bear");
        const lastChgAgo = card.last_signal_change ? fmtDaysAgo(card.last_signal_change.date, card.date) : "";
        const lastChg = card.last_signal_change
            ? `${card.last_signal_change.date} (${card.last_signal_change.from_lev}x➔${card.last_signal_change.to_lev}x${lastChgAgo ? ` · ${lastChgAgo}` : ""})`
            : "--";

        el.innerHTML = `
            <div class="card-head">
                <div>
                    <h3>${escapeHtml(label)}</h3>
                    <span class="ticker-pill font-mono">${escapeHtml(card.ticker)} ➔ ${escapeHtml(card.futures_symbol)} · ${escapeHtml(card.date)}</span>
                </div>
                <span class="badge ${stateCls}">${escapeHtml(card.state_label)}</span>
            </div>
            <div class="kpi-row">
                <div class="kpi-box">
                    <span class="kpi-label">最新收盤 / 年線乖離</span>
                    <div class="kpi-val font-mono">${fmtNum(card.close, 2)}</div>
                    <div class="kpi-sub font-mono">距 220MA ${fmtPct(card.ma220_dist_pct, 2, true)}</div>
                </div>
                <div class="kpi-box hi">
                    <span class="kpi-label">理論等比有效槓桿 (×0.8 × SV)</span>
                    <div class="kpi-val font-mono">${Number(card.final_target_lev).toFixed(2)}x</div>
                    <div class="kpi-sub font-mono">裸SC ${Number(card.raw_sc_target).toFixed(2)}x · 變動 <span class="badge ${deltaCls}">${deltaStr}</span></div>
                </div>
            </div>
            ${Number(card.sv_scale ?? 1.0) < 0.999 ? `<div class="invert-warn">⚡ 煞車免賣現股：現股減碼額已轉由期貨先扣，實盤口數請直接以區塊一試算表為準。</div>` : ""}
            <div class="mini-stats font-mono">
                <div><span>動能階梯</span><b>${card.step_idx} / ${card.max_steps}</b></div>
                <div><span>冷卻狀態</span><b>${card.cooldown_active ? `餘 ${card.cooldown_remaining} 日` : "已結束"}</b></div>
                <div><span>突破通道上緣</span><b>${fmtNum(card.high_bw, 2)}</b></div>
                <div><span>突破通道下緣</span><b>${fmtNum(card.low_bw, 2)}</b></div>
                <div><span>220MA 年線</span><b>${fmtNum(card.sma_slow_val, 2)}</b></div>
                <div><span>最近SC變階</span><b>${escapeHtml(lastChg)}</b></div>
            </div>
            <div class="callout-note">${escapeHtml(card.explanation)}</div>
        `;
    }

    function renderSemivolSparkline(history) {
        if (!history || history.length < 2) return "";
        const w = 320, h = 64, pad = 6;
        const vals = history.map((x) => Number(x.dv_pct));
        const maxV = Math.max(35, ...vals);
        const minV = Math.min(10, ...vals);
        const span = Math.max(5, maxV - minV);
        const pts = vals.map((v, i) => {
            const x = pad + (i / (vals.length - 1)) * (w - 2 * pad);
            const y = h - pad - ((v - minV) / span) * (h - 2 * pad);
            return `${x.toFixed(1)},${y.toFixed(1)}`;
        }).join(" ");
        const y25 = h - pad - ((25 - minV) / span) * (h - 2 * pad);
        const y294 = h - pad - ((29.41 - minV) / span) * (h - 2 * pad);
        return `
            <svg viewBox="0 0 ${w} ${h}" class="spark-svg" preserveAspectRatio="none">
                <line x1="${pad}" y1="${y25.toFixed(1)}" x2="${w - pad}" y2="${y25.toFixed(1)}" stroke="rgba(16,185,129,0.5)" stroke-dasharray="3,3" stroke-width="1"/>
                ${y294 > 2 ? `<line x1="${pad}" y1="${y294.toFixed(1)}" x2="${w - pad}" y2="${y294.toFixed(1)}" stroke="rgba(245,158,11,0.55)" stroke-dasharray="2,3" stroke-width="1"/>` : ""}
                <polyline fill="none" stroke="#3b82f6" stroke-width="2" points="${pts}"/>
            </svg>`;
    }

    function renderSemivolCard(sv) {
        const el = document.getElementById("card-sv25");
        const activePct = (Number(sv.active_scale) * 100).toFixed(0);
        const rawPct = (Number(sv.raw_scale) * 100).toFixed(0);
        const svAgo = sv.last_change ? fmtDaysAgo(sv.last_change.date, sv.asof_date) : "";
        const svKind = sv.last_change?.trigger_type === "emerg_down" ? "🚨平日急煞" : "週五例行";
        const lastChg = sv.last_change
            ? `${sv.last_change.date} (${(sv.last_change.from_scale * 100).toFixed(0)}%➔${(sv.last_change.to_scale * 100).toFixed(0)}% · ${svKind}${svAgo ? ` · ${svAgo}` : ""})`
            : "近期無觸發";
        const friAlert = sv.emerg_triggered_on_latest_bar
            ? `<span class="badge bear">🚨 本日觸發平日急煞 (降幅≥25%)</span>`
            : (sv.would_trigger_friday
                ? `<span class="badge warning">⚠️ 若週五收盤維持將調倉</span>`
                : `<span class="badge neutral">在 15% 死區內 (免動作)</span>`);
        const emergTxt = sv.dv_to_emerg_down_pct ? `> ${sv.dv_to_emerg_down_pct}%` : "無須急煞/已近底";

        el.innerHTML = `
            <div class="card-head">
                <div>
                    <h3>⚡ 引擎 ④：SV25_db15 下行煞車 (+平日急煞25%)</h3>
                    <span class="ticker-pill font-mono">週五15%死區 · 週一~四急跌≥25%立即急煞 · ${escapeHtml(sv.asof_date)}</span>
                </div>
                <span class="badge ${escapeHtml(sv.status_class)}">${escapeHtml(sv.status_label)}</span>
            </div>
            <div class="kpi-row">
                <div class="kpi-box">
                    <span class="kpi-label">21日下行半波動 (目標 ≤25%)</span>
                    <div class="kpi-val font-mono">${fmtPct(sv.downside_semivol_pct, 2)}</div>
                    <div class="kpi-sub font-mono">即時未鎖比例 ${rawPct}%</div>
                </div>
                <div class="kpi-box hi">
                    <span class="kpi-label">現行鎖定倍率</span>
                    <div class="kpi-val font-mono">${activePct}%</div>
                    <div class="kpi-sub">${friAlert}</div>
                </div>
            </div>
            <div class="sparkline-box">
                <div class="spark-head font-mono"><span>近 45 日下行半波動走勢</span><span>綠線25% / 橘線29.4%</span></div>
                ${renderSemivolSparkline(sv.history)}
            </div>
            <div class="mini-stats font-mono">
                <div><span>週五下檔 / 平日急煞</span><b>${sv.dv_to_step_down_pct ? `>${sv.dv_to_step_down_pct}%` : "已觸底"} · 🚨${emergTxt}</b></div>
                <div><span>週五上檔解鎖門檻</span><b>${sv.dv_to_step_up_pct ? `≤ ${sv.dv_to_step_up_pct}%` : "已滿載 100%"}</b></div>
                <div><span>最近煞車動作</span><b style="grid-column:span 1">${escapeHtml(lastChg)}</b></div>
                <div><span>年化交易日基數</span><b>${sv.annualized_td} 日</b></div>
            </div>
            <div class="callout-note">U9/U10 規則：週一～四單日暴跌使目標降幅 ≥25% 立即啟動急煞（上檔解鎖僅限週五），不阻擋 V 轉暴漲；優先扣減 MNQ / TMF，CTA 保持 100% 獨立。</div>
        `;
    }

    function renderIbitSparkline(history) {
        if (!history || history.length < 2) return "";
        const w = 320, h = 68, pad = 6;
        const allVals = [];
        history.forEach((x) => {
            if (Number.isFinite(Number(x.close))) allVals.push(Number(x.close));
            if (x.sma50 !== null && x.sma50 !== undefined && Number.isFinite(Number(x.sma50))) allVals.push(Number(x.sma50));
        });
        if (allVals.length < 2) return "";
        const maxV = Math.max(...allVals);
        const minV = Math.min(...allVals);
        const span = Math.max(100, maxV - minV);
        const toX = (i) => pad + (i / (history.length - 1)) * (w - 2 * pad);
        const toY = (v) => h - pad - ((v - minV) / span) * (h - 2 * pad);
        const pxPts = history.map((x, i) => `${toX(i).toFixed(1)},${toY(Number(x.close)).toFixed(1)}`).join(" ");
        const maPts = history
            .map((x, i) => (x.sma50 !== null && x.sma50 !== undefined && Number.isFinite(Number(x.sma50))) ? `${toX(i).toFixed(1)},${toY(Number(x.sma50)).toFixed(1)}` : null)
            .filter(Boolean)
            .join(" ");
        return `
            <svg viewBox="0 0 ${w} ${h}" class="spark-svg" preserveAspectRatio="none">
                ${maPts ? `<polyline fill="none" stroke="rgba(245,158,11,0.8)" stroke-dasharray="3,2" stroke-width="1.6" points="${maPts}"/>` : ""}
                <polyline fill="none" stroke="#3b82f6" stroke-width="2" points="${pxPts}"/>
            </svg>`;
    }

    function updateIbitSatelliteCalc(sat) {
        const box = document.getElementById("ibit-action-box");
        const kpiBox = document.getElementById("ibit-budget-kpi");
        if (!box || !sat) return;
        const fx = Math.max(1, Number(state.fx) || 32.5);
        const usStock = Math.max(0, Number(state.usStock) || 0);
        const usCash = Math.max(0, Number(state.usCash) || 0);
        const twTotalTwd = Math.max(0, Number(state.twStock) || 0) + Math.max(0, Number(state.twCash) || 0);
        const ibitValUsd = Math.max(0, Number(state.ibitValUsd) || 0);
        const grandTotalUsd = usStock + usCash + ibitValUsd + twTotalTwd / fx;

        const tgtW = Number(sat.target_weight) || 0.05;
        const capW = Number(sat.trim_cap) || 0.08;
        const tgtUsd = grandTotalUsd * tgtW;
        const capUsd = grandTotalUsd * capW;
        const curPct = grandTotalUsd > 0 ? (ibitValUsd / grandTotalUsd) * 100 : 0;
        const ibPx = Number(sat.ibit_price) || 0;
        const tgtShares = ibPx > 0 ? Math.floor(tgtUsd / ibPx) : 0;
        const on = Boolean(sat.active_signal_on);

        if (kpiBox) {
            kpiBox.innerHTML = `
                <div><span>5% 目標預算</span><b>US$ ${fmtNum(tgtUsd, 0)}</b></div>
                <div><span>8% 單向收割線</span><b>US$ ${fmtNum(capUsd, 0)}</b></div>
                <div><span>目前佔比 / 股數</span><b>${curPct.toFixed(2)}%${ibPx > 0 && ibitValUsd > 0 ? ` (≈${fmtNum(ibitValUsd / ibPx, 0)}股)` : ""}</b></div>
                <div><span>IBIT 參考價</span><b>${ibPx > 0 ? `US$ ${fmtNum(ibPx, 2)}` : "--"}</b></div>
            `;
        }

        let cls = "neutral";
        let html = "";
        if (!on) {
            if (ibitValUsd > 0) {
                cls = "sell";
                const sellSh = ibPx > 0 ? Math.max(1, Math.round(ibitValUsd / ibPx)) : 0;
                const cp = sellSh > 0 ? ` <button type="button" class="copy-sh-btn" data-copy="${sellSh}">📋 複製 ${sellSh}股</button>` : "";
                html = `🔴 <b>翻空清倉指令</b>：BTC 週五收盤在 50MA 以下，請於週一賣出全部 <b>US$ ${fmtNum(ibitValUsd, 0)}</b> IBIT 轉停 USD 短債${cp}`;
            } else {
                cls = "neutral";
                html = `🟡 <b>維持空手停短債</b>：BTC-USD ≤ 50MA，目前無需持有 IBIT（預備 5% 預算約 <b>US$ ${fmtNum(tgtUsd, 0)}</b>，翻多時約 ${ibPx > 0 ? `${fmtNum(tgtShares, 0)} 股` : "--"}）。`;
            }
        } else if (curPct >= capW * 100) {
            cls = "warn";
            const trimUsd = Math.max(0, ibitValUsd - tgtUsd);
            const trimSh = ibPx > 0 ? Math.floor(trimUsd / ibPx) : 0;
            const cp = trimSh > 0 ? ` <button type="button" class="copy-sh-btn" data-copy="${trimSh}">📋 複製 ${trimSh}股</button>` : "";
            html = `✂️ <b>觸發單向收割 (≥${(capW * 100).toFixed(0)}%)</b>：IBIT 已達 <b>${curPct.toFixed(1)}%</b>！請賣出 <b>US$ ${fmtNum(trimUsd, 0)}</b> 拉回 ${(tgtW * 100).toFixed(0)}%，獲利匯回美／台主盤${cp}`;
        } else if (ibitValUsd <= 0) {
            cls = "bull";
            const cp = tgtShares > 0 ? ` <button type="button" class="copy-sh-btn" data-copy="${tgtShares}">📋 複製 ${tgtShares}股</button>` : "";
            html = `🟢 <b>趨勢多頭可進場</b>：BTC &gt; 50MA，現貨買進 5% IBIT 約 <b>US$ ${fmtNum(tgtUsd, 0)}</b>（參考 <b>${ibPx > 0 ? `${fmtNum(tgtShares, 0)} 股` : "--"}</b>，嚴禁槓桿）${cp}`;
        } else if (ibitValUsd < tgtUsd) {
            cls = "bull";
            html = `🟢 <b>續抱不補血</b>：目前持有 <b>US$ ${fmtNum(ibitValUsd, 0)} (${curPct.toFixed(1)}%)</b> 低於 5% 目標，依「永不補血」原則<b>禁止從主盤補錢</b>，靜待自然波動。`;
        } else {
            cls = "bull";
            html = `🟢 <b>續抱鎖定中</b>：目前 <b>${curPct.toFixed(1)}%</b> 介於 5%～8% 區間，繼續持有不動（突破 <b>US$ ${fmtNum(capUsd, 0)}</b> 才單向收割）。`;
        }
        box.className = `ibit-action-box font-mono ${cls}`;
        box.innerHTML = html;
        attachCopyShareHandlers(box);
    }

    function renderIbitSatellite(sat) {
        const section = document.getElementById("ibit-satellite-section");
        const body = document.getElementById("ibit-satellite-body");
        const tag = document.getElementById("ibit-status-tag");
        const sub = document.getElementById("ibit-rule-sub");
        if (!section || !body) return;
        if (!sat) {
            section.classList.add("hidden");
            return;
        }
        section.classList.remove("hidden");
        if (sub && sat.rule_summary) sub.textContent = sat.rule_summary;
        if (tag) {
            tag.textContent = sat.degraded
                ? "BTC DATA DEGRADED"
                : (sat.active_signal_on ? "BTC > 50MA · ON (5%)" : "BTC ≤ 50MA · OFF (0%)");
        }

        const existingInp = document.getElementById("in-ibit-val");
        if (existingInp && document.activeElement === existingInp) {
            updateIbitSatelliteCalc(sat);
            return;
        }

        const dist = sat.dist_to_50ma_pct;
        const ibAgo = sat.last_change ? fmtDaysAgo(sat.last_change.date, sat.asof_date) : "";
        const lastChg = sat.last_change
            ? `${sat.last_change.date} (${sat.last_change.from_on ? "多➔空" : "空➔多"}${ibAgo ? ` · ${ibAgo}` : ""})`
            : "近期無切換";
        const lastTrigPx = (sat.last_change && Number.isFinite(Number(sat.last_change.btc_close)) && Number.isFinite(Number(sat.last_change.sma_50)))
            ? `$${fmtNum(sat.last_change.btc_close, 0)} vs 50MA $${fmtNum(sat.last_change.sma_50, 0)}`
            : "--";
        const previewBadge = sat.would_flip_friday
            ? `<span class="badge warning">⚠️ 盤中預告：若週五維持將翻${sat.raw_signal_on ? "多" : "空"}</span>`
            : `<span class="badge neutral">鎖定週五 ${escapeHtml(sat.latest_friday_date || "--")}</span>`;

        const ibitShared = Boolean(state.ibitShareUsPool);
        const modePill = ibitShared
            ? "已併入美股期貨池共用 · PM 按 50% MM 計"
            : "IBIT 現貨獨立計算 · 不計入核心保證金";
        body.innerHTML = `
            <div class="ibit-grid">
                <div class="panel engine-card">
                    <div class="card-head">
                        <div>
                            <h3>BTC-USD 50MA 週五趨勢燈號</h3>
                            <span class="ticker-pill font-mono">資料日 ${escapeHtml(sat.asof_date || "--")} · 上次翻轉 ${escapeHtml(lastChg)}</span>
                        </div>
                        <span class="badge ${escapeHtml(sat.status_class || "neutral")}">${escapeHtml(sat.status_label || "--")}</span>
                    </div>
                    <div class="kpi-row">
                        <div class="kpi-box">
                            <span class="kpi-label">BTC-USD 最新日收 (UTC)</span>
                            <div class="kpi-val font-mono">${sat.btc_close ? `$${fmtNum(sat.btc_close, 0)}` : "--"}</div>
                            <div class="kpi-sub font-mono">${previewBadge}</div>
                        </div>
                        <div class="kpi-box hi">
                            <span class="kpi-label">50 日均線 (50MA)</span>
                            <div class="kpi-val font-mono">${sat.btc_sma50 ? `$${fmtNum(sat.btc_sma50, 0)}` : "--"}</div>
                            <div class="kpi-sub font-mono">乖離 ${dist !== null && dist !== undefined ? fmtPct(dist, 2, true) : "--"}</div>
                        </div>
                    </div>
                    <div class="sparkline-box">
                        <div class="spark-head font-mono"><span>近 60 日 BTC-USD vs 50MA</span><span>藍線 BTC / 橘線 50MA</span></div>
                        ${renderIbitSparkline(sat.history)}
                    </div>
                    <div class="mini-stats font-mono">
                        <div><span>最近翻轉</span><b>${escapeHtml(lastChg)}</b></div>
                        <div><span>觸發當時價位</span><b>${escapeHtml(lastTrigPx)}</b></div>
                    </div>
                </div>

                <div class="panel engine-card">
                    <div class="card-head">
                        <div>
                            <h3>IBIT 部位試算 &amp; 永不補血監測</h3>
                            <span class="ticker-pill font-mono">${modePill}</span>
                        </div>
                        <span class="badge purple">上限 8% 單向收割</span>
                    </div>
                    <div class="ibit-input-row">
                        <label for="in-ibit-val">目前持有 IBIT 市值 (USD)</label>
                        <input type="number" id="in-ibit-val" class="font-mono" value="${Number(state.ibitValUsd) || 0}" min="0" step="any" placeholder="0">
                    </div>
                    <label style="display:flex;align-items:center;gap:8px;margin:-4px 0 10px;font-size:0.78rem;color:var(--text-dim);cursor:pointer;">
                        <input type="checkbox" id="chk-ibit-share-us"${ibitShared ? " checked" : ""} style="width:15px;height:15px;accent-color:var(--accent,#3b82f6);cursor:pointer;">
                        <span><b>IBIT 併入美股期貨池共用</b>（自動計入美股總額與 IBKR PM，現金欄請勿重複填入 IBIT）</span>
                    </label>
                    <div id="ibit-budget-kpi" class="mini-stats font-mono"></div>
                    <div id="ibit-action-box" class="ibit-action-box font-mono neutral"></div>
                    <div class="callout-note">鐵律：IBIT 跌破 5% <b>絕不從主盤補錢</b>（一生最差損失封頂初始 5%）；唯有突破 8% 時單向收割超額利潤回美／台主盤。</div>
                </div>
            </div>
        `;

        const inp = document.getElementById("in-ibit-val");
        if (inp) {
            const onIbitEdit = () => {
                const v = parseFloat(inp.value);
                state.ibitValUsd = Number.isFinite(v) && v >= 0 ? v : 0;
                syncIbitControlsFromState(inp);
                saveState(state);
                renderCalculatorOutputs();
            };
            inp.addEventListener("input", onIbitEdit);
            inp.addEventListener("change", onIbitEdit);
        }
        const chkShare = document.getElementById("chk-ibit-share-us");
        if (chkShare) {
            chkShare.addEventListener("change", () => {
                state.ibitShareUsPool = Boolean(chkShare.checked);
                syncIbitControlsFromState(chkShare);
                saveState(state);
                renderIbitSatellite(sat);
                renderCalculatorOutputs();
            });
        }
        syncIbitControlsFromState();
        updateIbitSatelliteCalc(sat);
    }

    function renderCtaSection(cta) {
        const vixTag = cta.vix_boost_label ? ` ｜ ${cta.vix_boost_label}` : "";
        const vbLast = cta.vix_boost_last_change;
        const vbLastAgo = vbLast ? fmtDaysAgo(vbLast.date, cta.asof_date) : "";
        const vbLastNote = vbLast
            ? `VIX倍率最近切換：${vbLast.date} (×${Number(vbLast.from_mult).toFixed(2)}➔×${Number(vbLast.to_mult).toFixed(2)}${vbLastAgo ? ` · ${vbLastAgo}` : ""})`
            : "";
        document.getElementById("cta-rule-sub").textContent = `${cta.rule_summary}（資料日：${cta.asof_date}${vixTag}${vbLastNote ? ` ｜ ${vbLastNote}` : ""}）`;
        document.getElementById("cta-gross-tag").textContent = `總CTA曝險 ${(cta.total_abs_weight * 100).toFixed(1)}% (美股池 ${(cta.total_us_gross * 100).toFixed(1)}%)`;

        const grid = document.getElementById("cta-grid");
        grid.innerHTML = (cta.legs || []).map((leg) => {
            const wTot = Number(leg.active_total_weight) * 100;
            const wUs = Number(leg.active_us_weight) * 100;
            const rawTot = Number(leg.raw_total_weight) * 100;
            const boostScale = Number(leg.vix_boost_scale || 1.0);
            const baseWTot = leg.base_active_total_weight !== undefined ? (Number(leg.base_active_total_weight) * 100).toFixed(1) : null;
            const capPct = leg.max_w ? Math.round(Number(leg.max_w) * 100) : 15;
            const boostSub = (boostScale > 1.01 && baseWTot !== null)
                ? ` · 基礎${baseWTot}%×${boostScale.toFixed(2)}`
                : "";
            const legAgo = leg.last_change ? fmtDaysAgo(leg.last_change.date, leg.date) : "";
            const lastStr = leg.last_change
                ? `${leg.last_change.date} (${(leg.last_change.from_w * 100).toFixed(1)}%➔${(leg.last_change.to_w * 100).toFixed(1)}%${legAgo ? ` · ${legAgo}` : ""})`
                : "--";
            const trigBadge = leg.triggered_on_latest_bar
                ? `<span class="badge warning">⚡ 本日觸發調倉</span>`
                : (leg.would_trigger_friday ? `<span class="badge purple">週五預期變動</span>` : `<span class="badge neutral">5% 死區內免動</span>`);
            const invNote = leg.direction_invert
                ? `<div class="invert-warn">⚠️ 實盤 <b>10Y</b> 為殖利率合約，下單方向與 IEF 相反（${wTot > 0.01 ? "目前 IEF 做多 ➔ 應放空 10Y" : (wTot < -0.01 ? "目前 IEF 做空 ➔ 應做多 10Y" : "目前空手 0 口")}）</div>`
                : "";
            return `
                <article class="panel engine-card">
                    <div class="card-head">
                        <div>
                            <h3>${escapeHtml(leg.name)} (${escapeHtml(leg.futures_symbol)})</h3>
                            <span class="ticker-pill font-mono">訊號 ${escapeHtml(leg.signal_ticker)} · 上限±${capPct}% · ${escapeHtml(leg.date)}</span>
                        </div>
                        <span class="badge ${escapeHtml(leg.direction_class)}">${escapeHtml(leg.direction_label)}</span>
                    </div>
                    <div class="kpi-row">
                        <div class="kpi-box">
                            <span class="kpi-label">訊號收盤 / 63日波動</span>
                            <div class="kpi-val font-mono">${fmtNum(leg.close, 2)}</div>
                            <div class="kpi-sub font-mono">Vol ${fmtPct(leg.vol_63d_pct, 2)}</div>
                        </div>
                        <div class="kpi-box hi">
                            <span class="kpi-label">週五鎖定權重 (總資產)</span>
                            <div class="kpi-val font-mono">${fmtPct(wTot, 2, true)}</div>
                            <div class="kpi-sub font-mono">佔美股池 ${fmtPct(wUs, 1, true)}${escapeHtml(boostSub)}</div>
                        </div>
                    </div>
                    <div class="mini-stats font-mono">
                        <div><span>126MA 乖離</span><b>${fmtPct(leg.dist_126_pct, 2, true)}</b></div>
                        <div><span>200MA 乖離</span><b>${fmtPct(leg.dist_200_pct, 2, true)}</b></div>
                        <div><span>即時目標權重</span><b>${fmtPct(rawTot, 2, true)}</b></div>
                        <div><span>死區狀態</span><b>${trigBadge}</b></div>
                        <div><span>最近調倉</span><b>${escapeHtml(lastStr)}</b></div>
                    </div>
                    ${invNote}
                    <div class="callout-note font-mono">基礎倉位最近調倉：${escapeHtml(lastStr)}${vbLastNote ? ` ｜ ${escapeHtml(vbLastNote)}` : ""}</div>
                </article>`;
        }).join("");
    }

    function parseHeldEntries(rawStr) {
        const normalized = String(rawStr || "").replace(/([@:=：])\s+(?=\d)/g, "$1");
        const tokens = normalized.split(/[,\s，;；\n]+/).filter(Boolean);
        const entries = [];
        const seen = new Set();
        tokens.forEach((tok) => {
            const m = tok.trim().match(/^([A-Za-z0-9.\-]+?)(?:([@:=：])([\d.]+))?$/);
            if (!m) return;
            const sym = m[1].toUpperCase();
            if (!sym || seen.has(sym)) return;
            seen.add(sym);
            const sep = m[2];
            const num = m[3] !== undefined ? parseFloat(m[3]) : null;
            const cleanNum = Number.isFinite(num) && num > 0 ? num : null;
            if (sep === "@") {
                entries.push({ symbol: sym, shares: cleanNum, value: null, entryMode: "shares" });
            } else {
                entries.push({ symbol: sym, shares: null, value: cleanNum, entryMode: "value" });
            }
        });
        return entries;
    }

    function getStockPrice(scr, sym) {
        const key = String(sym || "").toUpperCase();
        if (!key || !scr) return null;
        const pm = scr.price_map && Number(scr.price_map[key]);
        if (Number.isFinite(pm) && pm > 0) return pm;
        const row = (scr.ranked || []).find((r) => String(r.ticker).toUpperCase() === key);
        const cl = row && Number(row.close);
        return Number.isFinite(cl) && cl > 0 ? cl : null;
    }

    function resolveHeldEntries(scr, rawStr) {
        return parseHeldEntries(rawStr).map((e) => {
            const price = getStockPrice(scr, e.symbol);
            if (e.entryMode === "shares" && e.shares && e.shares > 0) {
                if (price && price > 0) {
                    return {
                        ...e,
                        price,
                        value: e.shares * price,
                        estShares: e.shares,
                        priceMissing: false,
                    };
                }
                return {
                    ...e,
                    price: null,
                    value: null,
                    estShares: e.shares,
                    priceMissing: true,
                };
            }
            const estShares = e.value && e.value > 0 && price && price > 0 ? e.value / price : null;
            return {
                ...e,
                price,
                value: e.value,
                estShares,
                priceMissing: false,
            };
        });
    }

    function formatSharesCompact(sh) {
        const n = Number(sh);
        if (!Number.isFinite(n) || n <= 0) return "";
        if (Math.abs(n - Math.round(n)) < 1e-4) return String(Math.round(n));
        return n.toFixed(4).replace(/\.?0+$/, "");
    }

    function formatTwShares(sh) {
        const n = Math.max(0, Math.floor(Number(sh) || 0));
        if (n <= 0) return "0 股";
        if (n >= 1000) {
            const lots = Math.floor(n / 1000);
            const odd = n % 1000;
            return odd > 0 ? `${lots}張+${odd}股 (${fmtNum(n, 0)}股)` : `${lots}張 (${fmtNum(n, 0)}股)`;
        }
        return `${fmtNum(n, 0)} 股 (零股)`;
    }

    function calcOrderShares(amt, price, isTw, { isFullSell = false, heldShares = null } = {}) {
        const px = Number(price);
        const a = Number(amt);
        if (isFullSell) {
            if (heldShares && heldShares > 0) {
                const sh = isTw ? Math.round(heldShares) : Number(Number(heldShares).toFixed(4));
                const lbl = isTw ? formatTwShares(sh) : `${fmtNum(sh, Number.isInteger(sh) ? 0 : 2)} 股`;
                return { sh, label: `全清 ${lbl}`, estCost: px > 0 ? sh * px : a, copyVal: formatSharesCompact(sh) };
            }
            if (px > 0 && a > 0) {
                const sh = Math.max(1, Math.round(a / px));
                const lbl = isTw ? formatTwShares(sh) : `${fmtNum(sh, 0)} 股`;
                return { sh, label: `全清 (估≈${lbl})`, estCost: sh * px, copyVal: String(sh) };
            }
            return { sh: null, label: "全數清倉", estCost: Math.max(0, a || 0), copyVal: "" };
        }
        if (!(px > 0) || !(a > 0)) {
            return { sh: null, label: "--", estCost: 0, copyVal: "" };
        }
        const sh = Math.floor(a / px);
        const label = isTw ? formatTwShares(sh) : `${fmtNum(sh, 0)} 股`;
        return { sh, label, estCost: sh * px, copyVal: sh > 0 ? String(sh) : "" };
    }

    function attachCopyShareHandlers(container) {
        if (!container) return;
        container.querySelectorAll(".copy-sh-btn[data-copy]").forEach((btn) => {
            btn.addEventListener("click", () => {
                const text = btn.getAttribute("data-copy");
                if (!text) return;
                const markDone = () => {
                    const prev = btn.textContent;
                    btn.textContent = "✅ 已複製";
                    btn.classList.add("copied");
                    setTimeout(() => {
                        btn.textContent = prev;
                        btn.classList.remove("copied");
                    }, 1200);
                };
                if (navigator.clipboard && navigator.clipboard.writeText) {
                    navigator.clipboard.writeText(text).then(markDone).catch(() => {});
                } else {
                    const ta = document.createElement("textarea");
                    ta.value = text;
                    document.body.appendChild(ta);
                    ta.select();
                    try { document.execCommand("copy"); } catch {}
                    document.body.removeChild(ta);
                    markDone();
                }
            });
        });
    }

    function updatePoolSyncNotes(counts = null) {
        const pairs = [
            { mkt: "us", flag: Boolean(state.autoSyncUsPool), elId: "us-stock-sync-note", cur: "US$", val: state.usStock, holdKey: "heldUs" },
            { mkt: "tw", flag: Boolean(state.autoSyncTwPool), elId: "tw-stock-sync-note", cur: "NT$", val: state.twStock, holdKey: "heldTw" },
        ];
        pairs.forEach((p) => {
            const el = document.getElementById(p.elId);
            if (!el) return;
            const scr = PAYLOAD?.screener?.[p.mkt];
            const cnt = counts ? counts[p.mkt] : (scr ? resolveHeldEntries(scr, state[p.holdKey] || "").filter((e) => (e.value || 0) > 0).length : 0);
            if (p.flag && cnt > 0) {
                el.classList.remove("hidden");
                el.textContent = `🔗 已由下方 ${cnt} 檔個股自動加總 (=${p.cur} ${fmtNum(p.val, 0)})`;
            } else {
                el.classList.add("hidden");
                el.textContent = "";
            }
        });
    }

    function syncAutoPoolsFromHoldings(renderCalc = false, silentInit = false) {
        if (!PAYLOAD?.screener) return false;
        let changed = false;
        const counts = { us: 0, tw: 0 };
        [
            { mkt: "us", flagKey: "autoSyncUsPool", holdKey: "heldUs", poolKey: "usStock", inputId: "in-us-stock" },
            { mkt: "tw", flagKey: "autoSyncTwPool", holdKey: "heldTw", poolKey: "twStock", inputId: "in-tw-stock" },
        ].forEach((cfg) => {
            const scr = PAYLOAD.screener[cfg.mkt];
            const resolved = resolveHeldEntries(scr, state[cfg.holdKey] || "");
            const valid = resolved.filter((e) => (e.value || 0) > 0);
            counts[cfg.mkt] = valid.length;
            if (state[cfg.flagKey] && valid.length > 0) {
                const sumVal = Math.round(valid.reduce((acc, e) => acc + e.value, 0));
                if (sumVal > 0 && Math.round(Number(state[cfg.poolKey]) || 0) !== sumVal) {
                    state[cfg.poolKey] = sumVal;
                    changed = true;
                }
                const inp = document.getElementById(cfg.inputId);
                if (inp && document.activeElement !== inp && Number(inp.value) !== state[cfg.poolKey]) {
                    inp.value = state[cfg.poolKey];
                }
            }
        });
        if (changed) saveState(state, silentInit ? { skipCloudPush: true, preserveTimestamp: true } : undefined);
        updatePoolSyncNotes(counts);
        if (renderCalc) renderCalculatorOutputs();
        return changed;
    }

    function computeDiffClient(ranked, heldEntries, topN, bufferN) {
        const bySym = {};
        ranked.forEach((r) => { bySym[String(r.ticker).toUpperCase()] = r; });

        const keep = [], sell = [];
        heldEntries.forEach((entry) => {
            const sym = entry.symbol;
            const row = bySym[sym];
            if (row && Number(row.rank) <= bufferN && row.rev_filter_pass !== false) {
                keep.push({ ...row, heldValue: entry.value, heldShares: entry.estShares, entryMode: entry.entryMode, refPrice: entry.price });
            } else {
                sell.push({
                    ticker: sym,
                    name: row ? row.name : sym,
                    heldValue: entry.value,
                    heldShares: entry.estShares,
                    entryMode: entry.entryMode,
                    refPrice: entry.price,
                    reason: row && row.rev_filter_pass === false ? "營收末20%剔除" : `跌出前${bufferN}`,
                });
            }
        });

        const keepSet = new Set(keep.map((r) => String(r.ticker).toUpperCase()));
        const buy = [];
        const need = Math.max(0, topN - keep.length);
        for (const r of ranked) {
            if (buy.length >= need) break;
            const sym = String(r.ticker).toUpperCase();
            if (!keepSet.has(sym) && r.rev_filter_pass !== false) {
                buy.push(r);
            }
        }
        return { keep, sell, buy };
    }

    function getRankTiltWeights(k, hi = 1.30, lo = 0.70) {
        if (k <= 0) return [];
        if (k === 1 || Math.abs(hi - lo) < 1e-9) return Array(k).fill(1.0 / k);
        const raw = [];
        let sum = 0;
        for (let i = 0; i < k; i += 1) {
            const v = hi + ((lo - hi) * i) / (k - 1);
            raw.push(v);
            sum += v;
        }
        return raw.map((v) => v / sum);
    }

    function computeSlotTargetsForSelection(items, poolAmt, scr = null) {
        const out = {};
        if (!items || items.length === 0) return out;
        const hi = Number(scr?.rank_tilt_hi) || 1.30;
        const lo = Number(scr?.rank_tilt_lo) || 0.70;
        const bySymRank = {};
        (scr?.ranked || []).forEach((r) => {
            bySymRank[String(r.ticker).toUpperCase()] = Number(r.rank) || 999;
        });
        const sorted = items
            .map((it) => {
                const sym = String(it.ticker || it.symbol || it.key || "").toUpperCase();
                const rk = Number(it.rank) || bySymRank[sym] || 999;
                return { sym, rank: rk };
            })
            .sort((a, b) => a.rank - b.rank);
        const wts = getRankTiltWeights(sorted.length, hi, lo);
        sorted.forEach((it, idx) => {
            const w = wts[idx];
            out[it.sym] = {
                weight: w,
                pct: w * 100.0,
                amt: Math.max(0, Number(poolAmt) || 0) * w,
                posRank: idx + 1,
            };
        });
        return out;
    }

    function buildTargetMapForHeld(scr, poolAmt, heldEntries) {
        if (!heldEntries || heldEntries.length === 0) {
            const topPicks = (scr?.ranked || []).filter((r) => r.rev_filter_pass !== false).slice(0, Number(scr?.top_n) || 10);
            return computeSlotTargetsForSelection(topPicks, poolAmt, scr);
        }
        const diff = computeDiffClient(scr?.ranked || [], heldEntries, Number(scr?.top_n) || 10, Number(scr?.buffer_n) || 20);
        const activeTargetSet = [...diff.keep, ...diff.buy];
        const map = computeSlotTargetsForSelection(activeTargetSet, poolAmt, scr);
        heldEntries.forEach((e) => {
            if (!map[e.symbol]) {
                const fallbackW = 1.0 / Math.max(1, Number(scr?.top_n) || 10);
                map[e.symbol] = { weight: fallbackW, pct: fallbackW * 100.0, amt: poolAmt * fallbackW, posRank: 99 };
            }
        });
        return map;
    }

    function waterFillToTargets(items, cash) {
        // Equalize cur / target ratio upward from lowest ratio up to 1.0 (handles RankTilt targets cleanly)
        const alloc = {};
        items.forEach((it) => { alloc[it.key] = 0; });
        let rem = Math.max(0, Number(cash) || 0);
        if (rem <= 1e-6) return { alloc, rem: 0 };

        const defs = items
            .map((it) => {
                const cur = Math.max(0, Number(it.cur) || 0);
                const tgt = Math.max(0, Number(it.target) || 0);
                return { key: it.key, cur, tgt, ratio: tgt > 0 ? cur / tgt : 1.0 };
            })
            .filter((it) => it.tgt > 0 && it.ratio < 1.0 - 1e-9)
            .sort((a, b) => a.ratio - b.ratio);
        if (defs.length === 0) return { alloc, rem };

        let cumTgt = 0;
        for (let i = 0; i < defs.length && rem > 1e-6; i += 1) {
            cumTgt += defs[i].tgt;
            const curR = defs[i].ratio;
            const nextR = i + 1 < defs.length ? Math.min(1.0, defs[i + 1].ratio) : 1.0;
            const dR = Math.max(0, nextR - curR);
            if (dR <= 1e-9) continue;
            const needed = dR * cumTgt;
            const stepR = rem >= needed ? dR : rem / cumTgt;
            for (let j = 0; j <= i; j += 1) {
                const addAmt = stepR * defs[j].tgt;
                defs[j].cur += addAmt;
                defs[j].ratio += stepR;
                alloc[defs[j].key] += addAmt;
            }
            rem -= stepR * cumTgt;
        }
        return { alloc, rem: Math.max(0, rem) };
    }

    function waterFillUpToCap(items, cash, targetCap) {
        return waterFillToTargets(items.map((it) => ({ ...it, target: targetCap })), cash);
    }

    function getScreenerPoolSizing(scr, isTw, heldEntries = []) {
        const enteredPool = isTw ? Math.max(0, Number(state.twStock) || 0) : Math.max(0, Number(state.usStock) || 0);
        const sumVal = heldEntries.reduce((acc, e) => acc + (e.value || 0), 0);
        const hasValues = heldEntries.some((e) => (e.value || 0) > 0);
        const poolAmt = enteredPool > 0 ? enteredPool : sumVal;
        const curPrefix = isTw ? "NT$ " : "US$ ";
        const targetPerSlot = poolAmt / Math.max(1, Number(scr.top_n) || 10);
        return { enteredPool, sumVal, hasValues, poolAmt, curPrefix, targetPerSlot };
    }

    function buildRuleGridHtml(poolAmt, curPrefix, targetPerSlot, isTw) {
        const sampleInput = isTw ? "2330:300000" : "NVDA:14000";
        return `
            <div class="rule-grid-4">
                <div class="rule-card">
                    <b>① RankTilt + ±3% 免動帶</b>
                    <span>#1～#10 目標權重 <b>13% → 7%</b>；續抱股偏離目標 <b>&lt; ±3%</b>（且 &lt;15%）完全不動省成本！</span>
                </div>
                <div class="rule-card">
                    <b>② 飆股削峰 (≥15% / ≥18%)</b>
                    <span>單檔衝破 <b>${curPrefix}${fmtNum(poolAmt * 0.15, 0)}</b> (15%)～<b>${curPrefix}${fmtNum(poolAmt * 0.18, 0)}</b> (18%) 才削回其 RankTilt 目標。</span>
                </div>
                <div class="rule-card">
                    <b>③ 換股日優先補缺</b>
                    <span>賣出＋削峰款依 RankTilt 比例買新股；餘錢補偏離 ≥3% 之最輕續抱股。</span>
                </div>
                <div class="rule-card">
                    <b>④ 薪水／年終切入門檻 (${curPrefix}${fmtNum(targetPerSlot, 0)})</b>
                    <span>小錢 (&lt;1 檔均額) 先停交割戶等換股日；大錢切「平日入金」補最輕。支援 <code>${sampleInput}</code>！</span>
                </div>
            </div>
        `;
    }

    function serializeHeldEntries(entries) {
        return entries
            .map((e) => {
                if (e.entryMode === "shares" && e.shares && e.shares > 0) {
                    return `${e.symbol}@${formatSharesCompact(e.shares)}`;
                }
                if (e.value && e.value > 0) {
                    return `${e.symbol}:${Math.round(e.value)}`;
                }
                return e.symbol;
            })
            .join(", ");
    }

    function getStockChipMeta(val, poolAmt, entryMode = "value", targetPct = 10.0) {
        if (!val || val <= 0 || !poolAmt || poolAmt <= 0) {
            return { cls: "neutral", text: entryMode === "shares" ? `填股數 (目標${targetPct.toFixed(1)}%)` : `填現值 (目標${targetPct.toFixed(1)}%)` };
        }
        const wPct = (val / poolAmt) * 100.0;
        if (wPct >= 20.0) return { cls: "urgent", text: `🚨 ${wPct.toFixed(1)}% 異常超重!` };
        if (wPct >= 18.0) return { cls: "urgent", text: `✂️ ${wPct.toFixed(1)}% 必削 (目標${targetPct.toFixed(1)}%)` };
        if (wPct >= 15.0) return { cls: "warn", text: `✂️ ${wPct.toFixed(1)}% 建議削 (目標${targetPct.toFixed(1)}%)` };
        if (wPct < targetPct - 3.0) return { cls: "low", text: `💧 ${wPct.toFixed(1)}% 偏輕 (目標${targetPct.toFixed(1)}%)` };
        return { cls: "ok", text: `✅ ${wPct.toFixed(1)}% 免動 (目標${targetPct.toFixed(1)}%)` };
    }

    function refreshStockGridMeta(scr, isTw, holdKey) {
        const hModeKey = isTw ? "holdInputModeTw" : "holdInputModeUs";
        const hMode = state[hModeKey] === "shares" ? "shares" : "value";
        const heldEntries = resolveHeldEntries(scr, state[holdKey] || "");
        const { sumVal, poolAmt, curPrefix } = getScreenerPoolSizing(scr, isTw, heldEntries);
        const tgtMap = buildTargetMapForHeld(scr, poolAmt, heldEntries);
        const sumEl = document.getElementById("screener-held-sum-tag");
        if (sumEl) {
            sumEl.textContent = `已填合計 ${curPrefix}${fmtNum(sumVal, 0)}`;
        }
        document.querySelectorAll("#stock-pos-grid .stock-pos-meta[data-meta-sym]").forEach((metaEl) => {
            const sym = metaEl.getAttribute("data-meta-sym");
            const found = heldEntries.find((e) => e.symbol === sym);
            const tgtPct = tgtMap[sym]?.pct ?? 10.0;
            const meta = getStockChipMeta(found?.value || 0, poolAmt, found?.entryMode || hMode, tgtPct);
            metaEl.className = `stock-pos-meta font-mono ${meta.cls}`;
            metaEl.textContent = meta.text;
        });
        document.querySelectorAll("#stock-pos-grid .stock-pos-sub[data-sub-sym]").forEach((subEl) => {
            const sym = subEl.getAttribute("data-sub-sym");
            const found = heldEntries.find((e) => e.symbol === sym);
            if (!found) {
                subEl.textContent = "--";
                return;
            }
            if (hMode === "shares") {
                if (found.priceMissing) {
                    subEl.textContent = "⚠️ 無收盤價，請切現值";
                } else if (found.price && found.value) {
                    subEl.textContent = `×${fmtNum(found.price, 2)} = ${curPrefix}${fmtNum(found.value, 0)}`;
                } else if (found.price) {
                    subEl.textContent = `收盤 ${fmtNum(found.price, 2)}`;
                } else {
                    subEl.textContent = "--";
                }
            } else {
                if (found.price && found.estShares) {
                    subEl.textContent = `收盤 ${fmtNum(found.price, 2)} · ≈${fmtNum(Math.round(found.estShares), 0)}股`;
                } else if (found.price) {
                    subEl.textContent = `收盤 ${fmtNum(found.price, 2)}`;
                } else {
                    subEl.textContent = "--";
                }
            }
        });
    }

    function renderStockPositionGrid(scr, isTw, holdKey) {
        const gridEl = document.getElementById("stock-pos-grid");
        if (!gridEl) return;
        const hModeKey = isTw ? "holdInputModeTw" : "holdInputModeUs";
        const hMode = state[hModeKey] === "shares" ? "shares" : "value";
        const heldEntries = resolveHeldEntries(scr, state[holdKey] || "");
        const { sumVal, poolAmt, curPrefix } = getScreenerPoolSizing(scr, isTw, heldEntries);
        const tgtMap = buildTargetMapForHeld(scr, poolAmt, heldEntries);
        const sumEl = document.getElementById("screener-held-sum-tag");
        if (sumEl) {
            sumEl.textContent = `已填合計 ${curPrefix}${fmtNum(sumVal, 0)}`;
        }

        const bySym = {};
        (scr.ranked || []).forEach((r) => { bySym[String(r.ticker).toUpperCase()] = r; });

        const cardsHtml = heldEntries.map((entry) => {
            const sym = entry.symbol;
            const row = bySym[sym];
            const dispName = row ? row.name : sym;
            const inKeep = row && Number(row.rank) <= scr.buffer_n && row.rev_filter_pass !== false;
            const rkBadge = row
                ? (row.rev_filter_pass === false
                    ? `<span class="pos-rk bear">末20%</span>`
                    : `<span class="pos-rk ${inKeep ? "ok" : "bear"}">#${row.rank}${inKeep ? "" : " 掉出"}</span>`)
                : `<span class="pos-rk bear">掉出</span>`;
            const tgtPct = tgtMap[sym]?.pct ?? 10.0;
            const meta = getStockChipMeta(entry.value || 0, poolAmt, entry.entryMode || hMode, tgtPct);

            let inputVal = "";
            if (hMode === "shares") {
                inputVal = entry.shares && entry.shares > 0
                    ? formatSharesCompact(entry.shares)
                    : (entry.estShares && entry.estShares > 0 ? formatSharesCompact(Math.round(entry.estShares)) : "");
            } else {
                inputVal = entry.value ? Math.round(entry.value) : "";
            }
            const placeholderStr = hMode === "shares" ? "持有股數" : (isTw ? "現值 TWD" : "現值 USD");
            let subStr = "--";
            if (hMode === "shares") {
                if (entry.priceMissing) subStr = "⚠️ 無收盤價，請切現值";
                else if (entry.price && entry.value) subStr = `×${fmtNum(entry.price, 2)} = ${curPrefix}${fmtNum(entry.value, 0)}`;
                else if (entry.price) subStr = `收盤 ${fmtNum(entry.price, 2)}`;
            } else {
                if (entry.price && entry.estShares) subStr = `收盤 ${fmtNum(entry.price, 2)} · ≈${fmtNum(Math.round(entry.estShares), 0)}股`;
                else if (entry.price) subStr = `收盤 ${fmtNum(entry.price, 2)}`;
            }

            return `
                <div class="stock-pos-card">
                    <div class="stock-pos-top">
                        <span class="pos-name font-mono" title="${escapeHtml(dispName)}">${escapeHtml(dispName)}</span>
                        <div class="pos-top-right">
                            ${rkBadge}
                            <button type="button" class="stock-rm-btn" data-rm-sym="${escapeHtml(sym)}" title="移除 ${escapeHtml(sym)}">×</button>
                        </div>
                    </div>
                    <input type="number" class="stock-val-input font-mono" data-sym="${escapeHtml(sym)}" value="${inputVal}" min="0" step="any" placeholder="${placeholderStr}">
                    <div class="stock-pos-sub font-mono" data-sub-sym="${escapeHtml(sym)}">${subStr}</div>
                    <div class="stock-pos-meta font-mono ${meta.cls}" data-meta-sym="${escapeHtml(sym)}">${meta.text}</div>
                </div>
            `;
        }).join("");

        const addCardHtml = `
            <div class="stock-pos-add">
                <div class="pos-add-title">+ 新增持股</div>
                <input type="text" id="add-stock-sym" class="pos-add-sym font-mono" placeholder="${isTw ? "代號 如 2330" : "如 NVDA"}">
                <input type="number" id="add-stock-val" class="pos-add-val font-mono" min="0" step="any" placeholder="${hMode === "shares" ? "持有股數" : (isTw ? "現值 TWD" : "現值 USD")}">
                <button type="button" id="add-stock-btn" class="btn-small pos-add-btn">+ 新增</button>
            </div>
        `;
        gridEl.innerHTML = cardsHtml + addCardHtml;

        gridEl.querySelectorAll(".stock-val-input").forEach((inp) => {
            inp.addEventListener("input", () => {
                const sym = inp.getAttribute("data-sym");
                const num = parseFloat(inp.value);
                const cleanNum = Number.isFinite(num) && num > 0 ? num : null;
                const list = parseHeldEntries(state[holdKey] || "");
                let target = list.find((e) => e.symbol === sym);
                if (!target && sym) {
                    target = { symbol: sym, shares: null, value: null, entryMode: hMode };
                    list.push(target);
                }
                if (target) {
                    if (hMode === "shares") {
                        target.entryMode = "shares";
                        target.shares = cleanNum;
                        target.value = null;
                    } else {
                        target.entryMode = "value";
                        target.value = cleanNum;
                        target.shares = null;
                    }
                }
                const ser = serializeHeldEntries(list);
                state[holdKey] = ser;
                saveState(state);
                const rawBox = document.getElementById("held-input");
                if (rawBox) rawBox.value = ser;
                syncAutoPoolsFromHoldings(true);
                updateScreenerTrimHints();
            });
        });

        gridEl.querySelectorAll(".stock-rm-btn").forEach((btn) => {
            btn.addEventListener("click", () => {
                const sym = btn.getAttribute("data-rm-sym");
                const list = parseHeldEntries(state[holdKey] || "").filter((e) => e.symbol !== sym);
                const ser = serializeHeldEntries(list);
                state[holdKey] = ser;
                saveState(state);
                const rawBox = document.getElementById("held-input");
                if (rawBox) rawBox.value = ser;
                syncAutoPoolsFromHoldings(true);
                renderStockPositionGrid(scr, isTw, holdKey);
                updateScreenerTrimHints();
            });
        });

        const handleAddStock = () => {
            const symEl = document.getElementById("add-stock-sym");
            const valEl = document.getElementById("add-stock-val");
            const rawSym = (symEl?.value || "").trim().toUpperCase();
            if (!rawSym) return;
            const num = parseFloat(valEl?.value || "");
            const cleanNum = Number.isFinite(num) && num > 0 ? num : null;
            const list = parseHeldEntries(state[holdKey] || "");
            const existing = list.find((e) => e.symbol === rawSym);
            if (existing) {
                if (cleanNum !== null) {
                    if (hMode === "shares") {
                        existing.entryMode = "shares";
                        existing.shares = cleanNum;
                        existing.value = null;
                    } else {
                        existing.entryMode = "value";
                        existing.value = cleanNum;
                        existing.shares = null;
                    }
                }
            } else {
                list.push(
                    hMode === "shares"
                        ? { symbol: rawSym, shares: cleanNum, value: null, entryMode: "shares" }
                        : { symbol: rawSym, shares: null, value: cleanNum, entryMode: "value" }
                );
            }
            const ser = serializeHeldEntries(list);
            state[holdKey] = ser;
            saveState(state);
            const rawBox = document.getElementById("held-input");
            if (rawBox) rawBox.value = ser;
            syncAutoPoolsFromHoldings(true);
            renderStockPositionGrid(scr, isTw, holdKey);
            updateScreenerTrimHints();
            const nextSym = document.getElementById("add-stock-sym");
            if (nextSym) nextSym.focus();
        };

        const addBtn = document.getElementById("add-stock-btn");
        if (addBtn) addBtn.addEventListener("click", handleAddStock);
        ["add-stock-sym", "add-stock-val"].forEach((id) => {
            const el = document.getElementById(id);
            if (el) {
                el.addEventListener("keydown", (ev) => {
                    if (ev.key === "Enter") {
                        ev.preventDefault();
                        handleAddStock();
                    }
                });
            }
        });
    }

    function updateScreenerTrimHints(skipCalc = false) {
        if (!PAYLOAD?.screener) return;
        const scr = PAYLOAD.screener[ACTIVE_TAB];
        const isTw = ACTIVE_TAB === "tw";
        const holdKey = isTw ? "heldTw" : "heldUs";
        const heldEntries = resolveHeldEntries(scr, state[holdKey] || "");
        const { poolAmt, curPrefix, targetPerSlot } = getScreenerPoolSizing(scr, isTw, heldEntries);

        const slotTag = document.getElementById("screener-slot-tag");
        if (slotTag) {
            slotTag.textContent = `每檔均額 ${curPrefix}${fmtNum(targetPerSlot, 0)} (傾斜 13%→7%)`;
        }
        const trimBanner = document.getElementById("screener-trim-rule-bar");
        if (trimBanner) {
            trimBanner.innerHTML = buildRuleGridHtml(poolAmt, curPrefix, targetPerSlot, isTw);
        }
        refreshStockGridMeta(scr, isTw, holdKey);
        renderScreenerDiffAndTable(scr, isTw, holdKey);
        if (!skipCalc) renderCalculatorOutputs();
    }

    function renderCashVerdict(scr, isTw, poolAmt, targetPerSlot, newCash, curPrefix) {
        const el = document.getElementById("screener-cash-verdict");
        if (!el) return;
        if (newCash <= 0) {
            el.className = "cash-verdict hidden";
            el.innerHTML = "";
            return;
        }
        if (scr.is_rebalance_window) {
            el.className = "cash-verdict warn font-mono";
            el.innerHTML = `⚡ <b>目前正值換股窗期</b>：請使用「🔄 換股日模式」，把本次新投入 <b>${curPrefix}${fmtNum(newCash, 0)}</b> 合併賣出款一次照下方配單執行！`;
            return;
        }
        const thresh = targetPerSlot;
        if (thresh > 0 && newCash >= thresh) {
            el.className = "cash-verdict go font-mono";
            el.innerHTML = `⚡ <b>大筆入金（≥ 1 檔目標額 ${curPrefix}${fmtNum(thresh, 0)}）</b>：不用傻等換股日！請切到上方「💵 平日入金模式」，照下方水桶補坑配單當天買進最輕 2～4 檔！`;
        } else {
            el.className = "cash-verdict info font-mono";
            el.innerHTML = `💤 <b>小額月薪停泊建議（&lt; 1 檔目標額 ${curPrefix}${fmtNum(thresh, 0)}）</b>：先停在交割戶不買碎單！等下次${isTw ? "季末" : "月底"}換股日（<b>${escapeHtml(scr.next_rebalance_date)}</b>，餘 ${scr.days_to_rebalance} 天）一併投入最省手續費。（若仍想現在就加碼，下方已幫你預先試算）`;
        }
    }

    function buildFatFingerGuardBar(slotRef, curPrefix, isTw) {
        const capAmt = slotRef * 1.5;
        const unitTip = isTw
            ? "台股下單請核對「整張 (1,000股)」與「盤中零股」切換，送單前核對預估總額！"
            : "IBKR 下單請確認單位為「Shares (股數)」而非 USD 金額，送單前核對預估總額 ≤ 紅線！";
        return `
            <div class="fatfinger-guard-bar font-mono">
                <span>🛡️ <b>防呆下單小抄</b>：單檔目標 <b>${curPrefix}${fmtNum(slotRef, 0)}</b> ｜ 單筆安全紅線 (1.5x) <b class="guard-cap">${curPrefix}${fmtNum(capAmt, 0)}</b></span>
                <span class="guard-tip">${unitTip}</span>
            </div>
        `;
    }

    function formatOrderShareCell(shInfo, slotRef, curPrefix) {
        if (!shInfo || !shInfo.label || shInfo.label === "--") {
            return `<span style="color:var(--text-dim)">--</span>`;
        }
        const isOver = slotRef > 0 && shInfo.estCost > slotRef * 1.5;
        const pillCls = isOver ? "share-pill over-guard" : "share-pill";
        const copyBtn = shInfo.copyVal
            ? ` <button type="button" class="copy-sh-btn" data-copy="${escapeHtml(shInfo.copyVal)}" title="複製股數 ${escapeHtml(shInfo.copyVal)}">📋 複製</button>`
            : "";
        return `<span class="${pillCls}">${escapeHtml(shInfo.label)}</span>${copyBtn}${isOver ? `<span class="over-guard-tag">⚠️ >1.5x紅線</span>` : ""}`;
    }

    function renderActionPlan(scr, diff, heldEntries, sizing, newCash) {
        const box = document.getElementById("screener-action-plan");
        if (!box) return;
        const isTw = ACTIVE_TAB === "tw";
        const { sumVal, hasValues, poolAmt, curPrefix, targetPerSlot } = sizing;
        const mode = state.screenerMode === "deposit" ? "deposit" : "rebalance";
        const topN = Math.max(1, Number(scr.top_n) || 10);
        const bySym = {};
        (scr.ranked || []).forEach((r) => { bySym[String(r.ticker).toUpperCase()] = r; });

        if (mode === "deposit") {
            if (newCash <= 0) {
                box.innerHTML = `<div class="action-plan-empty">💵 <b>平日入金模式</b>：在上方填入「本次預計新投入現金」（例：年終 200000）並輸入目前持股，系統會自動依 RankTilt (13%→7%) 算出該補哪 2～4 檔最輕的股票與建議股數。</div>`;
                return;
            }
            if (!hasValues || heldEntries.length === 0) {
                box.innerHTML = `<div class="action-plan-empty">💡 請在「目前持股」填入各檔股數或市值（先按 <b>帶入 Top 10</b> 再微調最快！），系統立即幫你算好要補哪幾檔與防呆股數。</div>`;
                return;
            }
            const totalBefore = sumVal;
            const totalAfter = totalBefore + newCash;
            const keepSet = new Set((diff.keep || []).map((x) => String(x.ticker).toUpperCase()));
            const keptEntries = heldEntries.filter((e) => keepSet.has(String(e.symbol).toUpperCase()));
            const sellEntries = heldEntries.filter((e) => !keepSet.has(String(e.symbol).toUpperCase()));
            const sellNames = sellEntries.map((e) => {
                const sym = String(e.symbol).toUpperCase();
                return escapeHtml((bySym[sym] || {}).name || sym);
            });

            if (keptEntries.length === 0) {
                box.innerHTML = `<div class="action-plan-empty">⚠️ 目前持有 <b>${sellEntries.length}</b> 檔已全數跌出保護帶（${sellNames.join("、")}），目標皆為 <b>0%・嚴禁加碼</b>！請切回「🔄 換股日模式」處理換股。</div>`;
                return;
            }

            const depTargets = computeSlotTargetsForSelection([...(diff.keep || []), ...(diff.buy || [])], totalAfter, scr);
            const tier1Top10 = [];
            const tier2Buffer = [];
            keptEntries.forEach((e) => {
                const sym = String(e.symbol).toUpperCase();
                const rk = Number(bySym[sym]?.rank) || 999;
                const item = {
                    key: sym,
                    cur: e.value || 0,
                    target: depTargets[sym]?.amt || (totalAfter / Math.max(topN, keptEntries.length)),
                    entry: e,
                    rank: rk,
                    isTop10: rk <= topN,
                };
                if (item.isTop10) {
                    tier1Top10.push(item);
                } else {
                    tier2Buffer.push(item);
                }
            });

            const alloc = {};
            keptEntries.forEach((e) => { alloc[String(e.symbol).toUpperCase()] = 0; });
            let rem = newCash;

            // Stage 1: fill currently Top-10 flowers below their RankTilt target first
            if (rem > 1e-6 && tier1Top10.length > 0) {
                const wf1 = waterFillToTargets(tier1Top10, rem);
                Object.keys(wf1.alloc).forEach((k) => { alloc[k] = (alloc[k] || 0) + wf1.alloc[k]; });
                rem = wf1.rem;
            }
            // Stage 2: only if cash remains, fill buffer-zone holdings (rank 11..bufferN)
            if (rem > 1e-6 && tier2Buffer.length > 0) {
                const wf2 = waterFillToTargets(tier2Buffer, rem);
                Object.keys(wf2.alloc).forEach((k) => { alloc[k] = (alloc[k] || 0) + wf2.alloc[k]; });
                rem = wf2.rem;
            }
            // Stage 3: if all kept targets are full, distribute surplus pro-rata to Top-10 (or buffer if no Top-10 held)
            if (rem > 1e-6) {
                const overflowPool = tier1Top10.length > 0 ? tier1Top10 : tier2Buffer;
                const totW = overflowPool.reduce((acc, it) => acc + (depTargets[it.key]?.weight || 1.0 / overflowPool.length), 0);
                overflowPool.forEach((it) => {
                    const share = totW > 0 ? (depTargets[it.key]?.weight || 0) / totW : 1.0 / overflowPool.length;
                    alloc[it.key] = (alloc[it.key] || 0) + rem * share;
                });
                rem = 0;
            }

            const itemMetaBySym = {};
            [...tier1Top10, ...tier2Buffer].forEach((it) => { itemMetaBySym[it.key] = it; });
            const buyRows = keptEntries
                .filter((e) => (alloc[String(e.symbol).toUpperCase()] || 0) >= 1)
                .sort((a, b) => (alloc[String(b.symbol).toUpperCase()] || 0) - (alloc[String(a.symbol).toUpperCase()] || 0));
            const untouchedKeptCount = keptEntries.length - buyRows.length;
            const maxSlotRef = Math.max(targetPerSlot, totalAfter * 0.13);
            const exclNote = sellEntries.length > 0
                ? ` ｜ 🚫 已排除 <b>${sellEntries.length}</b> 檔出榜股（目標 0%・嚴禁加碼：${sellNames.join("、")}）`
                : "";

            box.innerHTML = `
                <div class="action-plan-head">
                    <b>📋 平日大筆入金「先補 Top ${topN} 鮮花 → 再補保護帶 → 禁灌出榜雜草」配單表（零賣出）</b>
                    <span class="font-mono">投入 ${curPrefix}${fmtNum(newCash, 0)} ➔ 投資後總池 ${curPrefix}${fmtNum(totalAfter, 0)} (目標 13%→7%)</span>
                </div>
                ${buildFatFingerGuardBar(maxSlotRef, curPrefix, isTw)}
                ${buyRows.length ? `
                <table class="action-plan-table font-mono">
                    <thead><tr><th>動作</th><th>標的</th><th>目前市值 (佔比/目標)</th><th>參考股價</th><th>建議買進金額</th><th>🛡️ 防呆建議股數 (照抄)</th><th>股數×股價核對</th><th>買後市值 (新佔比)</th></tr></thead>
                    <tbody>
                        ${buyRows.map((e) => {
                            const sym = String(e.symbol).toUpperCase();
                            const meta = itemMetaBySym[sym];
                            const add = alloc[sym] || 0;
                            const cur = e.value || 0;
                            const after = cur + add;
                            const name = (bySym[sym] || {}).name || sym;
                            const tgtPct = depTargets[sym]?.pct ?? 10.0;
                            const px = getStockPrice(scr, sym);
                            const shInfo = calcOrderShares(add, px, isTw);
                            const checkStr = shInfo.estCost > 0 ? `${curPrefix}${fmtNum(shInfo.estCost, 0)}` : "--";
                            const badgeText = meta?.isTop10
                                ? `🌸 補Top${topN} (#${meta.rank})`
                                : `💧 補保護帶 (#${meta?.rank < 999 ? meta.rank : "?"})`;
                            return `<tr>
                                <td><span class="cmd-badge buy">${badgeText}</span></td>
                                <td><b>${escapeHtml(name)}</b></td>
                                <td>${curPrefix}${fmtNum(cur, 0)} (${((cur / totalBefore) * 100).toFixed(1)}% / 目標${tgtPct.toFixed(1)}%)</td>
                                <td>${px ? fmtNum(px, 2) : "--"}</td>
                                <td><b>+${curPrefix}${fmtNum(add, 0)}</b></td>
                                <td>${formatOrderShareCell(shInfo, maxSlotRef, curPrefix)}</td>
                                <td>${checkStr}</td>
                                <td>${curPrefix}${fmtNum(after, 0)} (${((after / totalAfter) * 100).toFixed(1)}%)</td>
                            </tr>`;
                        }).join("")}
                    </tbody>
                </table>
                ` : `<div class="action-plan-empty">✅ 所有續抱股皆已達目標權重，暫無需買進。</div>`}
                <div class="action-plan-foot font-mono">✅ 其餘 <b>${untouchedKeptCount}</b> 檔續抱股維持不動（免手續費、免賣股）${exclNote}。</div>
            `;
            attachCopyShareHandlers(box);
            return;
        }

        // mode === "rebalance"
        if (heldEntries.length === 0 && newCash <= 0 && poolAmt <= 0) {
            box.innerHTML = `<div class="action-plan-empty">🔄 <b>換股日防呆配單器</b>：輸入證券池金額或目前持股（按 <b>帶入 Top 10</b> 最快），即自動依 RankTilt (13%→7%) ＋ ±3%免動帶算出買賣金額與照抄股數。</div>`;
            return;
        }

        // Case A: Initial Build Top 10 Cheat-Sheet (RankTilt 13% -> 7%)
        if (heldEntries.length === 0) {
            const initPool = poolAmt + newCash;
            const picks = (scr.ranked || []).filter((r) => r.rev_filter_pass !== false).slice(0, topN);
            const initTargets = computeSlotTargetsForSelection(picks, initPool, scr);
            let sumEstCost = 0;
            const initRows = picks.map((r) => {
                const sym = String(r.ticker).toUpperCase();
                const tInfo = initTargets[sym] || { pct: 100.0 / Math.max(1, picks.length), amt: initPool / Math.max(1, picks.length) };
                const px = Number(r.close) || getStockPrice(scr, r.ticker);
                const shInfo = calcOrderShares(tInfo.amt, px, isTw);
                sumEstCost += shInfo.estCost || 0;
                return { r, px, shInfo, tInfo };
            });
            const remBuffer = Math.max(0, initPool - sumEstCost);
            const maxInitSlot = initPool * (initTargets[String(picks[0]?.ticker || "").toUpperCase()]?.weight || 0.13);
            box.innerHTML = `
                <div class="action-plan-head">
                    <b>🆕 首次建倉 Top ${picks.length}「防呆下單小抄」（RankTilt 13.0% → 7.0%｜尚未輸入現有持股）</b>
                    <span class="font-mono">證券池 ${curPrefix}${fmtNum(initPool, 0)}（#1 ${curPrefix}${fmtNum(initPool * 0.13, 0)} → #10 ${curPrefix}${fmtNum(initPool * 0.07, 0)}）</span>
                </div>
                ${buildFatFingerGuardBar(maxInitSlot, curPrefix, isTw)}
                <table class="action-plan-table font-mono">
                    <thead><tr><th>名次</th><th>標的</th><th>參考股價</th><th>RankTilt 目標 (% / 金額)</th><th>🛡️ 建議買進股數 (照抄)</th><th>股數×股價核對</th></tr></thead>
                    <tbody>
                        ${initRows.map(({ r, px, shInfo, tInfo }) => `
                            <tr>
                                <td><b>#${r.rank}</b></td>
                                <td><b>${escapeHtml(r.name)}</b></td>
                                <td>${px ? fmtNum(px, 2) : "--"}</td>
                                <td><b>${tInfo.pct.toFixed(1)}%</b> · ${curPrefix}${fmtNum(tInfo.amt, 0)}</td>
                                <td>${formatOrderShareCell(shInfo, maxInitSlot, curPrefix)}</td>
                                <td>${shInfo.estCost > 0 ? `${curPrefix}${fmtNum(shInfo.estCost, 0)}` : "--"}</td>
                            </tr>
                        `).join("")}
                    </tbody>
                </table>
                <div class="action-plan-foot font-mono">✅ 下單加總預估 <b>${curPrefix}${fmtNum(sumEstCost, 0)}</b> ｜ 無條件捨去零頭預留現金 <b>${curPrefix}${fmtNum(remBuffer, 0)}</b>（買完後按上方「⚡ 帶入 Top 10」再微調實際股數即可追蹤）。</div>
            `;
            attachCopyShareHandlers(box);
            return;
        }

        const baseForPlan = hasValues && sumVal > 0 ? sumVal : poolAmt;
        const newTotalPool = baseForPlan + newCash;
        const newTargetSlot = newTotalPool / topN;
        const tgtMap = computeSlotTargetsForSelection([...diff.keep, ...diff.buy], newTotalPool, scr);
        const maxPlanSlot = Math.max(newTargetSlot, newTotalPool * 0.13);
        const rows = [];

        let sellCash = 0;
        let sellEstimated = false;
        diff.sell.forEach((x) => {
            const val = x.heldValue || newTargetSlot;
            if (!x.heldValue) sellEstimated = true;
            sellCash += val;
            const px = x.refPrice || getStockPrice(scr, x.ticker);
            const shInfo = calcOrderShares(val, px, isTw, {
                isFullSell: true,
                heldShares: x.entryMode === "shares" ? x.heldShares : null,
            });
            rows.push({
                badgeCls: "sell",
                act: "🔴 賣出清倉",
                name: x.name,
                curStr: x.heldValue ? `${curPrefix}${fmtNum(x.heldValue, 0)}` : `估算 ${curPrefix}${fmtNum(val, 0)}`,
                pxStr: px ? fmtNum(px, 2) : "--",
                deltaStr: `+${curPrefix}${fmtNum(val, 0)} 現金`,
                shInfo,
                checkStr: shInfo.estCost > 0 ? `${curPrefix}${fmtNum(shInfo.estCost, 0)}` : "--",
                afterStr: `${curPrefix}0 (0.0%)`,
            });
        });

        let trimCash = 0;
        const trimmedSet = new Set();
        if (hasValues) {
            diff.keep.forEach((x) => {
                const sym = String(x.ticker).toUpperCase();
                const val = x.heldValue || 0;
                const wBefore = poolAmt > 0 ? (val / poolAmt) * 100.0 : 0;
                const tInfo = tgtMap[sym] || { pct: 10.0, amt: newTargetSlot };
                if (wBefore >= 15.0 && val > tInfo.amt) {
                    const trimAmt = val - tInfo.amt;
                    trimCash += trimAmt;
                    trimmedSet.add(sym);
                    const px = x.refPrice || getStockPrice(scr, x.ticker);
                    const shInfo = calcOrderShares(trimAmt, px, isTw);
                    rows.push({
                        badgeCls: "warn-act",
                        act: wBefore >= 18.0 ? `✂️ 必削回${tInfo.pct.toFixed(1)}%` : `✂️ 建議削${tInfo.pct.toFixed(1)}%`,
                        name: x.name,
                        curStr: `${curPrefix}${fmtNum(val, 0)} (${wBefore.toFixed(1)}%)`,
                        pxStr: px ? fmtNum(px, 2) : "--",
                        deltaStr: `賣出 -${curPrefix}${fmtNum(trimAmt, 0)}`,
                        shInfo,
                        checkStr: shInfo.estCost > 0 ? `${curPrefix}${fmtNum(shInfo.estCost, 0)}` : "--",
                        afterStr: `${curPrefix}${fmtNum(tInfo.amt, 0)} (目標${tInfo.pct.toFixed(1)}%)`,
                    });
                }
            });
        }

        let cashPool = sellCash + trimCash + newCash;
        const buyCount = diff.buy.length;
        const buyAlloc = {};
        if (buyCount > 0 && cashPool > 0) {
            const sumBuyTargets = diff.buy.reduce((acc, r) => {
                const sym = String(r.ticker).toUpperCase();
                return acc + (tgtMap[sym]?.amt || newTargetSlot);
            }, 0);
            const scaleBuy = sumBuyTargets > 0 ? Math.min(1.0, cashPool / sumBuyTargets) : 0;
            diff.buy.forEach((r) => {
                const sym = String(r.ticker).toUpperCase();
                const alloc = (tgtMap[sym]?.amt || newTargetSlot) * scaleBuy;
                buyAlloc[sym] = alloc;
                cashPool -= alloc;
            });
            cashPool = Math.max(0, cashPool);
        }

        // First fill kept stocks below their RankTilt target by >= 3% lazy band; if still leftover cash, fill any remaining kept deficit
        const keepFillAlloc = {};
        const lazyBandAmt = 0.03 * newTotalPool;
        const keepUnderBand = hasValues
            ? diff.keep
                .filter((x) => {
                    const sym = String(x.ticker).toUpperCase();
                    const tgtAmt = tgtMap[sym]?.amt || newTargetSlot;
                    return !trimmedSet.has(sym) && (tgtAmt - (x.heldValue || 0)) >= lazyBandAmt;
                })
                .map((x) => {
                    const sym = String(x.ticker).toUpperCase();
                    return { key: sym, cur: x.heldValue || 0, target: tgtMap[sym]?.amt || newTargetSlot };
                })
            : [];
        if (cashPool > 1e-6 && keepUnderBand.length > 0) {
            const wf = waterFillToTargets(keepUnderBand, cashPool);
            Object.assign(keepFillAlloc, wf.alloc);
            cashPool = wf.rem;
        }
        if (cashPool > 100 && hasValues) {
            const keepAnyDeficit = diff.keep
                .filter((x) => {
                    const sym = String(x.ticker).toUpperCase();
                    const curPost = (x.heldValue || 0) + (keepFillAlloc[sym] || 0);
                    const tgtAmt = tgtMap[sym]?.amt || newTargetSlot;
                    return !trimmedSet.has(sym) && curPost < tgtAmt - 1.0;
                })
                .map((x) => {
                    const sym = String(x.ticker).toUpperCase();
                    return { key: sym, cur: (x.heldValue || 0) + (keepFillAlloc[sym] || 0), target: tgtMap[sym]?.amt || newTargetSlot };
                });
            if (keepAnyDeficit.length > 0) {
                const wf2 = waterFillToTargets(keepAnyDeficit, cashPool);
                Object.keys(wf2.alloc).forEach((k) => { keepFillAlloc[k] = (keepFillAlloc[k] || 0) + wf2.alloc[k]; });
                cashPool = wf2.rem;
            }
        }

        diff.buy.forEach((r) => {
            const sym = String(r.ticker).toUpperCase();
            const amt = buyAlloc[sym] || 0;
            const tgtPct = tgtMap[sym]?.pct ?? 10.0;
            const px = Number(r.close) || getStockPrice(scr, sym);
            const shInfo = calcOrderShares(amt, px, isTw);
            rows.push({
                badgeCls: "buy",
                act: `🟢 買新 (目標${tgtPct.toFixed(1)}%)`,
                name: r.name,
                curStr: `${curPrefix}0 (0.0%)`,
                pxStr: px ? fmtNum(px, 2) : "--",
                deltaStr: `<b>+${curPrefix}${fmtNum(amt, 0)}</b>`,
                shInfo,
                checkStr: shInfo.estCost > 0 ? `${curPrefix}${fmtNum(shInfo.estCost, 0)}` : "--",
                afterStr: newTotalPool > 0 ? `${curPrefix}${fmtNum(amt, 0)} (${((amt / newTotalPool) * 100).toFixed(1)}%)` : "--",
            });
        });

        diff.keep.forEach((x) => {
            const sym = String(x.ticker).toUpperCase();
            const add = keepFillAlloc[sym] || 0;
            if (add >= 1) {
                const cur = x.heldValue || 0;
                const after = cur + add;
                const tgtPct = tgtMap[sym]?.pct ?? 10.0;
                const px = x.refPrice || getStockPrice(scr, sym);
                const shInfo = calcOrderShares(add, px, isTw);
                rows.push({
                    badgeCls: "buy",
                    act: `💧 補缺 (目標${tgtPct.toFixed(1)}%)`,
                    name: x.name,
                    curStr: `${curPrefix}${fmtNum(cur, 0)} (${poolAmt > 0 ? ((cur / poolAmt) * 100).toFixed(1) : "--"}%)`,
                    pxStr: px ? fmtNum(px, 2) : "--",
                    deltaStr: `<b>+${curPrefix}${fmtNum(add, 0)}</b>`,
                    shInfo,
                    checkStr: shInfo.estCost > 0 ? `${curPrefix}${fmtNum(shInfo.estCost, 0)}` : "--",
                    afterStr: newTotalPool > 0 ? `${curPrefix}${fmtNum(after, 0)} (${((after / newTotalPool) * 100).toFixed(1)}%)` : "--",
                });
            }
        });

        const untouchedCount = diff.keep.filter((x) => {
            const sym = String(x.ticker).toUpperCase();
            return !trimmedSet.has(sym) && (keepFillAlloc[sym] || 0) < 1;
        }).length;

        const remNote = cashPool >= 100
            ? `｜尚餘預備現金 <b>${curPrefix}${fmtNum(cashPool, 0)}</b>（可依 RankTilt 比例補進現股）`
            : "";

        box.innerHTML = `
            <div class="action-plan-head">
                <b>📋 換股日「RankTilt 13%→7% ＋ ±3%免動帶」防呆總配單表</b>
                <span class="font-mono">可用資金＝賣出 ${curPrefix}${fmtNum(sellCash, 0)}${sellEstimated ? "(估)" : ""} ＋ 削峰 ${curPrefix}${fmtNum(trimCash, 0)} ＋ 新入金 ${curPrefix}${fmtNum(newCash, 0)}</span>
            </div>
            ${rows.length ? `
                ${buildFatFingerGuardBar(maxPlanSlot, curPrefix, isTw)}
                <table class="action-plan-table font-mono">
                    <thead><tr><th>動作</th><th>標的</th><th>目前部位</th><th>參考股價</th><th>建議交易額</th><th>🛡️ 防呆建議股數 (照抄)</th><th>股數×股價核對</th><th>執行後預估</th></tr></thead>
                    <tbody>
                        ${rows.map((r) => `<tr>
                            <td><span class="cmd-badge ${r.badgeCls}">${r.act}</span></td>
                            <td><b>${escapeHtml(r.name)}</b></td>
                            <td>${r.curStr}</td>
                            <td>${r.pxStr}</td>
                            <td>${r.deltaStr}</td>
                            <td>${formatOrderShareCell(r.shInfo, maxPlanSlot, curPrefix)}</td>
                            <td>${r.checkStr}</td>
                            <td>${r.afterStr}</td>
                        </tr>`).join("")}
                    </tbody>
                </table>
            ` : `<div class="action-plan-empty">✅ 本期全數續抱且均落於 RankTilt ±3% 免動帶內，零交易免動作！</div>`}
            <div class="action-plan-foot font-mono">✅ 其餘 <b>${untouchedCount}</b> 檔落於 RankTilt ±3% 免動帶內且未破 15% 之續抱股完全不動（省稅費）${remNote}。</div>
        `;
        attachCopyShareHandlers(box);
    }

    function renderScreenerDiffAndTable(scr, isTw, holdKey) {
        const curStr = state[holdKey] || "";
        const heldEntries = resolveHeldEntries(scr, curStr);
        const diff = computeDiffClient(scr.ranked || [], heldEntries, scr.top_n, scr.buffer_n);
        const sizing = getScreenerPoolSizing(scr, isTw, heldEntries);
        const { poolAmt, curPrefix, targetPerSlot } = sizing;
        const cashKey = isTw ? "newCashTw" : "newCashUs";
        const newCash = Math.max(0, Number(state[cashKey]) || 0);

        const tgtMap = computeSlotTargetsForSelection([...diff.keep, ...diff.buy], poolAmt, scr);
        const trimActions = [];
        const keepHtml = diff.keep.length
            ? diff.keep.map((x) => {
                const sym = String(x.ticker).toUpperCase();
                const tInfo = tgtMap[sym] || { pct: 10.0, amt: targetPerSlot };
                if (x.heldValue && poolAmt > 0) {
                    const wPct = (x.heldValue / poolAmt) * 100.0;
                    const trimAmt = Math.max(0, x.heldValue - tInfo.amt);
                    if (wPct >= 20.0) {
                        trimActions.push({ ...x, wPct, trimAmt, tgtPct: tInfo.pct, urgent: true });
                        return `<span class="stock-chip trim-urgent font-mono">#${x.rank} ${escapeHtml(x.name)} · 🚨 ${wPct.toFixed(1)}% 異常超重!</span>`;
                    }
                    if (wPct >= 18.0) {
                        trimActions.push({ ...x, wPct, trimAmt, tgtPct: tInfo.pct, urgent: true });
                        return `<span class="stock-chip trim-urgent font-mono">#${x.rank} ${escapeHtml(x.name)} · ✂️ ${wPct.toFixed(1)}% 必削 (目標${tInfo.pct.toFixed(1)}%)</span>`;
                    }
                    if (wPct >= 15.0) {
                        trimActions.push({ ...x, wPct, trimAmt, tgtPct: tInfo.pct, urgent: false });
                        return `<span class="stock-chip trim-warn font-mono">#${x.rank} ${escapeHtml(x.name)} · ✂️ ${wPct.toFixed(1)}% 建議削 (目標${tInfo.pct.toFixed(1)}%)</span>`;
                    }
                    if (wPct < tInfo.pct - 3.0) {
                        return `<span class="stock-chip low-wt font-mono">#${x.rank} ${escapeHtml(x.name)} (${wPct.toFixed(1)}% 偏輕｜目標${tInfo.pct.toFixed(1)}%)</span>`;
                    }
                    return `<span class="stock-chip font-mono">#${x.rank} ${escapeHtml(x.name)} (${wPct.toFixed(1)}% 免動｜目標${tInfo.pct.toFixed(1)}%)</span>`;
                }
                return `<span class="stock-chip font-mono">#${x.rank} ${escapeHtml(x.name)} (目標${tInfo.pct.toFixed(1)}%)</span>`;
            }).join("")
            : '<span style="color:var(--text-dim);font-size:0.76rem">尚未輸入現有持股</span>';

        const diffEl = document.getElementById("screener-diff");
        if (diffEl) {
            diffEl.innerHTML = `
                <div class="diff-box keep">
                    <h4>✅ 續抱（仍在 Top ${scr.buffer_n} 內・${diff.keep.length} 檔）</h4>
                    <div class="chip-list">${keepHtml}</div>
                </div>
                <div class="diff-box sell">
                    <h4>🔴 賣出剔除（${diff.sell.length} 檔）</h4>
                    <div class="chip-list">${diff.sell.length ? diff.sell.map((x) => `<span class="stock-chip font-mono">${escapeHtml(x.name)} (${escapeHtml(x.reason)})</span>`).join("") : '<span style="color:var(--text-dim);font-size:0.76rem">無需賣出</span>'}</div>
                </div>
                <div class="diff-box buy">
                    <h4>🟢 買進補齊至 10 檔（${diff.buy.length} 檔）</h4>
                    <div class="chip-list">${diff.buy.length ? diff.buy.map((x) => `<span class="stock-chip font-mono">#${x.rank} ${escapeHtml(x.name)}</span>`).join("") : '<span style="color:var(--text-dim);font-size:0.76rem">已滿 10 檔</span>'}</div>
                </div>
            `;
        }

        const trimSummaryEl = document.getElementById("screener-trim-summary");
        if (trimSummaryEl) {
            if (trimActions.length > 0) {
                const totalTrim = trimActions.reduce((acc, a) => acc + a.trimAmt, 0);
                const listStr = trimActions.map((a) => `${escapeHtml(a.name)}(${a.wPct.toFixed(1)}% ➔ 削 ${curPrefix}${fmtNum(a.trimAmt, 0)})`).join("、");
                trimSummaryEl.classList.remove("hidden");
                trimSummaryEl.innerHTML = `✂️ <b>偵測到超重續抱股（突破 15%～18% 門檻）</b>：${listStr}｜可釋出 <b>${curPrefix}${fmtNum(totalTrim, 0)}</b> 補進上方 🟢 新股／低比重持股。`;
            } else {
                trimSummaryEl.classList.add("hidden");
                trimSummaryEl.innerHTML = "";
            }
        }

        renderCashVerdict(scr, isTw, poolAmt, targetPerSlot, newCash, curPrefix);
        renderActionPlan(scr, diff, heldEntries, sizing, newCash);
    }

    function renderScreenerTab() {
        if (!PAYLOAD?.screener) return;
        const scr = PAYLOAD.screener[ACTIVE_TAB];
        const isTw = ACTIVE_TAB === "tw";
        const holdKey = isTw ? "heldTw" : "heldUs";
        const cashKey = isTw ? "newCashTw" : "newCashUs";
        const hModeKey = isTw ? "holdInputModeTw" : "holdInputModeUs";
        const syncKey = isTw ? "autoSyncTwPool" : "autoSyncUsPool";
        const curStr = state[holdKey] || "";
        const newCash = Math.max(0, Number(state[cashKey]) || 0);
        const mode = state.screenerMode === "deposit" ? "deposit" : "rebalance";
        const hMode = state[hModeKey] === "shares" ? "shares" : "value";
        const autoSync = Boolean(state[syncKey]);
        const heldEntries = resolveHeldEntries(scr, curStr);
        const { poolAmt, curPrefix, targetPerSlot } = getScreenerPoolSizing(scr, isTw, heldEntries);

        const winBadge = scr.is_rebalance_window
            ? `<span class="badge warning">⚡ 換股窗期內 (距 ${scr.next_rebalance_date} 餘 ${scr.days_to_rebalance} 天)</span>`
            : `<span class="badge neutral">距下次換股 ${scr.next_rebalance_date} (餘 ${scr.days_to_rebalance} 天)</span>`;

        const regCls = scr.regime_is_stress ? "stress" : "normal";
        const rm = scr.regime_metrics || {};
        const regTele = isTw
            ? `IR0001 距 220MA：${rm.ir_dist_220ma_pct !== null && rm.ir_dist_220ma_pct !== undefined ? fmtPct(rm.ir_dist_220ma_pct, 2, true) : "--"}`
            : `QQQ 距 200MA：${rm.qqq_dist_200ma_pct !== null && rm.qqq_dist_200ma_pct !== undefined ? fmtPct(rm.qqq_dist_200ma_pct, 2, true) : "--"} ｜ VIX 10MA：${rm.vix_10ma ?? "--"}`;
        const regBarHtml = scr.regime_label
            ? `<div class="screener-regime-bar ${regCls} font-mono"><span><b>${escapeHtml(scr.regime_label)}</b></span><span class="regime-tele">${escapeHtml(regTele)} · ${escapeHtml(scr.regime_rule || "")}</span></div>`
            : "";

        const body = document.getElementById("screener-body");
        body.innerHTML = `
            ${regBarHtml}
            <div class="screener-controls">
                <label>📦 目前持股部位：</label>
                <div class="hmode-switch" role="group" aria-label="持股輸入模式">
                    <button type="button" class="hmode-btn ${hMode === "shares" ? "active" : ""}" data-hmode="shares">📊 填股數 (自動×收盤)</button>
                    <button type="button" class="hmode-btn ${hMode === "value" ? "active" : ""}" data-hmode="value">💵 填現值</button>
                </div>
                <button type="button" id="fill-top10-val-btn" class="btn-small">${hMode === "shares" ? "⚡ 帶入 Top 10 (13%→7% 股數)" : "⚡ 帶入 Top 10 (13%→7% 現值)"}</button>
                <button type="button" id="sync-pool-sum-btn" class="btn-small">🔄 立即同步至上方</button>
                <label class="sync-toggle"><input type="checkbox" id="auto-sync-pool-chk" ${autoSync ? "checked" : ""}> 🔗 自動合併合計 ➔ 上方證券池</label>
                <button type="button" id="clear-held-btn" class="btn-small">清空</button>
                ${winBadge}
                <span id="screener-slot-tag" class="ticker-pill font-mono">每檔均額 ${curPrefix}${fmtNum(targetPerSlot, 0)} (傾斜 13%→7%)</span>
                <span id="screener-held-sum-tag" class="ticker-pill font-mono">已填合計 ${curPrefix}${fmtNum(heldEntries.reduce((a, e) => a + (e.value || 0), 0), 0)}</span>
            </div>

            <div id="stock-pos-grid" class="stock-pos-grid"></div>

            <details class="batch-paste-drawer">
                <summary class="font-mono">進階：逗號批次貼上／匯出持股文字（支援 <code>代號@股數</code> 與 <code>代號:市值</code>） ▾</summary>
                <div class="batch-paste-row">
                    <input id="held-input" type="text" class="holdings-input font-mono" value="${escapeHtml(curStr)}" placeholder="${isTw ? "例: 2330@120, 2317@800 或 2330:300000" : "例: HON@41, SNPS@18 或 HON:9350"}">
                    <button type="button" id="fill-top10-btn" class="btn-small">僅帶入代號</button>
                </div>
            </details>

            <div class="screener-subbar">
                <div class="cash-input-wrap">
                    <label>本次預計新投入證券池現金 (${isTw ? "TWD" : "USD"})：</label>
                    <input id="new-cash-input" type="number" class="new-cash-input font-mono" value="${newCash}" min="0" step="any" placeholder="${isTw ? "例: 200000" : "例: 10000"}">
                </div>
                <div class="mode-toggle">
                    <button type="button" class="mode-btn ${mode === "rebalance" ? "active" : ""}" data-smode="rebalance">🔄 換股日模式（賣出＋削峰＋買新）</button>
                    <button type="button" class="mode-btn ${mode === "deposit" ? "active" : ""}" data-smode="deposit">💵 平日入金模式（不換股・只補最輕）</button>
                </div>
            </div>

            <div id="screener-trim-rule-bar" class="trim-rule-bar font-mono">
                ${buildRuleGridHtml(poolAmt, curPrefix, targetPerSlot, isTw)}
            </div>

            <div id="screener-cash-verdict" class="cash-verdict hidden"></div>
            <div id="screener-diff" class="diff-grid"></div>
            <div id="screener-trim-summary" class="trim-summary-box hidden font-mono"></div>
            <div id="screener-action-plan" class="action-plan-box"></div>

            <div class="rank-table-wrap">
                <table class="rank-table font-mono">
                    <thead>
                        <tr>
                            <th>名次</th>
                            <th>標的</th>
                            <th>最新收盤</th>
                            <th>RankTilt 權重 / 股數</th>
                            <th>63日相對大盤動能</th>
                            <th>${escapeHtml(scr.val_label || "3年相對估值分位")}</th>
                            <th>${escapeHtml(scr.val_ratio_label || (isTw ? "P/E (TTM)" : "EV/Sales倍數"))}</th>
                            <th>總分 Z-Score</th>
                            <th>區間狀態</th>
                        </tr>
                    </thead>
                    <tbody>
                        ${(scr.ranked || []).map((r) => {
                            const rowCls = !r.rev_filter_pass ? "row-filtered" : (r.zone === "TOP10_BUY" ? "row-top10" : "");
                            const zBadge = r.zone === "TOP10_BUY"
                                ? `<span class="badge bull">Top 10 買進區</span>`
                                : (r.zone.includes("KEEP") ? `<span class="badge warning">Top ${scr.buffer_n} 保護帶</span>`
                                    : (r.zone === "REV_FILTER_OUT" ? `<span class="badge bear">營收末20%剔除</span>` : `<span class="badge neutral">觀察區</span>`));
                            const valPct = r.val_rel_3y_pct ?? r.ps_rel_3y_pct;
                            const valRatio = r.val_ratio ?? (isTw ? r.pe_ratio : r.ps_ratio);
                            const extraCol = valRatio !== null && valRatio !== undefined
                                ? `${valRatio}x`
                                : (isTw && r.ttm_rev_yoy_pct !== null && r.ttm_rev_yoy_pct !== undefined
                                    ? fmtPct(r.ttm_rev_yoy_pct, 1, true)
                                    : "--");
                            const slotWeightPct = r.target_weight_pct !== null && r.target_weight_pct !== undefined
                                ? Number(r.target_weight_pct)
                                : 10.0;
                            const slotAmt = poolAmt > 0 ? poolAmt * (slotWeightPct / 100.0) : targetPerSlot;
                            const slotSh = calcOrderShares(slotAmt, r.close, isTw);
                            const wtTag = r.target_weight_pct ? `${slotWeightPct.toFixed(1)}%` : "10%參";
                            return `
                                <tr class="${rowCls}">
                                    <td><b>#${r.rank}</b></td>
                                    <td>${escapeHtml(r.name)}</td>
                                    <td>${fmtNum(r.close, 2)}</td>
                                    <td><span class="share-pill">${wtTag} · ${escapeHtml(slotSh.label)}</span></td>
                                    <td style="color:${r.rel_mom_63d_pct >= 0 ? "var(--bull)" : "var(--bear)"}">${fmtPct(r.rel_mom_63d_pct, 2, true)}</td>
                                    <td>${fmtPct(valPct, 1)}</td>
                                    <td>${extraCol}</td>
                                    <td><b>${Number(r.score).toFixed(3)}</b></td>
                                    <td>${zBadge}</td>
                                </tr>`;
                        }).join("")}
                    </tbody>
                </table>
            </div>
        `;

        renderStockPositionGrid(scr, isTw, holdKey);
        renderScreenerDiffAndTable(scr, isTw, holdKey);

        document.querySelectorAll(".hmode-btn").forEach((hbtn) => {
            hbtn.addEventListener("click", () => {
                const nextMode = hbtn.getAttribute("data-hmode") === "shares" ? "shares" : "value";
                if (state[hModeKey] === nextMode) return;
                const resolved = resolveHeldEntries(scr, state[holdKey] || "");
                const converted = resolved.map((e) => {
                    if (nextMode === "shares") {
                        const sh = e.shares && e.shares > 0
                            ? e.shares
                            : (e.value && e.price ? Math.round(e.value / e.price) : null);
                        return { symbol: e.symbol, shares: sh, value: e.value, entryMode: sh ? "shares" : "value" };
                    }
                    const val = e.value && e.value > 0 ? Math.round(e.value) : null;
                    return { symbol: e.symbol, shares: null, value: val, entryMode: "value" };
                });
                state[hModeKey] = nextMode;
                state[holdKey] = serializeHeldEntries(converted);
                saveState(state);
                syncAutoPoolsFromHoldings(true);
                renderScreenerTab();
            });
        });

        const autoSyncChk = document.getElementById("auto-sync-pool-chk");
        if (autoSyncChk) {
            autoSyncChk.addEventListener("change", () => {
                state[syncKey] = Boolean(autoSyncChk.checked);
                saveState(state);
                if (state[syncKey]) {
                    syncAutoPoolsFromHoldings(true);
                } else {
                    updatePoolSyncNotes();
                    renderCalculatorOutputs();
                }
                updateScreenerTrimHints();
            });
        }

        document.getElementById("held-input").addEventListener("input", (e) => {
            state[holdKey] = e.target.value;
            saveState(state);
            syncAutoPoolsFromHoldings(false);
            renderStockPositionGrid(scr, isTw, holdKey);
            updateScreenerTrimHints();
        });
        document.getElementById("fill-top10-btn").addEventListener("click", () => {
            const val = (scr.default_top10 || []).join(", ");
            state[holdKey] = val;
            saveState(state);
            document.getElementById("held-input").value = val;
            syncAutoPoolsFromHoldings(false);
            renderStockPositionGrid(scr, isTw, holdKey);
            updateScreenerTrimHints();
        });
        document.getElementById("fill-top10-val-btn").addEventListener("click", () => {
            const latestSizing = getScreenerPoolSizing(scr, isTw, resolveHeldEntries(scr, state[holdKey] || ""));
            const curHMode = state[hModeKey] === "shares" ? "shares" : "value";
            const topList = scr.default_top10 || [];
            const wts = getRankTiltWeights(topList.length, Number(scr.rank_tilt_hi) || 1.30, Number(scr.rank_tilt_lo) || 0.70);
            const val = topList.map((t, idx) => {
                const sym = String(t).toUpperCase();
                const slotVal = Math.max(100, Math.round(latestSizing.poolAmt * wts[idx]));
                if (curHMode === "shares") {
                    const px = getStockPrice(scr, sym);
                    if (px && px > 0) {
                        const sh = Math.max(1, Math.floor(slotVal / px));
                        return `${sym}@${sh}`;
                    }
                }
                return `${sym}:${slotVal}`;
            }).join(", ");
            state[holdKey] = val;
            saveState(state);
            document.getElementById("held-input").value = val;
            syncAutoPoolsFromHoldings(false);
            renderStockPositionGrid(scr, isTw, holdKey);
            updateScreenerTrimHints();
        });
        document.getElementById("sync-pool-sum-btn").addEventListener("click", () => {
            const sumVal = Math.round(
                resolveHeldEntries(scr, state[holdKey] || "").reduce((acc, e) => acc + (e.value || 0), 0)
            );
            if (sumVal <= 0) return;
            const poolKey = isTw ? "twStock" : "usStock";
            const inputId = isTw ? "in-tw-stock" : "in-us-stock";
            state[poolKey] = sumVal;
            saveState(state);
            const poolInput = document.getElementById(inputId);
            if (poolInput) poolInput.value = sumVal;
            updatePoolSyncNotes();
            renderCalculatorOutputs();
            updateScreenerTrimHints();
        });
        document.getElementById("clear-held-btn").addEventListener("click", () => {
            state[holdKey] = "";
            saveState(state);
            const rawBox = document.getElementById("held-input");
            if (rawBox) rawBox.value = "";
            updatePoolSyncNotes();
            renderStockPositionGrid(scr, isTw, holdKey);
            updateScreenerTrimHints();
        });
        document.getElementById("new-cash-input").addEventListener("input", (e) => {
            const v = parseFloat(e.target.value);
            state[cashKey] = Number.isFinite(v) && v >= 0 ? v : 0;
            saveState(state);
            renderScreenerDiffAndTable(scr, isTw, holdKey);
        });
        document.querySelectorAll(".mode-btn").forEach((mbtn) => {
            mbtn.addEventListener("click", () => {
                state.screenerMode = mbtn.getAttribute("data-smode") || "rebalance";
                saveState(state);
                document.querySelectorAll(".mode-btn").forEach((b) => b.classList.remove("active"));
                mbtn.classList.add("active");
                renderScreenerDiffAndTable(scr, isTw, holdKey);
            });
        });
    }

    function renderHealthSection(rep) {
        const pill = document.getElementById("health-status-pill");
        const body = document.getElementById("health-body");
        if (!pill || !body) return;
        if (!rep) {
            pill.textContent = "尚未執行 health_check.py";
            pill.className = "badge neutral";
            body.innerHTML = `<p style="color:var(--text-muted);font-size:0.8rem">請執行 <code>python health_check.py --mode dry-run</code> 或安裝排程 <code>install_scheduler.bat</code> 產出最新體制與 HY OAS 報告。</p>`;
            return;
        }
        const st = rep.overall_status || "unknown";
        const cls = st === "green" ? "bull" : (st === "red" ? "bear" : (st === "yellow" ? "warning" : "neutral"));
        const icon = st === "green" ? "🟢" : (st === "red" ? "🔴" : (st === "yellow" ? "🟡" : "⚪"));
        pill.textContent = `${icon} ${st.toUpperCase()} (${rep.as_of_date || "--"})`;
        pill.className = `badge ${cls}`;

        const hy = rep.hy_oas || {};
        const hyPct = hy.latest_pct != null && Number.isFinite(Number(hy.latest_pct))
            ? Number(hy.latest_pct)
            : (hy.latest_bps != null && Number.isFinite(Number(hy.latest_bps)) ? Number(hy.latest_bps) / 100 : null);
        const hyWord = hyPct === null ? "--" : (hyPct >= 5.0 ? "緊縮禁借" : (hyPct >= 4.0 ? "偏緊警戒" : "正常"));
        const hySub = hyPct === null
            ? escapeHtml(hy.label || "--")
            : (hyPct >= 5.0
                ? "🔴 已破 5.0% 紅線｜嚴禁借貸或加槓桿"
                : (hyPct >= 4.0
                    ? `🟡 距 5.0% 紅線尚餘 +${(5.0 - hyPct).toFixed(2)}%（<4%正常・4~5%警戒）`
                    : `🟢 距 5.0% 紅線尚餘 +${(5.0 - hyPct).toFixed(2)}%（<4%正常・4~5%警戒）`));
        const sc = rep.sc_regime || {};
        const a4 = sc.alarm4 || {};
        const a2 = sc.alarm2 || {};
        const a3 = sc.alarm3 || {};
        const l4 = sc.layer4 || {};
        const rems = rep.periodic?.reminders || [];

        body.innerHTML = `
            <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
                <span class="font-mono" style="font-size:0.74rem;color:var(--text-muted)">最後巡檢：${escapeHtml(rep.generated_at || rep.as_of_date || "--")}</span>
                <button type="button" id="health-refresh-btn" class="btn-small">↻ 重跑體制巡檢</button>
            </div>
            <div class="health-grid font-mono">
                <div class="kpi-box">
                    <span class="kpi-label">🇺🇸 企業違約風險（垃圾債利差｜紅線 ≥5.0%）</span>
                    <div class="kpi-val">${hyPct !== null ? `${hyPct.toFixed(2)}%（${hyWord}）` : "--"}</div>
                    <div class="kpi-sub">${hySub}</div>
                </div>
                <div class="kpi-box">
                    <span class="kpi-label">📈 鬧鐘 ④ 1Y波動 (參考; 已由 SV25 防護)</span>
                    <div class="kpi-val">美 ${a4.us?.vol_1y_pct ?? "--"}% / 台 ${a4.tw?.vol_1y_pct ?? "--"}%</div>
                    <div class="kpi-sub">門檻 >30%~35%</div>
                </div>
                <div class="kpi-box">
                    <span class="kpi-label">🌊 鬧鐘 ② 滾動2年破220MA / ③ ^IRX</span>
                    <div class="kpi-val">美${a2.us?.breaks_2y ?? "--"}次 · 台${a2.tw?.breaks_2y ?? "--"}次</div>
                    <div class="kpi-sub">^IRX ${a3.latest_pct ?? "--"}% · 水下 ${l4.redline_b?.current_uw_days ?? "--"} 日</div>
                </div>
            </div>
            ${rems.length ? `<ul class="health-rem-list">${rems.map((r) => `<li>${escapeHtml(r.text)}</li>`).join("")}</ul>` : `<p style="color:var(--text-muted);font-size:0.78rem">✅ 目前無紅燈或週期待辦，下次 3～5 年參數高原重審：${escapeHtml(rep.periodic?.next_re_audit_window || "2029–2030")}</p>`}
        `;
        const hBtn = document.getElementById("health-refresh-btn");
        if (hBtn) {
            hBtn.addEventListener("click", async () => {
                hBtn.textContent = "巡檢中...";
                hBtn.disabled = true;
                try {
                    const url = `${IS_FLASK ? "" : RENDER_API_BASE}/api/health-report/refresh`;
                    const r = await fetch(url, { method: "POST", cache: "no-store" });
                    const res = await r.json();
                    if (res.ok && res.report) {
                        PAYLOAD.health_report = res.report;
                        renderHealthSection(res.report);
                    }
                } finally {
                    const b2 = document.getElementById("health-refresh-btn");
                    if (b2) {
                        b2.textContent = "↻ 重跑體制巡檢";
                        b2.disabled = false;
                    }
                }
            });
        }
    }

    function renderUserDriftBanner(diag) {
        const cockpit = document.getElementById("today-cockpit");
        const verdictEl = document.getElementById("cockpit-verdict");
        const pillsEl = document.getElementById("cockpit-pills");
        const urgentList = document.getElementById("cockpit-urgent-list");
        const notesDrawer = document.getElementById("cockpit-notes-drawer");
        const notesList = document.getElementById("cockpit-notes-list");
        const notesCount = document.getElementById("cockpit-notes-count");
        if (!cockpit || !PAYLOAD?.screener) return;

        const urgentItems = [];
        const noteItems = [];

        // 0. Backend data/quote/proxy degradation warnings (urgent)
        const warnSeen = new Set();
        const addDegraded = (txt) => {
            if (!txt || warnSeen.has(txt)) return;
            warnSeen.add(txt);
            urgentItems.push({ cls: "danger", html: `⚠️ <b>[系統資料警訊]</b> ${escapeHtml(txt)}` });
        };
        (PAYLOAD.global_status?.degraded_warnings || []).forEach(addDegraded);
        if (warnSeen.size === 0) {
            const fbQuotes = PAYLOAD.quotes?._fallback_keys || [];
            if (fbQuotes.length > 0) {
                addDegraded(`部分期貨/匯率報價改用預設舊價 (${fbQuotes.join(", ")})，請稍後重刷再下單`);
            }
            const fbSv = PAYLOAD.semivol?.degraded_fallback || [];
            if (fbSv.length > 0) {
                addDegraded(`SV25 主動股日報酬降級為大盤代理 (${fbSv.join("/")})`);
            }
            if (PAYLOAD.screener?.us?.val_stale_warning) {
                addDegraded(`美股 SEC EV/Sales 底稿已逾 110 天 (${PAYLOAD.screener.us.val_base_date || ""})，請執行季更新`);
            }
        }

        // 0b. Mandatory SV25 deep stock-cut alerts (urgent)
        if (diag.usStockCutUsd > 100 && diag.usStock > 0) {
            const cutPct = (diag.usStockCutUsd / diag.usStock) * 100;
            urgentItems.push({
                cls: "danger",
                html: `🚨 <b>[SV25 深度急煞：美股須減碼現股]</b> 期貨已歸零，須等比例減碼美股現股約 <b>US$ ${fmtNum(diag.usStockCutUsd, 0)}</b>（每檔約減 <b>${cutPct.toFixed(1)}%</b>）。`,
            });
        }
        if (diag.twStockCutTwd > 5000 && diag.twStock > 0) {
            const cutPct = (diag.twStockCutTwd / diag.twStock) * 100;
            urgentItems.push({
                cls: "danger",
                html: `🚨 <b>[SV25 深度急煞：台股須減碼現股]</b> 期貨已歸零，須等比例減碼台股現股約 <b>NT$ ${fmtNum(diag.twStockCutTwd, 0)}</b>（每檔約減 <b>${cutPct.toFixed(1)}%</b>）。`,
            });
        }

        // 0c. Actionable futures outside buffer (urgent)
        const futCount = (diag.actionableFutures || []).length;
        if (futCount > 0) {
            const legsTxt = diag.actionableFutures
                .map((x) => `${escapeHtml(x.sym)} ${x.diff > 0 ? `買 +${x.diff}` : `賣 ${x.diff}`} 口`)
                .join("、");
            urgentItems.push({
                cls: "warn",
                html: `⚡ <b>[期貨待下單]</b> 超出緩衝帶：<b>${legsTxt}</b>（見下方試算表）`,
            });
        }

        // 0d. New engine signal events today / rebalance windows / rollovers / red sentinel
        const scUs = PAYLOAD.scheme_c?.us || {};
        const scTw = PAYLOAD.scheme_c?.tw || {};
        const sv = PAYLOAD.semivol || {};
        const cta = PAYLOAD.cta || {};
        const sat = PAYLOAD.ibit_satellite;
        if (scUs.signal_changed_today) {
            urgentItems.push({ cls: "warn", html: `🇺🇸 <b>[美股 SC 變階]</b> ${scUs.raw_sc_yesterday}x ➔ ${scUs.raw_sc_target}x（最終 ${Number(scUs.final_target_lev).toFixed(2)}x）` });
        }
        if (scTw.signal_changed_today) {
            urgentItems.push({ cls: "warn", html: `🇹🇼 <b>[台股 SC 變階]</b> ${scTw.raw_sc_yesterday}x ➔ ${scTw.raw_sc_target}x（最終 ${Number(scTw.final_target_lev).toFixed(2)}x）` });
        }
        if (sv.emerg_triggered_on_latest_bar) {
            urgentItems.push({ cls: "danger", html: `🚨 <b>[SV25 平日急煞]</b> 降幅≥25%，核心倍率切至 <b>${(Number(sv.active_scale) * 100).toFixed(0)}%</b>` });
        } else if (sv.triggered_on_latest_bar) {
            urgentItems.push({ cls: "warn", html: `⚡ <b>[SV25 週五調倉]</b> 核心倍率切至 <b>${(Number(sv.active_scale) * 100).toFixed(0)}%</b>` });
        }
        if (cta.any_action_latest) {
            urgentItems.push({ cls: "warn", html: `🧭 <b>[週五黃金 CTA3 調倉]</b> 請展開 CTA 明細核對 1OZ / 10Y / MCL 目標口數` });
        }
        const ustStatus = computeUstLadderStatus(state.ustLadder);
        const ustPlan = computeUstLadderPlan(diag.usCash);
        updateUstLadderUi();
        ustStatus.active.forEach((r) => {
            const rollAmt = ustPlan.rungs[r.idx - 1] || 0;
            const amtHint = rollAmt > 0 ? `（建議續滾約 <b>US$ ${fmtNum(rollAmt, 0)}</b>）` : "";
            if (r.daysLeft <= 0) {
                urgentItems.push({
                    cls: "danger",
                    html: `🏛️ <b>[US-T ${r.label} 已到期]</b> ${escapeHtml(r.dateStr)}（${r.daysLeft === 0 ? "今日到期" : `已過 ${Math.abs(r.daysLeft)} 天`}），請確認本金入帳並續買 3M Direct US-T${amtHint}，續買後更新日期！`,
                });
            } else if (r.daysLeft <= 7) {
                urgentItems.push({
                    cls: "warn",
                    html: `🏛️ <b>[US-T ${r.label} 即將到期]</b> ${escapeHtml(r.dateStr)}（餘 <b>${r.daysLeft}</b> 天），準備續滾 3M Direct US-T${amtHint}`,
                });
            } else if (r.daysLeft <= 14) {
                noteItems.push({
                    cls: "info",
                    html: `🏛️ <b>[US-T ${r.label} 到期預告]</b> ${escapeHtml(r.dateStr)}（餘 ${r.daysLeft} 天）${amtHint}`,
                });
            }
        });
        if (PAYLOAD.screener?.us?.is_rebalance_window) {
            urgentItems.push({ cls: "warn", html: `🇺🇸 <b>[美股月底換股窗]</b> 餘 ${PAYLOAD.screener.us.days_to_rebalance} 天` });
        }
        if (PAYLOAD.screener?.tw?.is_rebalance_window) {
            urgentItems.push({ cls: "warn", html: `🇹🇼 <b>[台股季末換股窗]</b> 餘 ${PAYLOAD.screener.tw.days_to_rebalance} 天` });
        }
        (PAYLOAD.rollovers || []).forEach((rv) => {
            const pairLbl = rv.ibkr_pair || rv.contract_pair || "";
            const hint = (rv.ibkr_front && rv.ibkr_next)
                ? `（僅持有 ${escapeHtml(rv.ibkr_front)} 需轉倉；已持有 ${escapeHtml(rv.ibkr_next)} 可忽略）`
                : "";
            if (rv.phase === "deadline") {
                urgentItems.push({ cls: "danger", html: `🚨 <b>[${escapeHtml(rv.symbol)} 結算逼近]</b> ${escapeHtml(rv.badge)}｜${escapeHtml(pairLbl)}${hint}` });
            } else if (rv.phase === "go") {
                noteItems.push({ cls: "info", html: `📆 <b>[${escapeHtml(rv.symbol)} 轉倉觀察窗]</b> ${escapeHtml(rv.badge)}｜${escapeHtml(pairLbl)}${hint}` });
            }
        });
        if (PAYLOAD.health_report?.has_red) {
            urgentItems.push({ cls: "danger", html: `🩺 <b>[體制哨兵紅燈]</b> ${escapeHtml((PAYLOAD.health_report.red_items || []).join("、"))}` });
        }

        // 1 & 2. Single-stock fat-finger anomaly (>=20% urgent, 15%-18% note) & stock-sum mismatch (note)
        [
            { mkt: "us", label: "美股", holdKey: "heldUs", cur: "US$", autoSync: Boolean(state.autoSyncUsPool) },
            { mkt: "tw", label: "台股", holdKey: "heldTw", cur: "NT$", autoSync: Boolean(state.autoSyncTwPool) },
        ].forEach((cfg) => {
            const scr = PAYLOAD.screener[cfg.mkt];
            if (!scr) return;
            const resolved = resolveHeldEntries(scr, state[cfg.holdKey] || "");
            const sizing = getScreenerPoolSizing(scr, cfg.mkt === "tw", resolved);
            const { enteredPool, sumVal, poolAmt } = sizing;

            if (poolAmt > 0) {
                const bannerTargets = buildTargetMapForHeld(scr, poolAmt, resolved);
                resolved.forEach((e) => {
                    if (!e.value || e.value <= 0) return;
                    const wPct = (e.value / poolAmt) * 100.0;
                    const tgtPct = bannerTargets[e.symbol]?.pct ?? 10.0;
                    if (wPct >= 20.0) {
                        urgentItems.push({
                            cls: "danger",
                            html: `🚨 <b>[${cfg.label}個股異常超重]</b> <code>${escapeHtml(e.symbol)}</code> 佔主動池 <b>${wPct.toFixed(1)}%</b>（遠超目標 ${tgtPct.toFixed(1)}%），請核對是否誤下多倍！`,
                        });
                    } else if (wPct >= 15.0) {
                        noteItems.push({
                            cls: "warn",
                            html: `✂️ <b>[${cfg.label}飆股達標]</b> <code>${escapeHtml(e.symbol)}</code> 佔主動池 <b>${wPct.toFixed(1)}%</b>（下次換股削回目標 ${tgtPct.toFixed(1)}%）`,
                        });
                    }
                });
            }

            if (!cfg.autoSync && sumVal > 0 && enteredPool > 0) {
                const gapPct = (Math.abs(sumVal - enteredPool) / enteredPool) * 100.0;
                if (gapPct > 2.0) {
                    noteItems.push({
                        cls: "info",
                        html: `🔄 <b>[${cfg.label}個股合計不一致]</b> 明細 <b>${cfg.cur} ${fmtNum(sumVal, 0)}</b> vs 上方 <b>${cfg.cur} ${fmtNum(enteredPool, 0)}</b>（差 ${gapPct.toFixed(1)}%） <button type="button" class="btn-small" data-quick-sync="${cfg.mkt}">一鍵同步</button>`,
                    });
                }
            }
        });

        // 3b. IBIT 5% Satellite actionable alerts
        if (sat && diag.ibitValUsd > 0 && diag.grandTotalUsd > 0) {
            const satPct = (diag.ibitValUsd / diag.grandTotalUsd) * 100;
            const capPct = (Number(sat.trim_cap) || 0.08) * 100;
            if (!sat.active_signal_on) {
                urgentItems.push({
                    cls: "danger",
                    html: `🛰️ <b>[IBIT 衛星翻空]</b> BTC-USD ≤ 50MA，請清倉 <b>US$ ${fmtNum(diag.ibitValUsd, 0)}</b> IBIT 轉停短債！`,
                });
            } else if (satPct >= capPct) {
                const trimAmt = Math.max(0, diag.ibitValUsd - diag.grandTotalUsd * (Number(sat.target_weight) || 0.05));
                urgentItems.push({
                    cls: "warn",
                    html: `✂️ <b>[IBIT 衛星收割]</b> 佔比 <b>${satPct.toFixed(1)}%</b> ≥ ${capPct.toFixed(0)}%，賣出 <b>US$ ${fmtNum(trimAmt, 0)}</b> 匯回主盤`,
                });
            }
        } else if (sat && sat.triggered_on_latest_friday) {
            urgentItems.push({
                cls: "warn",
                html: `🛰️ <b>[IBIT 週五翻${sat.active_signal_on ? "多" : "空"}]</b> BTC ${sat.active_signal_on ? ">" : "≤"} 50MA（見衛星卡片）`,
            });
        }

        // Ongoing status notes & non-urgent portfolio drift notes (collapsed by default)
        (PAYLOAD.global_status?.status_notes || []).forEach((sn) => {
            noteItems.push({ cls: "info", html: `⚡ ${escapeHtml(sn)}` });
        });
        const usTgt = diag.usActTgtPct ?? 65;
        const twTgt = diag.twActTgtPct ?? 45;
        if (!diag.usInBand && diag.usTotalUsd > 0) {
            const act = diag.usIntraDeltaUsd > 0 ? "偏多（用新現金或季末調回）" : "偏少（換股日用池內現金補）";
            noteItems.push({
                cls: "warn",
                html: `⚖️ <b>[美股池內配比]</b> <b>${diag.usActRatio.toFixed(1)}% / ${(100 - diag.usActRatio).toFixed(1)}%</b>（目標 ${usTgt}%±5%）：個股${diag.usIntraDeltaUsd > 0 ? "超配" : "短少"} <b>US$ ${fmtNum(Math.abs(diag.usIntraDeltaUsd), 0)}</b> — ${act}`,
            });
        }
        if (!diag.twInBand && diag.twTotalTwd > 0) {
            const act = diag.twIntraDeltaTwd > 0 ? "偏多（用新現金或季末調回）" : "偏少（換股日補現股）";
            noteItems.push({
                cls: "warn",
                html: `⚖️ <b>[台股池內配比]</b> <b>${diag.twActRatio.toFixed(1)}% / ${(100 - diag.twActRatio).toFixed(1)}%</b>（目標 ${twTgt}%±5%）：個股${diag.twIntraDeltaTwd > 0 ? "超配" : "短少"} <b>NT$ ${fmtNum(Math.abs(diag.twIntraDeltaTwd), 0)}</b> — ${act}`,
            });
        }
        if (diag.crossDev > 8 && diag.totalUsd > 0) {
            const fillMsg = diag.moveUsd > 0
                ? `新資金優先補美股約 <b>US$ ${fmtNum(diag.moveUsd, 0)}</b>`
                : `新資金優先補台股約 <b>NT$ ${fmtNum(-diag.moveUsd * diag.fx, 0)}</b>`;
            noteItems.push({
                cls: "info",
                html: `🌐 <b>[美台跨市場配比]</b> 美 <b>${diag.usShareActual.toFixed(1)}%</b> / 台 <b>${(100 - diag.usShareActual).toFixed(1)}%</b>（目標 60/40 ±8%）：${fillMsg}`,
            });
        }

        const hasDanger = urgentItems.some((x) => x.cls === "danger");
        cockpit.classList.remove("hidden", "ok", "act", "danger");
        cockpit.classList.add(hasDanger ? "danger" : (urgentItems.length > 0 ? "act" : "ok"));
        if (verdictEl) {
            verdictEl.textContent = urgentItems.length > 0
                ? `${hasDanger ? "🚨" : "⚡"} 今日需執行動作（${urgentItems.length} 項）`
                : "✅ 今日免下單・系統穩定運作中";
        }

        // Compact 4-pill overview
        const svPct = Math.round(Number(sv.active_scale ?? 1.0) * 100);
        const svPillCls = svPct >= 99 ? "ok" : (svPct >= 60 ? "warn" : "danger");
        const ibOn = Boolean(sat?.active_signal_on);
        const hyObj = PAYLOAD.health_report?.hy_oas || {};
        const hyPct = hyObj.latest_pct != null && Number.isFinite(Number(hyObj.latest_pct))
            ? Number(hyObj.latest_pct)
            : (hyObj.latest_bps != null && Number.isFinite(Number(hyObj.latest_bps)) ? Number(hyObj.latest_bps) / 100 : null);
        const hasRed = Boolean(PAYLOAD.health_report?.has_red);
        let creditPillHtml = `<span class="cockpit-pill">信貸 --</span>`;
        if (hasRed) {
            creditPillHtml = `<span class="cockpit-pill danger">🚨 體制紅燈</span>`;
        } else if (hyPct !== null) {
            if (hyPct >= 5.0) creditPillHtml = `<span class="cockpit-pill danger">信貸 🔴 緊縮禁借 (${hyPct.toFixed(1)}%)</span>`;
            else if (hyPct >= 4.0) creditPillHtml = `<span class="cockpit-pill warn">信貸 🟡 偏緊 (${hyPct.toFixed(1)}%)</span>`;
            else creditPillHtml = `<span class="cockpit-pill ok">信貸 🟢 正常 (${hyPct.toFixed(1)}%)</span>`;
        }
        if (pillsEl) {
            const cockpitPills = [
                `<span class="cockpit-pill ${futCount > 0 ? "warn" : "ok"}">期貨待下單 ${futCount}</span>`,
                `<span class="cockpit-pill ${svPillCls}">SV25 ${svPct}%</span>`,
                `<span class="cockpit-pill ${ibOn ? "ok" : ""}">IBIT ${ibOn ? "5%多" : "空手"}</span>`,
                creditPillHtml,
            ];
            if (ustStatus.nearest) {
                const n = ustStatus.nearest;
                const nTxt = n.daysLeft <= 0 ? (n.daysLeft === 0 ? "今日到期" : "已到期") : `餘 ${n.daysLeft}天`;
                cockpitPills.push(`<span class="cockpit-pill ${n.pillCls}">US-T${n.idx} ${escapeHtml(nTxt)}</span>`);
            }
            pillsEl.innerHTML = cockpitPills.join("");
        }

        if (urgentList) {
            if (urgentItems.length > 0) {
                urgentList.classList.remove("hidden");
                urgentList.innerHTML = urgentItems.map((it) => `<li class="drift-item ${it.cls}">${it.html}</li>`).join("");
            } else {
                urgentList.classList.add("hidden");
                urgentList.innerHTML = "";
            }
        }
        if (notesDrawer && notesList && notesCount) {
            notesCount.textContent = String(noteItems.length);
            if (noteItems.length > 0) {
                notesDrawer.classList.remove("hidden");
                notesList.innerHTML = noteItems.map((it) => `<li class="drift-item ${it.cls}">${it.html}</li>`).join("");
            } else {
                notesDrawer.classList.add("hidden");
                notesList.innerHTML = "";
            }
        }

        cockpit.querySelectorAll("[data-quick-sync]").forEach((btn) => {
            btn.addEventListener("click", () => {
                const mkt = btn.getAttribute("data-quick-sync");
                const scr = PAYLOAD?.screener?.[mkt];
                if (!scr) return;
                const isTw = mkt === "tw";
                const holdKey = isTw ? "heldTw" : "heldUs";
                const poolKey = isTw ? "twStock" : "usStock";
                const inputId = isTw ? "in-tw-stock" : "in-us-stock";
                const sumVal = Math.round(
                    resolveHeldEntries(scr, state[holdKey] || "").reduce((acc, e) => acc + (e.value || 0), 0)
                );
                if (sumVal <= 0) return;
                state[poolKey] = sumVal;
                saveState(state);
                const inp = document.getElementById(inputId);
                if (inp) inp.value = sumVal;
                renderCalculatorOutputs();
                if (ACTIVE_TAB === mkt) updateScreenerTrimHints();
            });
        });

        // Auto-expand only drawers with active triggers on initial load
        if (!DRAWERS_AUTO_OPENED) {
            DRAWERS_AUTO_OPENED = true;
            const autoOpen = (id, cond) => {
                const el = document.getElementById(id);
                if (el && cond) el.open = true;
            };
            autoOpen("drawer-sc-sv", Boolean(scUs.signal_changed_today || scTw.signal_changed_today || sv.triggered_on_latest_bar));
            autoOpen("drawer-cta", Boolean(cta.any_action_latest));
            autoOpen("drawer-ibit", Boolean(sat?.triggered_on_latest_friday || (sat && diag.ibitValUsd > 0 && !sat.active_signal_on)));
            autoOpen("drawer-screener", Boolean(PAYLOAD.screener?.us?.is_rebalance_window || PAYLOAD.screener?.tw?.is_rebalance_window));
            autoOpen("health-drawer", Boolean(PAYLOAD.health_report?.has_red));
            autoOpen("drawer-rollover", (PAYLOAD.rollovers || []).some((rv) => rv.phase === "deadline") || ustStatus.active.some((r) => r.phase === "deadline"));
        }
    }

    function renderRolloverRadar(list) {
        const items = list || [];
        const ustStatus = computeUstLadderStatus(state.ustLadder);
        const ustPlan = computeUstLadderPlan(state.usCash);
        const worstUst = ustStatus.nearest;
        const rungLines = [0, 1, 2].map((i) => {
            const st = ustStatus.entries[i];
            const amt = ustPlan.rungs[i] || 0;
            const amtStr = amt > 0 ? `$${Math.round(amt / 1000)}k` : "暫免";
            const dStr = st
                ? `${escapeHtml(st.dateStr)} (${st.daysLeft <= 0 ? (st.daysLeft === 0 ? "今日" : `逾期${Math.abs(st.daysLeft)}天`) : `餘${st.daysLeft}天`})`
                : "未設定";
            return `<div>第${i + 1}筆 ${amtStr}：<b>${dStr}</b></div>`;
        }).join("");
        const ustHasDead = ustStatus.active.some((r) => r.phase === "deadline");
        const ustHasGo = ustStatus.active.some((r) => r.phase === "go");
        const ustCardHtml = `
            <div class="roll-card">
                <div class="roll-top">
                    <span class="roll-sym font-mono">US-T</span>
                    <span class="badge ${worstUst ? escapeHtml(worstUst.statusClass) : "neutral"}">${worstUst ? escapeHtml(worstUst.badge) : "未設定梯隊"}</span>
                </div>
                <div class="roll-pair font-mono">3-Rung Monthly Ladder</div>
                <div class="roll-date font-mono" style="line-height:1.5">${rungLines}</div>
                <div class="roll-note">建議現金緩衝 <b>US$ ${fmtNum(ustPlan.cashBuffer, 0)}</b>（${ustPlan.bufPct.toFixed(0)}%）＋ US-T <b>US$ ${fmtNum(ustPlan.tbillTotal, 0)}</b>。到期自動兌付免手續費；提前賣小額 Odd Lot 請改 Limit 略低 0.01～0.02。</div>
            </div>`;
        document.getElementById("rollover-grid").innerHTML = items.map((rv) => {
            const mainPair = rv.ibkr_pair || rv.contract_pair;
            const showCme = Boolean(rv.ibkr_pair && rv.ibkr_pair !== rv.contract_pair && rv.market === "US");
            const showCheck = (rv.phase === "go" || rv.phase === "deadline") && rv.ibkr_front && rv.ibkr_next;
            return `
            <div class="roll-card">
                <div class="roll-top">
                    <span class="roll-sym font-mono">${escapeHtml(rv.symbol)}</span>
                    <span class="badge ${escapeHtml(rv.status_class)}">${escapeHtml(rv.badge)}</span>
                </div>
                <div class="roll-pair font-mono">${escapeHtml(mainPair)}</div>
                ${showCme ? `<div class="roll-cme font-mono" style="font-size:0.7rem;color:var(--text-dim);margin-top:-2px;margin-bottom:4px">CME 代碼：${escapeHtml(rv.contract_pair)}</div>` : ""}
                <div class="roll-date font-mono">${escapeHtml(rv.deadline_label)}：<b>${escapeHtml(rv.deadline_date)}</b></div>
                ${showCheck ? `<div class="roll-check font-mono" style="font-size:0.72rem;color:var(--warning);margin-bottom:4px">僅持有 <b>${escapeHtml(rv.ibkr_front)}</b> 才需轉倉；已持有 <b>${escapeHtml(rv.ibkr_next)}</b> 免動</div>` : ""}
                <div class="roll-note">${escapeHtml(rv.note)}</div>
            </div>`;
        }).join("") + ustCardHtml;
        const rvPill = document.getElementById("pill-rollover");
        if (rvPill) {
            const dead = items.filter((x) => x.phase === "deadline").map((x) => x.symbol);
            const go = items.filter((x) => x.phase === "go").map((x) => x.symbol);
            if (ustHasDead) dead.push("US-T");
            else if (ustHasGo) go.push("US-T");
            if (dead.length > 0) {
                rvPill.textContent = `🚨 ${dead.join("/")}`;
                rvPill.className = "badge bear font-mono";
            } else if (go.length > 0) {
                rvPill.textContent = `🎯 觀察窗: ${go.join("/")}`;
                rvPill.className = "badge warning font-mono";
            } else {
                rvPill.textContent = "🟢 暫無急轉";
                rvPill.className = "badge bull font-mono";
            }
        }
    }

    function bindToggleAllDrawers() {
        if (TOGGLE_ALL_BOUND) return;
        TOGGLE_ALL_BOUND = true;
        const btn = document.getElementById("toggle-all-details-btn");
        if (!btn) return;
        const ids = ["drawer-sc-sv", "drawer-cta", "drawer-ibit", "drawer-screener", "health-drawer", "drawer-rollover"];
        btn.addEventListener("click", () => {
            const els = ids.map((id) => document.getElementById(id)).filter(Boolean);
            const anyClosed = els.some((el) => !el.open);
            els.forEach((el) => { el.open = anyClosed; });
            btn.textContent = anyClosed ? "⊟ 收合全部明細" : "⊞ 展開全部明細";
        });
    }

    function renderAll() {
        const gs = PAYLOAD.global_status || {};
        const pill = document.getElementById("global-action-pill");
        const dot = document.getElementById("brand-dot");
        pill.textContent = gs.headline || "訊號已就緒";
        pill.className = `action-pill ${gs.has_action ? "warn" : "bull"}`;
        dot.className = `brand-dot ${gs.has_action ? "warn" : ""}`;

        const isUpdating = Boolean(IS_FLASK && PAYLOAD?._meta?.is_updating);
        const syncTag = SYNCED_FROM_RENDER ? " · ⚡即時" : "";
        document.getElementById("data-date-tag").textContent = isUpdating
            ? `美 ${PAYLOAD.asof?.us || "--"} · 台 ${PAYLOAD.asof?.tw || "--"} · 🔄 背景同步最新收盤中...`
            : `美 ${PAYLOAD.asof?.us || "--"} · 台 ${PAYLOAD.asof?.tw || "--"}${syncTag}`;

        const refEl = document.getElementById("refresh-btn");
        if (refEl) {
            refEl.classList.remove("hidden");
            refEl.title = IS_FLASK ? "強制重新抓取最新行情" : "從 Render 即時伺服器同步最新行情";
        }

        const scSvPill = document.getElementById("pill-sc-sv");
        if (scSvPill) {
            const usF = Number(PAYLOAD.scheme_c?.us?.final_target_lev ?? 0).toFixed(2);
            const twF = Number(PAYLOAD.scheme_c?.tw?.final_target_lev ?? 0).toFixed(2);
            const svP = Math.round(Number(PAYLOAD.semivol?.active_scale ?? 1.0) * 100);
            scSvPill.textContent = `MNQ ${usF}x · TMF ${twF}x · SV ${svP}%`;
            scSvPill.className = `badge ${svP >= 99 ? "bull" : (svP >= 60 ? "warning" : "bear")} font-mono`;
        }
        const scrPill = document.getElementById("pill-screener");
        if (scrPill) {
            const usD = PAYLOAD.screener?.us?.days_to_rebalance;
            const twD = PAYLOAD.screener?.tw?.days_to_rebalance;
            const usW = Boolean(PAYLOAD.screener?.us?.is_rebalance_window);
            const twW = Boolean(PAYLOAD.screener?.tw?.is_rebalance_window);
            scrPill.textContent = `美餘 ${usD ?? "--"}天 · 台餘 ${twD ?? "--"}天`;
            scrPill.className = `badge ${(usW || twW) ? "warning" : "neutral"} font-mono`;
        }

        renderSchemeCard("card-sc-us", PAYLOAD.scheme_c.us, "🇺🇸 引擎 ①：美股 Scheme C × 0.80");
        renderSchemeCard("card-sc-tw", PAYLOAD.scheme_c.tw, "🇹🇼 引擎 ①：台股 Scheme C × 0.80");
        renderSemivolCard(PAYLOAD.semivol);
        renderCtaSection(PAYLOAD.cta);
        renderIbitSatellite(PAYLOAD.ibit_satellite);
        const activeEl = document.activeElement;
        const inScreener = Boolean(activeEl && document.getElementById("screener-body")?.contains(activeEl));
        if (inScreener) {
            updateScreenerTrimHints();
        } else {
            renderScreenerTab();
        }
        renderHealthSection(PAYLOAD.health_report);
        renderRolloverRadar(PAYLOAD.rollovers);

        document.getElementById("loading-box").classList.add("hidden");
        document.getElementById("main-content").classList.remove("hidden");
        bindToggleAllDrawers();
        bindCalculatorInputs();
        syncAutoPoolsFromHoldings(false, true);
        renderCalculatorOutputs();
    }

    function scheduleSyncPoll(prevGenAt) {
        if (!IS_FLASK || !PAYLOAD?._meta?.is_updating || SYNC_POLL_TIMER) return;
        let tries = 0;
        SYNC_POLL_TIMER = setInterval(async () => {
            tries += 1;
            try {
                const r = await fetch("/api/dashboard", { cache: "no-store" });
                if (r.ok && r.status === 200) {
                    const fresh = await r.json();
                    const stillUpdating = Boolean(fresh?._meta?.is_updating);
                    if (!stillUpdating || fresh.generated_at !== prevGenAt || tries >= 20) {
                        PAYLOAD = fresh;
                        renderAll();
                        if (!stillUpdating || tries >= 20) {
                            clearInterval(SYNC_POLL_TIMER);
                            SYNC_POLL_TIMER = null;
                        }
                    }
                }
            } catch {
                if (tries >= 20) {
                    clearInterval(SYNC_POLL_TIMER);
                    SYNC_POLL_TIMER = null;
                }
            }
        }, 3500);
    }

    document.querySelectorAll(".tab-btn").forEach((btn) => {
        btn.addEventListener("click", () => {
            document.querySelectorAll(".tab-btn").forEach((b) => b.classList.remove("active"));
            btn.classList.add("active");
            ACTIVE_TAB = btn.getAttribute("data-tab");
            renderScreenerTab();
        });
    });

    function isValidDashboardPayload(p) {
        return Boolean(p && typeof p === "object" && p.scheme_c && p.cta && p.semivol);
    }

    function isPayloadNewer(cand, cur) {
        if (!isValidDashboardPayload(cand)) return false;
        if (!isValidDashboardPayload(cur)) return true;
        const normD = (v) => {
            const s = String(v || "").trim();
            return /^\d{4}-\d{2}-\d{2}$/.test(s) ? s : "";
        };
        const cUs = normD(cand.asof?.us), kUs = normD(cur.asof?.us);
        const cTw = normD(cand.asof?.tw), kTw = normD(cur.asof?.tw);
        if (kUs && cUs && cUs < kUs) return false;
        if (kTw && cTw && cTw < kTw) return false;
        if ((cUs && (!kUs || cUs > kUs)) || (cTw && (!kTw || cTw > kTw))) return true;
        if (cUs === kUs && cTw === kTw) {
            const cGen = String(cand.generated_at || "");
            const kGen = String(cur.generated_at || "");
            return Boolean(cGen && kGen && cGen > kGen);
        }
        return false;
    }

    async function syncFromRenderIfNewer() {
        if (IS_FLASK) return;
        const ctrl = typeof AbortController !== "undefined" ? new AbortController() : null;
        const timer = ctrl ? setTimeout(() => ctrl.abort(), 8000) : null;
        try {
            const r = await fetch(`${RENDER_API_BASE}/api/dashboard`, {
                cache: "no-store",
                signal: ctrl ? ctrl.signal : undefined,
            });
            if (!r.ok || r.status !== 200) return;
            const fresh = await r.json();
            if (isPayloadNewer(fresh, PAYLOAD)) {
                PAYLOAD = fresh;
                SYNCED_FROM_RENDER = true;
                renderAll();
            }
        } catch {
            // static fallback stays silently intact if Render is sleeping/unreachable
        } finally {
            if (timer) clearTimeout(timer);
        }
    }

    const refBtn = document.getElementById("refresh-btn");
    if (refBtn) {
        refBtn.addEventListener("click", async () => {
            refBtn.textContent = "更新中...";
            refBtn.disabled = true;
            let showWakeHint = false;
            try {
                if (IS_FLASK) {
                    const r = await fetch("/api/refresh", { method: "POST" });
                    const res = await r.json();
                    if (res.payload) {
                        PAYLOAD = res.payload;
                        renderAll();
                    }
                } else {
                    let cand = null;
                    try {
                        const r = await fetch(`${RENDER_API_BASE}/api/refresh`, { method: "POST", cache: "no-store" });
                        if (r.ok && r.status === 200) {
                            const res = await r.json();
                            if (isValidDashboardPayload(res?.payload)) cand = res.payload;
                        }
                    } catch {
                        // fallback to GET /api/dashboard
                    }
                    if (!cand) {
                        const r2 = await fetch(`${RENDER_API_BASE}/api/dashboard`, { cache: "no-store" });
                        if (r2.ok && r2.status === 200) {
                            const d2 = await r2.json();
                            if (isValidDashboardPayload(d2)) cand = d2;
                        }
                    }
                    if (cand) {
                        const sameDates = cand.asof?.us === PAYLOAD?.asof?.us && cand.asof?.tw === PAYLOAD?.asof?.tw;
                        if (!PAYLOAD || isPayloadNewer(cand, PAYLOAD) || sameDates) {
                            PAYLOAD = cand;
                            SYNCED_FROM_RENDER = true;
                            renderAll();
                        }
                    } else {
                        showWakeHint = true;
                    }
                }
            } catch {
                if (!IS_FLASK) showWakeHint = true;
            } finally {
                if (showWakeHint) {
                    refBtn.textContent = "Render喚醒中，請15秒後再按";
                    setTimeout(() => {
                        refBtn.textContent = "↻ 更新";
                        refBtn.disabled = false;
                    }, 2500);
                } else {
                    refBtn.textContent = "↻ 更新";
                    refBtn.disabled = false;
                }
            }
        });
    }

    bindCloudSyncModal();
    if (pairedFromHash) {
        setSyncModalStatus("ok", `手機配對成功！已綁定私人 Gist（ID：${gistCfg.gistId}），網址列金鑰已自動清除。`);
    }

    fetchPayload()
        .then((data) => {
            PAYLOAD = data;
            renderAll();
            startCloudAutoSync();
            if (IS_FLASK) {
                scheduleSyncPoll(data.generated_at);
            } else {
                syncFromRenderIfNewer();
            }
        })
        .catch((err) => {
            document.getElementById("loading-box").innerHTML = `<p style="color:var(--bear)">載入失敗：${escapeHtml(err.message)}</p>`;
        });
})();
