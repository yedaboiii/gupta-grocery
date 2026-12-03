<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Swaraj Grocery - Marg POS Counter</title>
    <script src="https://cdn.tailwindcss.com"></script>
    <style>
        body > div.bg-slate-900.text-white.p-4.shadow-xl.mb-5.rounded-2xl {
            width: 100%;
            max-width: 100%;
        }
    </style>
    <script>
        const POS_SCAN_BEEP_KEY = 'swaraj_pos_play_scan_beep';
        const POS_MUTE_KEY = 'swaraj_pos_mute_audio';
        const POS_HOLD_BILL_KEY = 'swaraj_pos_held_bill_draft';
        let activeStockFilter = 'all';

        function isPosMuted() {
            try {
                return localStorage.getItem(POS_MUTE_KEY) === '1';
            } catch (e) {
                return false;
            }
        }

        function togglePosMute() {
            try {
                const next = !isPosMuted();
                localStorage.setItem(POS_MUTE_KEY, next ? '1' : '0');
                updateMuteBtnUI();
                if (!next) playScanSuccessBeep();
            } catch (e) {}
        }

        function updateMuteBtnUI() {
            const btn = document.getElementById('pos-sound-toggle');
            if (!btn) return;
            if (isPosMuted()) {
                btn.innerText = '🔇 Sound OFF';
                btn.className = 'px-2.5 py-1 rounded-lg bg-slate-800 hover:bg-slate-700 text-slate-300 font-extrabold transition cursor-pointer';
            } else {
                btn.innerText = '🔊 Beep ON';
                btn.className = 'px-2.5 py-1 rounded-lg bg-emerald-700 hover:bg-emerald-600 text-white font-extrabold transition cursor-pointer';
            }
        }

        function playScanSuccessBeep() {
            if (isPosMuted()) return;
            try {
                const AudioCtx = window.AudioContext || window.webkitAudioContext;
                if (!AudioCtx) return;
                const ctx = new AudioCtx();
                if (ctx.state === 'suspended') ctx.resume();
                const now = ctx.currentTime;

                const notes = [
                    { freq: 1046.5, start: 0.0, dur: 0.075 },
                    { freq: 1567.98, start: 0.08, dur: 0.11 }
                ];

                notes.forEach(function (n) {
                    const osc = ctx.createOscillator();
                    const gain = ctx.createGain();
                    osc.type = 'triangle';
                    osc.frequency.setValueAtTime(n.freq, now + n.start);

                    gain.gain.setValueAtTime(0.001, now + n.start);
                    gain.gain.exponentialRampToValueAtTime(0.28, now + n.start + 0.015);
                    gain.gain.exponentialRampToValueAtTime(0.001, now + n.start + n.dur);

                    osc.connect(gain);
                    gain.connect(ctx.destination);
                    osc.start(now + n.start);
                    osc.stop(now + n.start + n.dur + 0.01);
                });
            } catch (e) {}
        }

        function playScanErrorBeep() {
            if (isPosMuted()) return;
            try {
                const AudioCtx = window.AudioContext || window.webkitAudioContext;
                if (!AudioCtx) return;
                const ctx = new AudioCtx();
                if (ctx.state === 'suspended') ctx.resume();
                const now = ctx.currentTime;

                const osc = ctx.createOscillator();
                const gain = ctx.createGain();
                osc.type = 'sawtooth';
                osc.frequency.setValueAtTime(240, now);
                osc.frequency.linearRampToValueAtTime(175, now + 0.22);

                gain.gain.setValueAtTime(0.001, now);
                gain.gain.exponentialRampToValueAtTime(0.2, now + 0.02);
                gain.gain.exponentialRampToValueAtTime(0.001, now + 0.23);

                osc.connect(gain);
                gain.connect(ctx.destination);
                osc.start(now);
                osc.stop(now + 0.24);
            } catch (e) {}
        }

        function markScanBeepForNextLoad() {
            try {
                sessionStorage.setItem(POS_SCAN_BEEP_KEY, '1');
            } catch (e) {}
        }

        function toggleCashInput(mode) {
            const box = document.getElementById('cash-tendered-box');
            const cashInput = document.getElementById('cash_tendered');
            const khataHint = document.getElementById('khata-phone-hint');
            if (!box || !cashInput) return;

            if (mode === 'Cash') {
                box.style.display = 'block';
                cashInput.required = false;
            } else {
                box.style.display = 'none';
                cashInput.required = false;
            }
            if (khataHint) {
                khataHint.classList.toggle('hidden', mode !== 'Credit');
            }
        }

        function roundHalfUpRupee(val) {
            return Math.floor(Math.max(0, Number(val || 0)) + 0.5000001);
        }

        function getRawPayable() {
            const grandTotal = parseFloat(document.getElementById('grand-total-val')?.getAttribute('data-total') || '0') || 0;
            const discAmt = parseFloat(document.getElementById('discount_input')?.value || '0') || 0;
            return Math.max(0, Number((grandTotal - discAmt).toFixed(2)));
        }

        function getNetPayable() {
            return roundHalfUpRupee(getRawPayable());
        }

        function updateRupeeDiscount() {
            const percentInput = document.getElementById('discount_percent_input');
            const subtotal = parseFloat(percentInput?.getAttribute('data-subtotal') || '0') || 0;
            const rupeeInput = document.getElementById('discount_input');
            const percent = parseFloat(percentInput?.value || '0') || 0;
            if (percent >= 0 && rupeeInput) {
                const rupeeVal = (subtotal * percent) / 100;
                rupeeInput.value = rupeeVal.toFixed(2);
            }
            updateLiveChange();
        }

        function syncPercentFromRupee() {
            const percentInput = document.getElementById('discount_percent_input');
            const rupeeInput = document.getElementById('discount_input');
            const subtotal = parseFloat(percentInput?.getAttribute('data-subtotal') || '0') || 0;
            const rupeeVal = parseFloat(rupeeInput?.value || '0') || 0;
            if (subtotal > 0 && rupeeVal >= 0 && percentInput) {
                percentInput.value = ((rupeeVal / subtotal) * 100).toFixed(2);
            }
            updateLiveChange();
        }

        function setQuickCash(amount, additive) {
            const cashInput = document.getElementById('cash_tendered');
            if (!cashInput) return;
            if (amount === 'exact') {
                cashInput.value = getNetPayable().toFixed(2);
            } else if (additive) {
                const cur = parseFloat(cashInput.value || '0') || 0;
                cashInput.value = (cur + Number(amount)).toFixed(2);
            } else {
                cashInput.value = Number(amount).toFixed(2);
            }
            updateLiveChange();
        }

        function updateLiveChange() {
            const discAmt = parseFloat(document.getElementById('discount_input')?.value || '0') || 0;
            const rawPayable = getRawPayable();
            const payable = getNetPayable();
            const roundOff = Number((payable - rawPayable).toFixed(2));

            const discBadge = document.getElementById('discount-savings-badge');
            if (discBadge) {
                discBadge.innerText = discAmt > 0 ? ('-₹' + discAmt.toFixed(2) + ' saved') : '₹0.00';
            }

            const roundOffEl = document.getElementById('roundoff-display');
            if (roundOffEl) {
                const sign = roundOff > 0 ? '+' : (roundOff < 0 ? '-' : '');
                roundOffEl.innerText = sign + '₹' + Math.abs(roundOff).toFixed(2);
            }

            const roundOffInput = document.getElementById('round_off_input');
            if (roundOffInput) roundOffInput.value = roundOff.toFixed(2);

            const roundedTotalInput = document.getElementById('rounded_total_input');
            if (roundedTotalInput) roundedTotalInput.value = payable.toFixed(2);

            const netPayEl = document.getElementById('net-payable-display');
            if (netPayEl) {
                netPayEl.innerText = '₹' + payable.toFixed(2);
            }

            const cashAmt = parseFloat(document.getElementById('cash_tendered')?.value || '0') || 0;
            const changeEl = document.getElementById('change-display');
            const changeLabel = document.getElementById('change-label');
            const changeBox = document.getElementById('change-box');
            if (!changeEl) return;

            if (cashAmt > 0 && cashAmt < payable) {
                const due = payable - cashAmt;
                if (changeLabel) changeLabel.innerText = 'SHORTFALL:';
                changeEl.innerText = '-₹' + due.toFixed(2);
                if (changeBox) changeBox.className = 'w-1/2 bg-rose-50 p-2 rounded-xl border border-rose-300 text-center';
                changeEl.className = 'text-sm font-black font-mono tabular-nums text-rose-700';
            } else {
                const changeVal = cashAmt > 0 ? Math.max(0, cashAmt - payable) : 0;
                if (changeLabel) changeLabel.innerText = 'CHANGE RETURN:';
                changeEl.innerText = '₹' + changeVal.toFixed(2);
                if (changeBox) changeBox.className = 'w-1/2 bg-emerald-50 p-2 rounded-xl border border-emerald-300 text-center';
                changeEl.className = 'text-sm font-black font-mono tabular-nums text-emerald-800';
            }
        }

        function setStockFilter(filterType) {
            activeStockFilter = filterType;
            ['all', 'in', 'low', 'out'].forEach(function (key) {
                const btn = document.getElementById('filter-chip-' + key);
                if (!btn) return;
                if (key === filterType) {
                    btn.className = 'px-3 py-1 rounded-xl text-[11px] font-extrabold bg-slate-900 text-white shadow-xs transition cursor-pointer';
                } else {
                    btn.className = 'px-3 py-1 rounded-xl text-[11px] font-bold bg-slate-100 hover:bg-slate-200 text-slate-700 transition cursor-pointer';
                }
            });
            const scanInput = document.getElementById('barcode_scan');
            if (window.filterPosCatalog) {
                window.filterPosCatalog(scanInput ? scanInput.value : '');
            }
        }

        function sortPosCatalog(mode) {
            const grid = document.getElementById('pos-catalog-grid');
            if (!grid) return;
            const cards = Array.from(grid.querySelectorAll('.pos-product-card'));
            cards.sort(function (a, b) {
                const idxA = parseInt(a.getAttribute('data-index') || '0', 10);
                const idxB = parseInt(b.getAttribute('data-index') || '0', 10);
                const nameA = (a.getAttribute('data-name') || '').toLowerCase();
                const nameB = (b.getAttribute('data-name') || '').toLowerCase();
                const priceA = parseFloat(a.getAttribute('data-price') || '0') || 0;
                const priceB = parseFloat(b.getAttribute('data-price') || '0') || 0;
                const stockA = parseFloat(a.getAttribute('data-stock') || '0') || 0;
                const stockB = parseFloat(b.getAttribute('data-stock') || '0') || 0;

                if (mode === 'price_asc') return priceA - priceB;
                if (mode === 'price_desc') return priceB - priceA;
                if (mode === 'stock_desc') return stockB - stockA;
                if (mode === 'name_asc') return nameA.localeCompare(nameB);
                return idxA - idxB;
            });
            cards.forEach(function (c) { grid.appendChild(c); });
        }

        function filterActiveBillItems(query) {
            const q = (query || '').toLowerCase().trim();
            const rows = document.querySelectorAll('.pos-bill-item');
            rows.forEach(function (r) {
                const name = (r.getAttribute('data-item-name') || '').toLowerCase();
                r.style.display = (!q || name.includes(q)) ? '' : 'none';
            });
        }

        function holdCurrentCustomerNote() {
            const form = document.getElementById('pos-checkout-form');
            if (!form) return;
            const payload = {
                customer_name: form.querySelector('input[name="customer_name"]')?.value || 'Walking Customer',
                customer_phone: form.querySelector('input[name="customer_phone"]')?.value || '',
                discount_percent: form.querySelector('input[name="discount_percent"]')?.value || '0.00',
                discount: form.querySelector('input[name="discount"]')?.value || '0.00',
                payment_mode: form.querySelector('select[name="payment_mode"]')?.value || 'Cash',
                cash_tendered: form.querySelector('input[name="cash_tendered"]')?.value || '',
                saved_at: new Date().toLocaleTimeString('en-IN', { hour: '2-digit', minute: '2-digit' })
            };
            try {
                localStorage.setItem(POS_HOLD_BILL_KEY, JSON.stringify(payload));
                updateHoldDraftButton();
            } catch (e) {}
        }

        function restoreHeldCustomerNote() {
            try {
                const raw = localStorage.getItem(POS_HOLD_BILL_KEY);
                if (!raw) return;
                const payload = JSON.parse(raw);
                const form = document.getElementById('pos-checkout-form');
                if (!form || !payload) return;
                if (payload.customer_name) form.querySelector('input[name="customer_name"]').value = payload.customer_name;
                if (payload.customer_phone !== undefined) form.querySelector('input[name="customer_phone"]').value = payload.customer_phone;
                if (payload.discount_percent) form.querySelector('input[name="discount_percent"]').value = payload.discount_percent;
                if (payload.discount) form.querySelector('input[name="discount"]').value = payload.discount;
                if (payload.payment_mode) {
                    const sel = form.querySelector('select[name="payment_mode"]');
                    sel.value = payload.payment_mode;
                    toggleCashInput(payload.payment_mode);
                }
                if (payload.cash_tendered !== undefined) form.querySelector('input[name="cash_tendered"]').value = payload.cash_tendered;
                updateLiveChange();
            } catch (e) {}
        }

        function clearHeldCustomerNote() {
            try {
                localStorage.removeItem(POS_HOLD_BILL_KEY);
                updateHoldDraftButton();
            } catch (e) {}
        }

        function updateHoldDraftButton() {
            const btnRestore = document.getElementById('btn-restore-draft');
            const btnClear = document.getElementById('btn-clear-draft');
            if (!btnRestore) return;
            try {
                const raw = localStorage.getItem(POS_HOLD_BILL_KEY);
                if (!raw) {
                    btnRestore.classList.add('hidden');
                    if (btnClear) btnClear.classList.add('hidden');
                    return;
                }
                const parsed = JSON.parse(raw);
                btnRestore.innerText = '↩ Restore (' + (parsed.customer_name || 'Draft') + ' @ ' + (parsed.saved_at || '') + ')';
                btnRestore.classList.remove('hidden');
                if (btnClear) btnClear.classList.remove('hidden');
            } catch (e) {}
        }

        function startPosClock() {
            const clockEl = document.getElementById('pos-live-clock');
            if (!clockEl) return;
            function tick() {
                const now = new Date();
                clockEl.innerText = now.toLocaleTimeString('en-IN', {
                    hour: '2-digit',
                    minute: '2-digit',
                    second: '2-digit',
                    hour12: true
                });
            }
            tick();
            setInterval(tick, 1000);
        }

        window.addEventListener('DOMContentLoaded', function () {
            updateMuteBtnUI();
            startPosClock();
            updateLiveChange();
            updateHoldDraftButton();

            const hasErrorFlash = Boolean(document.getElementById('pos-flash-container'));
            try {
                if (sessionStorage.getItem(POS_SCAN_BEEP_KEY) === '1') {
                    sessionStorage.removeItem(POS_SCAN_BEEP_KEY);
                    if (hasErrorFlash) {
                        playScanErrorBeep();
                    } else {
                        playScanSuccessBeep();
                    }
                } else if (hasErrorFlash) {
                    playScanErrorBeep();
                }
            } catch (e) {}

            const scanInput = document.getElementById('barcode_scan');
            const scanForm = document.getElementById('pos-scan-form');
            const clearBtn = document.getElementById('clear-pos-search');
            const cashInput = document.getElementById('cash_tendered');
            const discInput = document.getElementById('discount_input');

            if (cashInput) cashInput.addEventListener('input', updateLiveChange);
            if (discInput) discInput.addEventListener('input', syncPercentFromRupee);

            document.querySelectorAll('.pos-product-card').forEach(function (cardForm) {
                cardForm.addEventListener('submit', function () {
                    markScanBeepForNextLoad();
                });
            });

            document.addEventListener('keydown', function (e) {
                const tag = (document.activeElement?.tagName || '').toLowerCase();
                if (e.key === 'F2' || (e.key === '/' && tag !== 'input' && tag !== 'textarea' && tag !== 'select')) {
                    e.preventDefault();
                    if (scanInput) {
                        scanInput.focus();
                        scanInput.select();
                    }
                } else if (e.key === 'F8') {
                    e.preventDefault();
                    const modeSel = document.querySelector('select[name="payment_mode"]');
                    if (modeSel) {
                        modeSel.value = 'Cash';
                        toggleCashInput('Cash');
                    }
                    if (cashInput) {
                        cashInput.focus();
                        cashInput.select();
                    }
                } else if (e.key === 'F9') {
                    e.preventDefault();
                    document.getElementById('pos-checkout-form')?.requestSubmit();
                }
            });

            if (scanInput && scanForm) {
                scanInput.focus();

                scanForm.addEventListener('submit', function () {
                    markScanBeepForNextLoad();
                });

                let lastKeyTime = 0;
                let rapidCharCount = 0;
                let autoSubmitTimer = null;

                window.filterPosCatalog = function (rawVal) {
                    const q = (rawVal || '').toLowerCase().trim();
                    if (clearBtn) {
                        clearBtn.classList.toggle('hidden', q.length === 0);
                    }

                    const cards = document.querySelectorAll('.pos-product-card');
                    let shown = 0;
                    cards.forEach(function (card) {
                        const name = (card.getAttribute('data-name') || '').toLowerCase();
                        const code = (card.getAttribute('data-code') || '').toLowerCase();
                        const barcode = (card.getAttribute('data-barcode') || '').toLowerCase();
                        const stock = parseFloat(card.getAttribute('data-stock') || '0') || 0;

                        const textMatches = !q || name.includes(q) || code.includes(q) || barcode.includes(q);
                        let stockMatches = true;
                        if (activeStockFilter === 'in') stockMatches = stock > 0;
                        else if (activeStockFilter === 'low') stockMatches = stock > 0 && stock <= 5;
                        else if (activeStockFilter === 'out') stockMatches = stock <= 0;

                        const visible = textMatches && stockMatches;
                        card.style.display = visible ? '' : 'none';
                        if (visible) shown++;
                    });

                    const countBadge = document.getElementById('pos-visible-count');
                    if (countBadge) {
                        countBadge.innerText = shown + ' / ' + cards.length + ' items';
                    }

                    const emptyMsg = document.getElementById('pos-no-match');
                    if (emptyMsg) {
                        emptyMsg.classList.toggle('hidden', shown > 0);
                    }
                };

                window.clearPosSearch = function () {
                    if (autoSubmitTimer) clearTimeout(autoSubmitTimer);
                    scanInput.value = '';
                    window.filterPosCatalog('');
                    scanInput.focus();
                };

                scanInput.addEventListener('keydown', function (e) {
                    if (e.key === 'Escape') {
                        window.clearPosSearch();
                        return;
                    }
                    if (e.key === 'Enter') {
                        e.preventDefault();
                        if (autoSubmitTimer) clearTimeout(autoSubmitTimer);
                        if (scanInput.value.trim()) {
                            markScanBeepForNextLoad();
                            scanForm.submit();
                        }
                        return;
                    }

                    const now = performance.now();
                    const gap = lastKeyTime ? (now - lastKeyTime) : 999;
                    lastKeyTime = now;

                    if (e.key.length === 1) {
                        if (gap < 50) {
                            rapidCharCount += 1;
                        } else {
                            rapidCharCount = 0;
                        }
                    }

                    if (autoSubmitTimer) clearTimeout(autoSubmitTimer);
                    const trimmed = scanInput.value.trim();
                    if (rapidCharCount >= 3 && trimmed.length >= 3) {
                        autoSubmitTimer = setTimeout(function () {
                            if (scanInput.value.trim().length >= 3) {
                                markScanBeepForNextLoad();
                                scanForm.submit();
                            }
                        }, 80);
                    }
                });

                window.filterPosCatalog(scanInput.value || '');
            }
        });
    </script>
