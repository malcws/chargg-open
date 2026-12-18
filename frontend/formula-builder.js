/**
 * Formula Builder Module
 *
 * A reusable module for building and managing formula inputs across the application.
 * Used in incentives-admin, solutions-admin, and can be extended to tariff-library.
 *
 * @module FormulaBuilder
 */

const FormulaBuilder = {
    formulaInfo: null,
    instances: {},
    _stylesInjected: false,
    _clickHandlerAdded: false,

    /**
     * Load formula metadata from API
     */
    async loadFormulaInfo(apiBase, authenticatedFetch) {
        if (this.formulaInfo) {
            return this.formulaInfo;
        }

        try {
            const response = await authenticatedFetch(`${apiBase}/api/formula-info`);
            if (!response || !response.ok) {
                throw new Error('Failed to load formula info');
            }
            this.formulaInfo = await response.json();
            return this.formulaInfo;
        } catch (error) {
            console.error('Error loading formula info:', error);
            this.formulaInfo = { variables: {}, functions: [], operators: [], examples: [] };
            return this.formulaInfo;
        }
    },

    /**
     * Initialize a formula builder instance
     *
     * @param {Object} config
     * @param {string} config.prefix - ID prefix for this instance (e.g., 'capacity', 'kwh', '')
     * @param {string} [config.inputId] - Override for formula input field ID
     * @param {boolean} [config.triggerChange=true] - Whether to trigger change events on insert
     * @param {Object} [config.formulaInfo] - Optional pre-loaded formula info
     */
    initialize(config) {
        if (!config || typeof config.prefix === 'undefined') {
            throw new Error('Formula builder config must include prefix (use empty string "" for no prefix)');
        }

        const info = config.formulaInfo || this.formulaInfo;
        if (!info) {
            console.error('Formula info not loaded. Call loadFormulaInfo() first.');
            return;
        }

        this._injectStyles();
        this._addGlobalClickHandler();

        const prefix = config.prefix;
        const inputId = config.inputId || (prefix ? `${prefix}FormulaBuilderInput` : 'formulaBuilderInput');

        this._populateVariables(prefix, info);
        this._populateFunctions(prefix, info);
        this._populateSyntax(prefix);
        this._populateExamples(prefix, info, inputId, config.triggerChange);
        this._initializeTestVariables(prefix, info);

        this.instances[prefix] = {
            inputId,
            triggerChange: config.triggerChange !== false,
            onTestFormula: config.onTestFormula,
            updateMainFormula: config.updateMainFormula,
            validateFormula: config.validateFormula
        };
    },

    _injectStyles() {
        if (this._stylesInjected) return;
        const s = document.createElement('style');
        s.id = 'fb-global-styles';
        s.textContent = `
.fb-popup-wrap{position:relative;display:inline-block;}
.fb-btn{background:#2d3748;border:1px solid #4a5568;border-radius:4px;color:#e2e8f0;padding:5px 11px;font-size:.8rem;cursor:pointer;white-space:nowrap;}
.fb-btn:hover{background:#374151;border-color:#6b7280;}
.fb-popup{position:absolute;top:calc(100% + 3px);left:0;z-index:9999;background:#161b27;border:1px solid #4a5568;border-radius:6px;min-width:480px;max-height:320px;overflow-y:auto;box-shadow:0 8px 24px rgba(0,0,0,.6);display:none;}
.fb-item{display:flex;align-items:baseline;gap:10px;padding:7px 12px;cursor:pointer;border-bottom:1px solid #252d3d;}
.fb-item:last-child{border-bottom:none;}
.fb-item:hover{background:#1f2937;}
.fb-item code{color:#60a5fa;font-size:.83rem;min-width:160px;flex-shrink:0;}
.fb-item span{color:#9ca3af;font-size:.76rem;line-height:1.3;}
.fb-tv-add{display:flex;gap:6px;align-items:center;flex-wrap:wrap;margin-bottom:8px;}
.fb-tv-sel{flex:1;min-width:180px;max-width:380px;background:#1a1f2e;border:1px solid #4a5568;border-radius:4px;color:#e2e8f0;padding:5px 8px;font-size:.8rem;}
.fb-tv-inp{width:90px;background:#1a1f2e;border:1px solid #4a5568;border-radius:4px;color:#e2e8f0;padding:5px 8px;font-size:.8rem;}
.fb-tv-add-btn{background:#3b82f6;border:none;border-radius:4px;color:#fff;padding:5px 12px;font-size:.8rem;cursor:pointer;white-space:nowrap;}
.fb-tv-add-btn:hover{background:#2563eb;}
.fb-tv-list{display:flex;flex-wrap:wrap;gap:6px;min-height:24px;}
.fb-tv-tag{display:inline-flex;align-items:center;gap:4px;background:#1f2937;border:1px solid #374151;border-radius:4px;padding:3px 7px;font-size:.8rem;}
.fb-tv-tag code{color:#60a5fa;font-size:.8rem;}
.fb-tv-eq{color:#6b7280;padding:0 1px;}
.fb-tv-v{font-family:monospace;color:#34d399;font-size:.8rem;}
.fb-tv-tag button{background:none;border:none;color:#6b7280;cursor:pointer;padding:0 0 0 4px;font-size:1rem;line-height:1;}
.fb-tv-tag button:hover{color:#f87171;}
details.fb-examples{margin-top:4px;}
details.fb-examples summary{cursor:pointer;color:#e2e8f0;font-size:.88rem;font-weight:600;padding:5px 0;list-style:none;user-select:none;}
details.fb-examples summary::-webkit-details-marker{display:none;}
details.fb-examples summary::before{content:'▸ Formula Examples';color:#9ca3af;}
details.fb-examples[open] summary::before{content:'▾ Formula Examples';}
`;
        document.head.appendChild(s);
        this._stylesInjected = true;
    },

    _addGlobalClickHandler() {
        if (this._clickHandlerAdded) return;
        document.addEventListener('click', () => {
            document.querySelectorAll('.fb-popup').forEach(p => {
                p.style.display = 'none';
                delete p.dataset.open;
            });
        });
        this._clickHandlerAdded = true;
    },

    _togglePopup(popupId, e) {
        e.stopPropagation();
        const popup = document.getElementById(popupId);
        if (!popup) return;
        const wasOpen = popup.dataset.open;
        document.querySelectorAll('.fb-popup').forEach(p => { p.style.display = 'none'; delete p.dataset.open; });
        if (!wasOpen) { popup.style.display = 'block'; popup.dataset.open = '1'; }
    },

    _closePopup(popupId) {
        const p = document.getElementById(popupId);
        if (p) { p.style.display = 'none'; delete p.dataset.open; }
    },

    _populateVariables(prefix, info) {
        const id = prefix ? `${prefix}VariablesList` : 'variablesList';
        const container = document.getElementById(id);
        if (!container) { console.warn(`Variables list not found: ${id}`); return; }
        const popupId = `fbVarPop_${prefix || '_main'}`;
        const items = Object.entries(info.variables).sort(([a],[b]) => a.localeCompare(b)).map(([n, d]) =>
            `<div class="fb-item" onclick="FormulaBuilder.insertVariable('${prefix}','${n}');FormulaBuilder._closePopup('${popupId}')"><code>${n}</code><span>${d}</span></div>`
        ).join('');
        container.innerHTML = `<div class="fb-popup-wrap"><button type="button" class="fb-btn" onclick="FormulaBuilder._togglePopup('${popupId}',event)">Variables ▾</button><div class="fb-popup" id="${popupId}">${items}</div></div>`;
    },

    _populateFunctions(prefix, info) {
        const id = prefix ? `${prefix}FunctionsList` : 'functionsList';
        const container = document.getElementById(id);
        if (!container) { console.warn(`Functions list not found: ${id}`); return; }
        const popupId = `fbFnPop_${prefix || '_main'}`;
        const items = Object.entries(info.functions).sort(([a],[b]) => a.localeCompare(b)).map(([f, d]) =>
            `<div class="fb-item" onclick="FormulaBuilder.insertFunction('${prefix}','${f}');FormulaBuilder._closePopup('${popupId}')"><code>${f}()</code><span>${d}</span></div>`
        ).join('');
        container.innerHTML = `<div class="fb-popup-wrap"><button type="button" class="fb-btn" onclick="FormulaBuilder._togglePopup('${popupId}',event)">Functions ▾</button><div class="fb-popup" id="${popupId}">${items}</div></div>`;
    },

    _SYNTAX_HINTS: [
        { snippet: 'value_if_true if condition else value_if_false', label: 'value_if_true if condition else value_if_false', desc: 'Conditional — returns first value when condition is truthy, second otherwise' },
        { snippet: 'a and b',  label: 'a and b',  desc: 'Both — non-zero/truthy only if both sides are' },
        { snippet: 'a or b',   label: 'a or b',   desc: 'Either — first non-zero/truthy value, or the last value' },
        { snippet: 'not a',    label: 'not a',    desc: 'Logical negation — 1 if a is zero/falsy, 0 if truthy' },
    ],

    _populateSyntax(prefix) {
        const id = prefix ? `${prefix}SyntaxList` : 'SyntaxList';
        const container = document.getElementById(id);
        if (!container) return;
        const popupId = `fbSynPop_${prefix || '_main'}`;
        const items = this._SYNTAX_HINTS.map(h =>
            `<div class="fb-item" onclick="FormulaBuilder.insertSnippet('${prefix}','${h.snippet.replace(/'/g,"\\'")}');FormulaBuilder._closePopup('${popupId}')"><code>${h.label}</code><span>${h.desc}</span></div>`
        ).join('');
        container.innerHTML = `<div class="fb-popup-wrap"><button type="button" class="fb-btn" onclick="FormulaBuilder._togglePopup('${popupId}',event)">Syntax ▾</button><div class="fb-popup" id="${popupId}">${items}</div></div>`;
    },

    insertSnippet(prefix, snippet) {
        const instance = this.instances[prefix];
        if (!instance) return;
        const input = document.getElementById(instance.inputId);
        if (!input) return;
        const cursorPos = input.selectionStart;
        const textBefore = input.value.substring(0, cursorPos);
        const textAfter = input.value.substring(input.selectionEnd);
        input.value = textBefore + snippet + textAfter;
        input.setSelectionRange(cursorPos + snippet.length, cursorPos + snippet.length);
        input.focus();
        if (instance.triggerChange) {
            input.dispatchEvent(new Event('change', { bubbles: true }));
            input.dispatchEvent(new Event('input', { bubbles: true }));
        }
        if (instance.updateMainFormula) instance.updateMainFormula();
        if (instance.validateFormula) instance.validateFormula();
    },

    _populateExamples(prefix, info, inputId, triggerChange) {
        const examplesListId = prefix ? `${prefix}ExamplesList` : 'examplesList';
        const examplesList = document.getElementById(examplesListId);
        if (!examplesList) return;

        if (!info.examples || info.examples.length === 0) {
            examplesList.innerHTML = '';
            return;
        }

        const items = info.examples.map(example => `
            <div class="example-item" onclick="FormulaBuilder.insertExample('${prefix}', '${example}')">
                <span class="example-formula">${example}</span>
                <span class="example-desc">Click to use</span>
            </div>
        `).join('');

        examplesList.innerHTML = `<details class="fb-examples"><summary></summary>${items}</details>`;
    },

    _initializeTestVariables(prefix, info) {
        const id = prefix ? `${prefix}TestVariables` : 'testVariables';
        const container = document.getElementById(id);
        if (!container) { console.warn(`Test variables container not found: ${id}`); return; }
        const sp = prefix || '_main';
        const options = Object.entries(info.variables).sort(([a],[b]) => a.localeCompare(b)).map(([n, d]) =>
            `<option value="${n}">${n} — ${d}</option>`
        ).join('');
        container.innerHTML = `
            <div class="fb-tv-add">
                <select id="fbTvSel_${sp}" class="fb-tv-sel"><option value="">Add test variable...</option>${options}</select>
                <input type="text" id="fbTvInp_${sp}" class="fb-tv-inp" placeholder="Value" onkeydown="if(event.key==='Enter'){event.preventDefault();FormulaBuilder.addTestVar('${prefix}');}">
                <button type="button" class="fb-tv-add-btn" onclick="FormulaBuilder.addTestVar('${prefix}')">Add</button>
            </div>
            <div id="fbTvList_${sp}" class="fb-tv-list"></div>
        `;
    },

    addTestVar(prefix) {
        const sp = prefix || '_main';
        const sel = document.getElementById(`fbTvSel_${sp}`);
        const inp = document.getElementById(`fbTvInp_${sp}`);
        const list = document.getElementById(`fbTvList_${sp}`);
        if (!sel || !inp || !list) return;
        const varName = sel.value;
        const val = inp.value.trim();
        if (!varName || val === '') return;
        const existing = list.querySelector(`[data-fb-var="${varName.replace(/"/g, '\\"')}"]`);
        if (existing) existing.remove();
        const tag = document.createElement('div');
        tag.className = 'fb-tv-tag';
        tag.dataset.fbVar = varName;
        tag.dataset.fbVal = val;
        tag.innerHTML = `<code>${varName}</code><span class="fb-tv-eq">=</span><span class="fb-tv-v">${val}</span><button type="button" onclick="this.closest('.fb-tv-tag').remove()" title="Remove">×</button>`;
        list.appendChild(tag);
        sel.value = '';
        inp.value = '';
        inp.focus();
    },

    getTestVariables(prefix) {
        const sp = prefix || '_main';
        const list = document.getElementById(`fbTvList_${sp}`);
        if (!list) return {};
        const vars = {};
        list.querySelectorAll('.fb-tv-tag').forEach(tag => {
            const n = tag.dataset.fbVar;
            const v = tag.dataset.fbVal;
            if (!n) return;
            vars[n] = (n === 'utility' || n === 'rate_class') ? v : (parseFloat(v) || 0);
        });
        return vars;
    },

    resetTestVariables(prefix, showSuccessFn) {
        const sp = prefix || '_main';
        const list = document.getElementById(`fbTvList_${sp}`);
        if (list) list.innerHTML = '';
        if (showSuccessFn) showSuccessFn('Test values cleared');
    },

    insertVariable(prefix, varName) {
        const instance = this.instances[prefix];
        if (!instance) { console.error(`No formula builder instance with prefix: "${prefix}"`); return; }
        const input = document.getElementById(instance.inputId);
        if (!input) { console.error(`Input not found: ${instance.inputId}`); return; }

        const cursorPos = input.selectionStart;
        const textBefore = input.value.substring(0, cursorPos);
        const textAfter = input.value.substring(input.selectionEnd);
        input.value = textBefore + varName + textAfter;
        input.setSelectionRange(cursorPos + varName.length, cursorPos + varName.length);
        input.focus();

        if (instance.triggerChange) {
            input.dispatchEvent(new Event('change', { bubbles: true }));
            input.dispatchEvent(new Event('input', { bubbles: true }));
        }
        if (instance.updateMainFormula) instance.updateMainFormula();
        if (instance.validateFormula) instance.validateFormula();
    },

    insertFunction(prefix, funcName) {
        const instance = this.instances[prefix];
        if (!instance) { console.error(`No formula builder instance with prefix: "${prefix}"`); return; }
        const input = document.getElementById(instance.inputId);
        if (!input) { console.error(`Input not found: ${instance.inputId}`); return; }

        const cursorPos = input.selectionStart;
        const textBefore = input.value.substring(0, cursorPos);
        const textAfter = input.value.substring(input.selectionEnd);
        const functionText = `${funcName}()`;
        input.value = textBefore + functionText + textAfter;
        const newPos = cursorPos + funcName.length + 1;
        input.setSelectionRange(newPos, newPos);
        input.focus();

        if (instance.triggerChange) {
            input.dispatchEvent(new Event('change', { bubbles: true }));
            input.dispatchEvent(new Event('input', { bubbles: true }));
        }
        if (instance.updateMainFormula) instance.updateMainFormula();
        if (instance.validateFormula) instance.validateFormula();
    },

    insertExample(prefix, example) {
        const instance = this.instances[prefix];
        if (!instance) { console.error(`No formula builder instance with prefix: "${prefix}"`); return; }
        const input = document.getElementById(instance.inputId);
        if (!input) { console.error(`Input not found: ${instance.inputId}`); return; }

        input.value = example;
        input.focus();

        if (instance.triggerChange) {
            input.dispatchEvent(new Event('change', { bubbles: true }));
            input.dispatchEvent(new Event('input', { bubbles: true }));
        }
        if (instance.updateMainFormula) instance.updateMainFormula();
        if (instance.validateFormula) instance.validateFormula();
    },

    async testFormula(prefix, apiBase, authenticatedFetch, showStatusFn) {
        const instance = this.instances[prefix];
        if (!instance) { console.error(`No formula builder instance with prefix: "${prefix}"`); return; }

        const input = document.getElementById(instance.inputId);
        if (!input) { console.error(`Input not found: ${instance.inputId}`); return; }

        const formula = input.value.trim();
        if (!formula) { showStatusFn('invalid', 'Please enter a formula first'); return; }

        const testVariables = this.getTestVariables(prefix);

        const statusId = prefix ? `${prefix}FormulaStatus` : 'formulaStatus';
        const status = document.getElementById(statusId);
        const testBtnId = prefix ? `test${prefix.charAt(0).toUpperCase() + prefix.slice(1)}FormulaBtn` : 'testFormulaBtn';
        const testBtn = document.getElementById(testBtnId);

        if (testBtn) { testBtn.disabled = true; testBtn.textContent = 'Testing...'; }
        if (status) { status.style.display = 'block'; status.className = 'formula-status testing'; status.innerHTML = '⏳ Testing formula...'; }

        try {
            const response = await authenticatedFetch(`${apiBase}/api/test-formula`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ formula, variables: testVariables })
            });

            const result = await response.json();

            if (status) {
                if (result.success && result.result.validation.valid) {
                    if (result.result.evaluation_result !== null) {
                        status.className = 'formula-status valid';
                        status.innerHTML = `✓ Formula result: $${result.result.evaluation_result.toLocaleString()} with test values`;
                    } else if (result.result.evaluation_error) {
                        status.className = 'formula-status invalid';
                        status.innerHTML = `✗ Evaluation error: ${result.result.evaluation_error}`;
                    }
                } else {
                    status.className = 'formula-status invalid';
                    const error = result.result?.validation?.error || result.error || 'Unknown validation error';
                    status.innerHTML = `✗ Formula error: ${error}`;
                }
            }
        } catch (error) {
            if (status) { status.className = 'formula-status invalid'; status.innerHTML = `✗ Test failed: ${error.message}`; }
        } finally {
            if (testBtn) { testBtn.disabled = false; testBtn.textContent = 'Test Formula'; }
        }
    },

    clear() {
        this.formulaInfo = null;
        this.instances = {};
    }
};

if (typeof window !== 'undefined') {
    window.FormulaBuilder = FormulaBuilder;
}