</head>
<body class="bg-slate-100 font-sans p-3 md:p-5 text-slate-900">
    <!-- Admin Navigation Header -->
    <div class="w-full bg-slate-900 text-white p-4 shadow-xl mb-5 rounded-2xl border border-slate-800">
        <div class="flex flex-col md:flex-row justify-between items-center pb-3 mb-3 border-b border-slate-800 gap-2">
            <div class="flex flex-wrap items-center gap-2.5">
                <span class="text-lg md:text-xl font-extrabold tracking-wide text-emerald-400">🛡️ SWARAJ GROCERY ADMIN ERP</span>
                <span class="text-xs bg-emerald-600 text-white px-2.5 py-1 rounded-full font-extrabold shadow-sm">Katol Store</span>
                <span id="pos-live-clock" class="text-xs font-mono font-extrabold bg-slate-800 text-amber-300 border border-slate-700 px-2.5 py-1 rounded-lg tabular-nums">--:--:--</span>
            </div>
            <div class="flex items-center space-x-2.5 text-xs font-mono">
                <button type="button" id="pos-sound-toggle" onclick="togglePosMute()" class="px-2.5 py-1 rounded-lg bg-emerald-700 hover:bg-emerald-600 text-white font-extrabold transition cursor-pointer">
                    🔊 Beep ON
                </button>
                <span class="text-green-400 font-extrabold hidden sm:inline">● Secure Admin Mode</span>
                <a href="/admin_logout" class="bg-rose-600 hover:bg-rose-700 text-white px-3 py-1 rounded-lg font-extrabold transition">🔒 Logout</a>
            </div>
        </div>
        <div class="flex flex-wrap gap-1.5 justify-center md:justify-start text-xs font-bold">
            <a href="/pos" class="px-3 py-1.5 rounded-lg bg-green-600 text-white font-extrabold transition shadow-sm">🛍️ POS Counter</a>
            <a href="/online_orders" class="px-3 py-1.5 rounded-lg bg-amber-600 hover:bg-amber-700 text-white font-extrabold transition shadow-sm flex items-center gap-1">
                🔔 Orders <span id="order-badge" class="bg-rose-600 text-white text-[10px] px-1.5 py-0.5 rounded-full font-extrabold hidden">0</span>
            </a>
            <a href="/categories" class="px-3 py-1.5 rounded-lg bg-slate-800 hover:bg-teal-600 text-slate-200 hover:text-white transition shadow-sm">🏷️ Categories</a>
            <a href="/offers" class="px-3 py-1.5 rounded-lg bg-slate-800 hover:bg-amber-600 text-slate-200 hover:text-white transition shadow-sm">🎁 Offers</a>
            <a href="/item_master" class="px-3 py-1.5 rounded-lg bg-slate-800 hover:bg-emerald-600 text-slate-200 hover:text-white transition shadow-sm">🗂️ Item Master</a>
            <a href="/inventory" class="px-3 py-1.5 rounded-lg bg-slate-800 hover:bg-blue-600 text-slate-200 hover:text-white transition shadow-sm">📦 Inventory</a>
            <a href="/product_images" class="px-3 py-1.5 rounded-lg bg-slate-800 hover:bg-pink-600 text-slate-200 hover:text-white transition shadow-sm">🖼️ Online Images</a>
            <a href="/low_stock" class="px-3 py-1.5 rounded-lg bg-slate-800 hover:bg-red-600 text-slate-200 hover:text-white transition shadow-sm flex items-center gap-1">
                ⚠️ Low Stock <span id="low-stock-badge" class="bg-red-600 text-white text-[10px] px-1.5 py-0.5 rounded-full font-extrabold hidden">0</span>
            </a>
            <a href="/batches" class="px-3 py-1.5 rounded-lg bg-slate-800 hover:bg-orange-600 text-slate-200 hover:text-white transition shadow-sm flex items-center gap-1">
                ⏳ Batches <span id="expiring-batches-badge" class="bg-orange-600 text-white text-[10px] px-1.5 py-0.5 rounded-full font-extrabold hidden">0</span>
            </a>
            <a href="/purchase" class="px-3 py-1.5 rounded-lg bg-slate-800 hover:bg-indigo-600 text-slate-200 hover:text-white transition shadow-sm">📥 Purchases</a>
            <a href="/khata" class="px-3 py-1.5 rounded-lg bg-slate-800 hover:bg-amber-600 text-slate-200 hover:text-white transition shadow-sm">📒 Khata Dues</a>
            <a href="/khata_limits" class="px-3 py-1.5 rounded-lg bg-slate-800 hover:bg-yellow-600 text-slate-200 hover:text-white transition shadow-sm">🛡️ Credit Limits</a>
            <a href="/daybook" class="px-3 py-1.5 rounded-lg bg-slate-800 hover:bg-purple-600 text-slate-200 hover:text-white transition shadow-sm">📊 Day Book</a>
            <a href="/profit_loss" class="px-3 py-1.5 rounded-lg bg-slate-800 hover:bg-yellow-700 text-slate-200 hover:text-white transition shadow-sm">📈 P&amp;L</a>
            <a href="/gst_report" class="px-3 py-1.5 rounded-lg bg-slate-800 hover:bg-teal-600 text-slate-200 hover:text-white transition shadow-sm">📑 GST Report</a>
            <a href="/gstr_export" class="px-3 py-1.5 rounded-lg bg-slate-800 hover:bg-cyan-600 text-slate-200 hover:text-white transition shadow-sm">📥 GSTR JSON</a>
            <a href="/expenses" class="px-3 py-1.5 rounded-lg bg-slate-800 hover:bg-rose-600 text-slate-200 hover:text-white transition shadow-sm">💸 Expenses</a>
            <a href="/settings" class="px-3 py-1.5 rounded-lg bg-slate-800 hover:bg-slate-700 text-slate-200 hover:text-white transition shadow-sm">⚙️ Bill Settings</a>
        </div>
    </div>

    <!-- Background Polling Script for Orders, Low Stock & Expiring Batches -->
    <script>
        function playBeep() {
            if (isPosMuted()) return;
            try {
                const ctx = new (window.AudioContext || window.webkitAudioContext)();
                const osc = ctx.createOscillator();
                const gain = ctx.createGain();
                osc.type = 'sine';
                osc.frequency.setValueAtTime(880, ctx.currentTime);
                gain.gain.setValueAtTime(0.2, ctx.currentTime);
                osc.connect(gain);
                gain.connect(ctx.destination);
                osc.start();
                osc.stop(ctx.currentTime + 0.2);
            } catch(e) {}
        }

        let lastOrderCount = localStorage.getItem('swaraj_last_order_count') !== null ? parseInt(localStorage.getItem('swaraj_last_order_count')) : null;

        function pollOrders() {
            fetch('/api/unread_orders_count')
                .then(res => res.json())
                .then(data => {
                    const badge = document.getElementById('order-badge');
                    if (!badge) return;
                    if (lastOrderCount === null) {
                        lastOrderCount = data.count;
                        localStorage.setItem('swaraj_last_order_count', data.count);
                    } else if (data.count > lastOrderCount) {
                        playBeep();
                        lastOrderCount = data.count;
                        localStorage.setItem('swaraj_last_order_count', data.count);
                    }
                    if (data.count > 0) {
                        badge.innerText = data.count;
                        badge.classList.remove('hidden');
                    } else {
                        badge.classList.add('hidden');
                    }
                }).catch(err => {});
        }

        function pollLowStock() {
            fetch('/api/low_stock_count')
                .then(res => res.json())
                .then(data => {
                    const badge = document.getElementById('low-stock-badge');
                    if (!badge) return;
                    const cnt = parseInt(data.count || 0, 10);
                    if (cnt > 0) {
                        badge.innerText = cnt;
                        badge.classList.remove('hidden');
                    } else {
                        badge.classList.add('hidden');
                    }
                }).catch(err => {});
        }

        function pollExpiringBatches() {
            fetch('/api/expiring_batches_count')
                .then(res => res.json())
                .then(data => {
                    const badge = document.getElementById('expiring-batches-badge');
                    if (!badge) return;
                    const cnt = parseInt(data.count || 0, 10);
                    if (cnt > 0) {
                        badge.innerText = cnt;
                        badge.classList.remove('hidden');
                    } else {
                        badge.classList.add('hidden');
                    }
                }).catch(err => {});
        }

        setInterval(pollOrders, 10000);
        setInterval(pollLowStock, 10000);
        setInterval(pollExpiringBatches, 10000);
        pollOrders();
        pollLowStock();
        pollExpiringBatches();
    </script>

    {% with messages = get_flashed_messages() %}
    {% if messages %}
    <div id="pos-flash-container" class="w-full mb-4 space-y-2">
        {% for msg in messages %}
        <div class="bg-amber-600 text-white px-4 py-2.5 rounded-2xl text-xs font-extrabold shadow-md flex justify-between items-center">
            <span>⚠️ {{ msg }}</span>
            <button type="button" onclick="this.parentElement.remove()" class="font-black">✕</button>
        </div>
        {% endfor %}
    </div>
    {% endif %}
    {% endwith %}

    {% set total_qty_ns = namespace(val=0) %}
    {% set low_cnt_ns = namespace(val=0) %}
    {% set out_cnt_ns = namespace(val=0) %}
    {% for it in (cart or []) %}
        {% set total_qty_ns.val = total_qty_ns.val + ((it.qty or 0)|int) %}
    {% endfor %}
    {% for pr in (products or []) %}
        {% set pr_stk = (pr.stock if pr is mapping else pr[4]) or 0 %}
        {% if (pr_stk|float) <= 0 %}
            {% set out_cnt_ns.val = out_cnt_ns.val + 1 %}
        {% elif (pr_stk|float) <= 5 %}
            {% set low_cnt_ns.val = low_cnt_ns.val + 1 %}
        {% endif %}
    {% endfor %}

    <!-- Full-Width POS Terminal Split -->
    <div class="w-full grid grid-cols-1 lg:grid-cols-12 gap-5 items-stretch">
        <!-- Left 8 Cols: Product Catalog & Barcode Scanner -->
        <div class="lg:col-span-8 bg-white p-4 md:p-5 rounded-2xl shadow-md border border-slate-200 flex flex-col justify-between space-y-4">
            <div class="space-y-3">
                <!-- Catalog Title + Mini Telemetry Strip -->
                <div class="flex flex-col xl:flex-row xl:items-center xl:justify-between gap-2.5 border-b border-slate-200 pb-3">
                    <div>
                        <h1 class="text-lg md:text-xl font-extrabold text-slate-900 tracking-tight">🏷️ Store Product Catalog &amp; Quick Scanner</h1>
                        <p class="text-[11px] text-slate-500 font-semibold">
                            Shortcuts: <kbd class="px-1.5 py-0.5 bg-slate-100 border border-slate-300 rounded font-mono text-[10px]">F2</kbd> Scan • <kbd class="px-1.5 py-0.5 bg-slate-100 border border-slate-300 rounded font-mono text-[10px]">F8</kbd> Cash • <kbd class="px-1.5 py-0.5 bg-slate-100 border border-slate-300 rounded font-mono text-[10px]">F9</kbd> Finalize Bill
                        </p>
                    </div>
                    <div class="flex flex-wrap items-center gap-1.5 text-[11px] font-mono font-extrabold tabular-nums">
                        <span class="px-2.5 py-1 rounded-xl bg-slate-100 border border-slate-200 text-slate-800">
                            SKU: {{ (products or [])|length }}
                        </span>
                        <span class="px-2.5 py-1 rounded-xl bg-amber-50 border border-amber-200 text-amber-900">
                            Low: {{ low_cnt_ns.val }}
                        </span>
                        <span class="px-2.5 py-1 rounded-xl bg-rose-50 border border-rose-200 text-rose-800">
                            Out: {{ out_cnt_ns.val }}
                        </span>
                        <span id="pos-visible-count" class="px-2.5 py-1 rounded-xl bg-emerald-50 border border-emerald-200 text-emerald-900">
                            {{ (products or [])|length }} shown
                        </span>
                    </div>
                </div>

                <!-- Scanner / Search Bar -->
                <form id="pos-scan-form" action="/add_to_cart" method="POST" class="bg-emerald-50/90 p-3 rounded-2xl border border-emerald-300 flex flex-col sm:flex-row gap-2 items-stretch sm:items-center">
                    <span class="text-xs font-black text-emerald-900 shrink-0">📸 Scan / Search:</span>
                    <div class="relative flex-1">
                        <input type="text"
                               id="barcode_scan"
                               name="barcode_scan"
                               autocomplete="off"
                               placeholder="Scan barcode OR search by Name / SKU Code (e.g. SG-0001)..."
                               oninput="filterPosCatalog(this.value)"
                               autofocus
                               class="w-full p-2.5 pr-8 border border-emerald-400 rounded-xl text-xs bg-white font-bold text-slate-900 outline-none focus:ring-2 focus:ring-emerald-500/30 focus:border-emerald-700">
                        <button type="button"
                                id="clear-pos-search"
                                onclick="clearPosSearch()"
                                title="Clear (Esc)"
                                class="hidden absolute inset-y-0 right-0 pr-3 text-slate-400 hover:text-slate-800 font-black text-xs cursor-pointer">✕</button>
                    </div>
                    <button type="submit" class="bg-emerald-700 hover:bg-emerald-800 text-white px-4 py-2.5 rounded-xl text-xs font-extrabold shadow-xs shrink-0 transition cursor-pointer">
                        ➕ Scan / Add
                    </button>
                </form>

                <!-- Quick Stock Filter Chips + Sort Dropdown -->
                <div class="flex flex-wrap items-center justify-between gap-2">
                    <div class="flex flex-wrap items-center gap-1.5">
                        <button type="button" id="filter-chip-all" onclick="setStockFilter('all')" class="px-3 py-1 rounded-xl text-[11px] font-extrabold bg-slate-900 text-white shadow-xs transition cursor-pointer">
                            All Products
                        </button>
                        <button type="button" id="filter-chip-in" onclick="setStockFilter('in')" class="px-3 py-1 rounded-xl text-[11px] font-bold bg-slate-100 hover:bg-slate-200 text-slate-700 transition cursor-pointer">
                            ✅ In Stock
                        </button>
                        <button type="button" id="filter-chip-low" onclick="setStockFilter('low')" class="px-3 py-1 rounded-xl text-[11px] font-bold bg-slate-100 hover:bg-slate-200 text-slate-700 transition cursor-pointer">
                            ⚠️ Low Stock (≤5)
                        </button>
                        <button type="button" id="filter-chip-out" onclick="setStockFilter('out')" class="px-3 py-1 rounded-xl text-[11px] font-bold bg-slate-100 hover:bg-slate-200 text-slate-700 transition cursor-pointer">
                            🚫 Out of Stock
                        </button>
                    </div>

                    <div class="flex items-center gap-1.5 text-[11px]">
                        <label for="pos-sort-select" class="font-extrabold text-slate-600">Sort:</label>
                        <select id="pos-sort-select" onchange="sortPosCatalog(this.value)" class="px-2.5 py-1 rounded-xl bg-slate-100 border border-slate-300 font-bold text-slate-800 outline-none focus:border-emerald-600 cursor-pointer">
                            <option value="default">Default Catalog</option>
                            <option value="name_asc">Name (A → Z)</option>
                            <option value="price_asc">Price (Low → High)</option>
                            <option value="price_desc">Price (High → Low)</option>
                            <option value="stock_desc">Stock (High → Low)</option>
                        </select>
                    </div>
                </div>

                <!-- Responsive Product Grid -->
                <div id="pos-catalog-grid" class="grid grid-cols-2 sm:grid-cols-3 xl:grid-cols-4 2xl:grid-cols-5 gap-3 overflow-y-auto max-h-[60vh] pr-1">
                    {% for p in products %}
                    {% set p_id = p.id if p is mapping else p[0] %}
                    {% set p_barcode = (p.barcode if p is mapping else p[1]) or '' %}
                    {% set p_name = (p.name if p is mapping else p[2]) or '' %}
                    {% set p_price = (p.price if p is mapping else p[3]) or 0 %}
                    {% set p_stock = (p.stock if p is mapping else p[4]) or 0 %}
                    {% set p_code = (p.sku_code if (p is mapping and p.get('sku_code')) else ('SG-%04d'|format(p_id|int))) %}
                    {% set is_out = (p_stock|float) <= 0 %}
                    {% set is_low = (p_stock|float) > 0 and (p_stock|float) <= 5 %}
                    <form action="/add_to_cart"
                          method="POST"
                          data-index="{{ loop.index0 }}"
                          data-name="{{ p_name | e }}"
                          data-code="{{ p_code | e }}"
                          data-barcode="{{ p_barcode | e }}"
                          data-price="{{ p_price }}"
                          data-stock="{{ p_stock }}"
                          class="pos-product-card bg-slate-50/90 hover:bg-white p-3 rounded-2xl border {% if is_out %}border-rose-200 opacity-75{% elif is_low %}border-amber-300{% else %}border-slate-200 hover:border-emerald-400{% endif %} shadow-2xs hover:shadow transition flex flex-col justify-between">
                        <input type="hidden" name="product_id" value="{{ p_id }}">
                        <div>
                            <div class="flex items-center justify-between gap-1 mb-1">
                                <span class="text-[10px] font-mono font-extrabold text-slate-700 bg-slate-200/80 px-1.5 py-0.5 rounded">{{ p_code }}</span>
                                <span class="text-[10px] font-mono font-extrabold px-1.5 py-0.5 rounded {% if is_out %}bg-rose-100 text-rose-800{% elif is_low %}bg-amber-100 text-amber-900{% else %}bg-emerald-100 text-emerald-800{% endif %} tabular-nums">
                                    Stock: {{ p_stock }}
                                </span>
                            </div>
                            <h3 class="font-extrabold text-xs md:text-sm text-slate-950 leading-snug line-clamp-2">{{ p_name }}</h3>
                            {% if p_barcode %}
                            <p class="text-[10px] font-mono text-slate-400 truncate mt-0.5">{{ p_barcode }}</p>
                            {% endif %}
                            <p class="text-emerald-700 font-black font-mono tabular-nums text-base mt-1.5">₹{{ "%.2f"|format(p_price|float) }}</p>
                        </div>
                        <button type="submit" class="mt-2.5 w-full {% if is_out %}bg-slate-600 hover:bg-slate-700{% else %}bg-emerald-600 hover:bg-emerald-700{% endif %} text-white py-1.5 rounded-xl text-xs font-extrabold transition cursor-pointer">
                            + Add to Bill
                        </button>
                    </form>
                    {% endfor %}
                </div>
                <p id="pos-no-match" class="hidden text-center text-xs text-slate-500 py-8 font-bold">No matching product found. Press Enter or click Scan / Add to search directly.</p>
            </div>
        </div>

        <!-- Right 4 Cols: Active Bill & Checkout Terminal -->
        <div class="lg:col-span-4 bg-white p-4 md:p-5 rounded-2xl shadow-md border border-slate-200 flex flex-col justify-between space-y-3">
            <div class="space-y-2.5">
                <div class="flex flex-wrap items-center justify-between gap-2 border-b border-slate-200 pb-2.5">
                    <h2 class="text-lg font-extrabold text-slate-900 tracking-tight">🧾 Active Bill &amp; Schemes</h2>
                    <div class="flex items-center gap-1.5">
                        <button type="button" onclick="holdCurrentCustomerNote()" title="Save current customer/discount draft" class="px-2 py-1 rounded-lg bg-amber-50 hover:bg-amber-100 text-amber-900 border border-amber-300 text-[10px] font-extrabold transition cursor-pointer">
                            📌 Hold Note
                        </button>
                        <button type="button" id="btn-restore-draft" onclick="restoreHeldCustomerNote()" class="hidden px-2 py-1 rounded-lg bg-indigo-50 hover:bg-indigo-100 text-indigo-900 border border-indigo-300 text-[10px] font-extrabold transition cursor-pointer"></button>
                        <button type="button" id="btn-clear-draft" onclick="clearHeldCustomerNote()" title="Clear held draft" class="hidden px-1.5 py-1 rounded-lg bg-slate-100 hover:bg-rose-100 text-slate-600 hover:text-rose-700 text-[10px] font-black transition cursor-pointer">✕</button>
                        <span class="px-2.5 py-1 rounded-xl bg-emerald-50 border border-emerald-200 text-emerald-900 font-mono text-xs font-extrabold tabular-nums">
                            {{ (cart or [])|length }} Lines • {{ total_qty_ns.val }} Qty
                        </span>
                    </div>
                </div>

                {% if (cart or [])|length > 2 %}
                <div>
                    <input type="text"
                           placeholder="Filter items in current bill..."
                           oninput="filterActiveBillItems(this.value)"
                           class="w-full px-3 py-1.5 bg-slate-50 border border-slate-200 rounded-xl text-[11px] font-bold text-slate-800 outline-none focus:border-emerald-500">
                </div>
                {% endif %}

                <!-- Cart Line Items -->
                <div class="overflow-y-auto max-h-[26vh] space-y-2 pr-1">
                    {% set paid_idx = namespace(val=0) %}
                    {% for item in cart %}
                    {% set is_free = item.is_free_offer or (item.price|float == 0) %}
                    <div data-item-name="{{ (item.name or '') | e }}" class="pos-bill-item flex justify-between items-center gap-2 {% if is_free %}bg-emerald-50 border-emerald-300{% else %}bg-slate-50 border-slate-200{% endif %} p-2.5 rounded-xl border text-xs">
                        <div class="min-w-0 flex-1">
                            <h4 class="font-extrabold text-slate-900 truncate">{{ item.name }}</h4>
                            <p class="text-[11px] font-mono font-bold text-slate-600 tabular-nums mt-0.5">
                                {% if is_free %}
                                <span class="text-emerald-700 font-black">FREE OFFER (₹0.00) × {{ item.qty }}</span>
                                {% else %}
                                ₹{{ "%.2f"|format(item.price|float) }} × {{ item.qty }} • GST {{ item.gst }}%
                                {% endif %}
                            </p>
                        </div>
                        {% if not is_free %}
                        <div class="flex items-center space-x-1.5 shrink-0">
                            <a href="/update_cart/{{ paid_idx.val }}/decrease" class="w-6 h-6 flex items-center justify-center bg-slate-200 hover:bg-slate-300 text-slate-900 rounded-lg font-black transition">-</a>
                            <span class="font-mono font-black text-slate-950 px-1 tabular-nums">{{ item.qty }}</span>
                            <a href="/update_cart/{{ paid_idx.val }}/increase" class="w-6 h-6 flex items-center justify-center bg-slate-200 hover:bg-slate-300 text-slate-900 rounded-lg font-black transition">+</a>
                            <a href="/update_cart/{{ paid_idx.val }}/remove" title="Remove item" class="text-rose-600 hover:text-rose-800 font-black ml-1">🗑️</a>
                        </div>
                        {% set paid_idx.val = paid_idx.val + 1 %}
                        {% else %}
                        <span class="bg-emerald-700 text-white text-[10px] font-black px-2.5 py-0.5 rounded-full shrink-0">FREE × {{ item.qty }}</span>
                        {% endif %}
                    </div>
                    {% else %}
                    <div class="text-slate-400 text-center py-8 text-xs font-bold bg-slate-50 rounded-2xl border border-dashed border-slate-200">
                        Bill is empty. Select products or scan a barcode.
                    </div>
                    {% endfor %}
                </div>
            </div>

            <!-- Totals & Checkout Form -->
            <div class="border-t border-slate-200 pt-3 space-y-2.5">
                {% set init_rounded = (rounded_total if rounded_total is defined else ((grand_total or 0)|float)) %}
                {% set init_roundoff = (round_off if round_off is defined else 0.0) %}
                <div class="bg-slate-50 p-3 rounded-2xl border border-slate-200 space-y-1 text-xs font-mono tabular-nums">
                    <div class="flex justify-between text-slate-700 font-bold">
                        <span class="font-sans">Subtotal:</span>
                        <span>₹{{ "%.2f"|format((subtotal or 0)|float) }}</span>
                    </div>
                    <div class="flex justify-between text-slate-600 font-semibold">
                        <span class="font-sans">CGST (Central Tax):</span>
                        <span>₹{{ "%.2f"|format((cgst_total or 0)|float) }}</span>
                    </div>
                    <div class="flex justify-between text-slate-600 font-semibold">
                        <span class="font-sans">SGST (State Tax):</span>
                        <span>₹{{ "%.2f"|format((sgst_total or 0)|float) }}</span>
                    </div>
                    <div class="flex justify-between text-sm font-black text-slate-950 border-t border-slate-200 pt-1.5">
                        <span class="font-sans uppercase tracking-wide">Grand Total:</span>
                        <span id="grand-total-val" data-total="{{ '%.2f'|format((grand_total or 0)|float) }}" class="text-emerald-700">₹{{ "%.2f"|format((grand_total or 0)|float) }}</span>
                    </div>
                    <div class="flex justify-between items-center text-[11px] font-extrabold text-amber-800 pt-0.5">
                        <span class="font-sans">Discount Impact:</span>
                        <span id="discount-savings-badge">₹0.00</span>
                    </div>
                    <div class="flex justify-between items-center text-[11px] font-bold text-slate-600">
                        <span class="font-sans">Round-Off:</span>
                        <span id="roundoff-display">{{ '+' if init_roundoff > 0 else '' }}₹{{ "%.2f"|format(init_roundoff) }}</span>
                    </div>
                    <div class="flex justify-between text-xs font-black text-indigo-950 bg-indigo-50 px-2.5 py-1.5 rounded-xl border border-indigo-200 mt-1">
                        <span class="font-sans">Net Payable (Rounded):</span>
                        <span id="net-payable-display">₹{{ "%.2f"|format(init_rounded) }}</span>
                    </div>
                </div>

                <form id="pos-checkout-form" action="/checkout" method="POST" class="space-y-2">
                    <input type="hidden" id="round_off_input" name="round_off" value="{{ '%.2f'|format(init_roundoff) }}">
                    <input type="hidden" id="rounded_total_input" name="rounded_total" value="{{ '%.2f'|format(init_rounded) }}">

                    <div class="grid grid-cols-2 gap-2">
                        <div>
                            <label class="block text-[10px] font-extrabold text-slate-700 uppercase mb-0.5">Customer Name:</label>
                            <input type="text" name="customer_name" placeholder="Walking Customer" value="Walking Customer" required class="w-full p-2 border border-slate-300 rounded-xl text-xs font-bold text-slate-900 outline-none focus:border-emerald-600">
                        </div>
                        <div>
                            <label class="block text-[10px] font-extrabold text-slate-700 uppercase mb-0.5">Phone (for Khata):</label>
                            <input type="text" name="customer_phone" placeholder="10-digit mobile" class="w-full p-2 border border-slate-300 rounded-xl text-xs font-mono font-bold text-slate-900 outline-none focus:border-emerald-600">
                        </div>
                    </div>

                    <div class="grid grid-cols-2 gap-2">
                        <div>
                            <label class="block text-[10px] font-extrabold text-slate-700 uppercase mb-0.5">Discount (%):</label>
                            <input type="number" step="0.01" id="discount_percent_input" name="discount_percent" value="0.00" placeholder="0.00" data-subtotal="{{ subtotal or 0 }}" oninput="updateRupeeDiscount()" class="w-full p-2 border border-slate-300 rounded-xl text-xs font-mono font-bold text-slate-900 outline-none focus:border-emerald-600">
                        </div>
                        <div>
                            <label class="block text-[10px] font-extrabold text-slate-700 uppercase mb-0.5">Discount (₹):</label>
                            <input type="number" step="0.01" id="discount_input" name="discount" value="0.00" class="w-full p-2 border border-slate-300 rounded-xl text-xs font-mono font-bold text-slate-900 outline-none focus:border-emerald-600">
                        </div>
                    </div>

                    <div>
                        <label class="block text-[10px] font-extrabold text-slate-700 uppercase mb-0.5">Payment Mode:</label>
                        <select name="payment_mode" required onchange="toggleCashInput(this.value)" class="w-full p-2 border border-slate-300 rounded-xl text-xs bg-slate-50 font-extrabold text-slate-900 outline-none focus:border-emerald-600">
                            <option value="Cash">💵 Cash</option>
                            <option value="UPI">📱 UPI / QR</option>
                            <option value="Credit">📒 Credit / Khata</option>
                        </select>
                        <p id="khata-phone-hint" class="hidden text-[10px] text-amber-800 font-bold mt-1">📒 Enter customer name &amp; 10-digit phone above for Khata ledger tracking.</p>
                    </div>

                    <div id="cash-tendered-box" class="space-y-1.5">
                        <div class="flex flex-wrap gap-1">
                            <button type="button" onclick="setQuickCash('exact', false)" class="px-2 py-0.5 rounded-lg bg-emerald-100 hover:bg-emerald-200 text-emerald-900 text-[10px] font-extrabold transition cursor-pointer">Exact</button>
                            <button type="button" onclick="setQuickCash(50, false)" class="px-2 py-0.5 rounded-lg bg-slate-100 hover:bg-slate-200 text-slate-800 font-mono text-[10px] font-extrabold transition cursor-pointer">₹50</button>
                            <button type="button" onclick="setQuickCash(100, false)" class="px-2 py-0.5 rounded-lg bg-slate-100 hover:bg-slate-200 text-slate-800 font-mono text-[10px] font-extrabold transition cursor-pointer">₹100</button>
                            <button type="button" onclick="setQuickCash(200, false)" class="px-2 py-0.5 rounded-lg bg-slate-100 hover:bg-slate-200 text-slate-800 font-mono text-[10px] font-extrabold transition cursor-pointer">₹200</button>
                            <button type="button" onclick="setQuickCash(500, false)" class="px-2 py-0.5 rounded-lg bg-slate-100 hover:bg-slate-200 text-slate-800 font-mono text-[10px] font-extrabold transition cursor-pointer">₹500</button>
                            <button type="button" onclick="setQuickCash(100, true)" class="px-2 py-0.5 rounded-lg bg-indigo-50 hover:bg-indigo-100 text-indigo-900 font-mono text-[10px] font-extrabold transition cursor-pointer">+₹100</button>
                            <button type="button" onclick="setQuickCash(500, true)" class="px-2 py-0.5 rounded-lg bg-indigo-50 hover:bg-indigo-100 text-indigo-900 font-mono text-[10px] font-extrabold transition cursor-pointer">+₹500</button>
                        </div>
                        <div class="flex gap-2 items-stretch">
                            <div class="w-1/2">
                                <label class="block text-[10px] font-extrabold text-slate-700 mb-0.5">Cash Tendered (F8):</label>
                                <input type="number" step="0.01" id="cash_tendered" name="cash_tendered" placeholder="₹ Amt" class="w-full p-2 border border-slate-300 rounded-xl text-xs font-mono font-extrabold text-slate-900 outline-none focus:border-emerald-600">
                            </div>
                            <div id="change-box" class="w-1/2 bg-emerald-50 p-2 rounded-xl border border-emerald-300 text-center flex flex-col justify-center">
                                <span id="change-label" class="block text-[9px] text-emerald-800 font-black uppercase">CHANGE RETURN:</span>
                                <span id="change-display" class="text-sm font-black font-mono tabular-nums text-emerald-800">₹0.00</span>
                            </div>
                        </div>
                    </div>

                    <button type="submit" class="w-full bg-emerald-700 hover:bg-emerald-800 text-white py-3 rounded-xl font-extrabold text-xs transition shadow-md cursor-pointer">
                        ✅ Finalize &amp; Open Cash Drawer (F9)
                    </button>
                </form>
            </div>
        </div>
    </div>
</body>
</html>