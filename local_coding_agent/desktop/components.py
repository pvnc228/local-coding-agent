"""Modular HTML components for the Desktop AI Coding Harness."""

from __future__ import annotations

from .. import __version__

# Picker cards of the appearance dialog: (id, label, scheme or preset id). Order and ids are pinned by tests.
_SCHEME_CARDS = (
    ("schemeCardSystem", "System", "system"),
    ("schemeCardLight", "Light", "light"),
    ("schemeCardDark", "Dark", "dark"),
)
_PRESET_CARDS = (
    ("presetCardNightGalley", "Night Galley", "night-galley"),
    ("presetCardGraphite", "Graphite", "graphite"),
    ("presetCardOcean", "Ocean", "ocean"),
    ("presetCardGrove", "Grove", "grove"),
    ("presetCardEmber", "Ember", "ember"),
    ("presetCardCustom", "Custom", "custom"),
)


def _theme_frame(show: str, shown_in: str) -> str:
    """A miniature of the app. `show` is a preset id or "current", `shown_in` a scheme or "current";
    renderThemePreviews() in the client script points the frame at the live setting, and the CSS rule
    for the pair sets its tokens. The starting pair keeps the frame drawn before the script runs."""
    preset = "night-galley" if show in ("current", "custom") else show
    scheme = "dark" if shown_in == "current" else shown_in
    return (
        f'<div class="tf" aria-hidden="true" data-tf-show="{show}" data-tf-in="{shown_in}" '
        f'data-tf-preset="{preset}" data-tf-scheme="{scheme}">'
        '<i class="tf-top"></i><i class="tf-rail"></i><span class="tf-gal"><i></i><i></i><i></i></span>'
        '<span class="tf-diff"><i class="tf-add"></i><i class="tf-del"></i></span>'
        '<span class="tf-margin"><i class="tf-mark"></i></span><i class="tf-apply"></i></div>'
    )


def _picker_card(css_class: str, handler: str, card_id: str, label: str, preview: str) -> str:
    return (
        f'              <div class="{css_class}" id="{card_id}" role="button" tabindex="0" onclick="{handler}">\n'
        f"                {preview}\n"
        f"                <span>{label}</span>\n"
        "              </div>"
    )


def _scheme_cards() -> str:
    cards = []
    for card_id, label, scheme in _SCHEME_CARDS:
        if scheme == "system":  # both schemes in one card: light on the left, dark on the right
            preview = '<div class="tf-split">' + _theme_frame("current", "light") + _theme_frame("current", "dark") + "</div>"
        else:
            preview = _theme_frame("current", scheme)
        cards.append(_picker_card("scheme-card", f"selectScheme('{scheme}')", card_id, label, preview))
    return "\n".join(cards)


def _preset_cards() -> str:
    return "\n".join(
        _picker_card("preset-card", f"selectPreset('{preset}')", card_id, label, _theme_frame(preset, "current"))
        for card_id, label, preset in _PRESET_CARDS
    )


def _with_version(html: str) -> str:
    return html.replace("%VERSION%", __version__)


def render_header() -> str:
    return """
  <header class="topbar" data-tauri-drag-region="deep">
    <div class="topbar-left">
      <button onclick="toggleSidebar()" class="btn btn--quiet icon-btn" title="Toggle sessions (Ctrl+B)" aria-label="Toggle sessions">
        <i data-lucide="panel-left" class="i"></i>
      </button>
      <div class="brand">
        <svg class="brand-mark" viewBox="100 24 264 316" aria-hidden="true">
          <!-- flat copy of desktop-shell/icon.svg, lines thickened for 18px -->
          <polygon points="118,44 322,44 356,30 152,30" fill="#f1e8d4"/>
          <polygon points="322,44 356,30 356,304 322,324" fill="#b0a184"/>
          <rect x="112" y="40" width="212" height="284" rx="9" fill="#e0d4bb"/>
          <rect x="141" y="71" width="152" height="136" rx="18" fill="#2b2822"/>
          <rect x="150" y="80" width="134" height="118" rx="14" fill="#111821"/>
          <rect x="166" y="98" width="62" height="14" rx="4" fill="#8dbcdc"/>
          <rect x="180" y="126" width="70" height="14" rx="4" fill="#dca84d"/>
          <rect x="180" y="154" width="48" height="14" rx="4" fill="#a2d38c"/>
          <rect x="222" y="256" width="72" height="14" rx="7" fill="#4a443a"/>
          <path d="M126 324 H310 L304 336 H132 Z" fill="#9f9073"/>
        </svg>
        <span>Local Harness</span>
      </div>
      <nav class="tabs" role="tablist" aria-label="Views">
        <button onclick="switchTab('chat')" id="tab-btn-chat" class="tab-btn tab" role="tab" aria-selected="true" aria-controls="view-chat">
          <i data-lucide="message-square-text" class="i"></i>
          <span>Interactive Chat</span>
        </button>
        <button onclick="switchTab('delegated')" id="tab-btn-delegated" class="tab-btn tab" role="tab" aria-selected="false" aria-controls="view-delegated">
          <i data-lucide="inbox" class="i"></i>
          <span>Delegated Tasks</span>
          <span class="count hidden" id="delegatedBadgeCount" title="Queued or running">0</span>
        </button>
        <button onclick="switchTab('help')" id="tab-btn-help" class="tab-btn tab" role="tab" aria-selected="false" aria-controls="view-help">
          <i data-lucide="book-open" class="i"></i>
          <span>Help</span>
        </button>
      </nav>
    </div>

    <div class="topbar-drag" data-tauri-drag-region></div>

    <div class="topbar-right">
      <div class="machine" role="group" aria-label="Local machine">
        <button onclick="openModal('modelModal')" title="Switch model profile">
          <span class="machine-key" id="backendLabel">OLLAMA</span>
          <span class="val" id="telemetryModel">qwen2.5-coder</span>
        </button>
        <button onclick="openModal('gpuModal')" title="GPU and VRAM">
          <span class="machine-key">VRAM</span>
          <span class="val num" id="telemetryVram">&mdash;</span>
          <span class="meter" id="topVramMeter"><span id="topVramBar"></span></span>
        </button>
        <button onclick="openModal('serverModal')" title="Local inference servers">
          <span class="dot dot--wait" id="serverLiveDot"></span>
          <span id="serverLiveText">Checking&hellip;</span>
        </button>
      </div>

      <div class="ws" title="Workspace and branch">
        <i data-lucide="git-branch" class="i-s"></i>
        <span id="workspaceName">workspace</span>
        <span class="ws-branch" id="workspaceBranch"></span>
      </div>
      <button onclick="toggleTheme()" class="btn btn--quiet icon-btn" title="Toggle light or dark theme" aria-label="Toggle theme">
        <i data-lucide="sun-medium" id="themeIconSun" class="i theme-sun"></i>
        <i data-lucide="moon" id="themeIconMoon" class="i theme-moon"></i>
      </button>
      <button onclick="openModal('settingsModal')" class="btn btn--quiet icon-btn" title="Preferences, model scanner and doctor" aria-label="Settings">
        <i data-lucide="settings" class="i"></i>
      </button>
    </div>

    <!-- Window buttons: shown only in the native Tauri window (html.is-native). Position contract with the
         native Snap Layouts overlay: 44px strip, 46px buttons, maximize second from the right. -->
    <div class="window-controls" role="group" aria-label="Window controls">
      <button id="win-minimize" type="button" aria-label="Minimize" title="Minimize"><svg viewBox="0 0 10 10" aria-hidden="true"><path d="M0 5.5h10"/></svg></button>
      <button id="win-maximize" type="button" aria-label="Maximize" title="Maximize"><svg viewBox="0 0 10 10" aria-hidden="true"><rect x="0.5" y="0.5" width="9" height="9"/></svg></button>
      <button id="win-restore" type="button" aria-label="Restore" title="Restore"><svg viewBox="0 0 10 10" aria-hidden="true"><rect x="0.5" y="2.5" width="7" height="7"/><path d="M2.5 2.5v-2h7v7h-2"/></svg></button>
      <button id="win-close" type="button" aria-label="Close" title="Close"><svg viewBox="0 0 10 10" aria-hidden="true"><path d="M0 0l10 10M10 0L0 10"/></svg></button>
    </div>
  </header>
"""


def render_sidebar() -> str:
    _HTML = """
    <aside id="sessionSidebar" class="rail" aria-label="Sessions">
      <div class="rail-head">
        <button onclick="startNewSession()" class="btn new-session">
          <i data-lucide="plus" class="i-s"></i>
          <span>New session</span>
          <kbd>Ctrl+N</kbd>
        </button>
        <div class="seg seg--full" role="group" aria-label="Filter sessions">
          <button data-session-filter="all" onclick="filterSessions('all', event)" class="filter-chip" aria-pressed="true">All</button>
          <button data-session-filter="user" onclick="filterSessions('user', event)" class="filter-chip" aria-pressed="false">User</button>
          <button data-session-filter="agent" onclick="filterSessions('agent', event)" class="filter-chip" aria-pressed="false">Agent</button>
        </div>
      </div>

      <div class="rail-list" id="sessionList"></div>

      <div class="rail-foot">
        <span id="sessionCounter" class="num">0 sessions</span>
        <span class="num">v%VERSION%</span>
      </div>
    </aside>
"""
    return _with_version(_HTML)


def render_chat_panel() -> str:
    return """
    <section id="view-chat" class="tab-view view" role="tabpanel" aria-labelledby="tab-btn-chat">
      <div class="chat">
        <div id="chatMessages" class="transcript">
          <div class="welcome">
            <p class="welcome-copy">Write an instruction below. The local model proposes a patch, the controller proofs it in the margin, and nothing counts as tested until an external runner says so.</p>
            <dl class="legend">
              <div class="mark--blue"><dt></dt><dd><b>Blue</b> marks the model's proposal and the controller's notes.</dd></div>
              <div class="mark--red"><dt></dt><dd><b>Red</b> marks what the controller refused, and deleted lines.</dd></div>
              <div class="mark--amber"><dt></dt><dd><b>Amber</b> means waiting: checks have not run yet.</dd></div>
              <div class="mark--pass"><dt></dt><dd><b>Green</b> appears only for Apply and for evidence from a test runner.</dd></div>
            </dl>
            <div class="engine-line">
              <span>Engine</span>
              <span class="mono" id="welcomeModelLabel">qwen2.5-coder</span>
              <span>&middot;</span>
              <span id="welcomeModeLabel">Mode: auto</span>
              <span>&middot;</span>
              <button onclick="openModal('modelModal')" class="link">Change model</button>
            </div>
            <div class="presets">
              <span class="label">Try</span>
              <button onclick="setPrompt('Fix off-by-one error in sliding window index')" class="btn">
                <i data-lucide="zap" class="i-s"></i> Fix sliding window
              </button>
              <button onclick="setPrompt('Write pytest unit tests for tax calculation')" class="btn">
                <i data-lucide="flask-conical" class="i-s"></i> Unit test tax logic
              </button>
              <button onclick="setPrompt('Refactor calculate_total to use integer cents')" class="btn">
                <i data-lucide="wrench" class="i-s"></i> Refactor tax cents
              </button>
            </div>
          </div>
        </div>

        <div class="composer-wrap">
          <div class="composer">
            <textarea id="chatInput" rows="1" placeholder="Tell the local model what to fix, refactor or test" aria-label="Instruction for the local model"
              onkeydown="if(event.key==='Enter' && !event.shiftKey){event.preventDefault();handleUserSubmit();}"></textarea>
            <div class="composer-bar">
              <div class="mode-switch-wrap" id="modeSwitchWrap">
                <button type="button" onclick="toggleModeList()" id="modeToggle" class="mode-toggle-btn btn" aria-expanded="false" aria-controls="modeOptions" aria-haspopup="true">
                  <span id="modeToggleLabel">Auto</span>
                  <span class="mode-toggle-chevron">&rsaquo;</span>
                </button>
                <div id="modeOptions" class="mode-options" role="region" aria-label="Available modes" inert>
                  <div class="mode-options-inner">
                    <div class="seg" role="group" aria-label="Mode">
                      <button onclick="setMode('chat', this)" id="mode-btn-chat" class="mode-btn" aria-pressed="false">Chat</button>
                      <button onclick="setMode('build', this)" id="mode-btn-build" class="mode-btn" aria-pressed="false">Build</button>
                      <button onclick="setMode('plan', this)" id="mode-btn-plan" class="mode-btn" aria-pressed="false">Plan</button>
                      <button onclick="setMode('hybrid', this)" id="mode-btn-hybrid" class="mode-btn" aria-pressed="true">Auto</button>
                    </div>
                    <span class="mode-note" id="modeBadge">Auto picks chat, plan or build per prompt</span>
                  </div>
                </div>
              </div>
              <span class="composer-hint">Enter to run &middot; Shift+Enter for a new line</span>
              <button onclick="handleUserSubmit()" id="btnSendChat" class="btn btn--primary">
                <span>Run</span>
              </button>
            </div>
          </div>
        </div>
      </div>

      <aside id="diffPanel" class="proof hidden" aria-label="Proposed patch">
        <div class="proof-head">
          <div class="proof-title">
            <i data-lucide="file-diff" class="i-s"></i>
            <span class="proof-file" id="diffFileName">No active diff</span>
            <span class="proof-stats" id="diffStatsTag">No proposal</span>
          </div>
          <button onclick="toggleDiffWrap()" id="btnDiffWrap" class="btn btn--quiet icon-btn" title="Toggle line wrap" aria-label="Toggle line wrap" aria-pressed="false">
            <i data-lucide="wrap-text" class="i-s"></i>
          </button>
          <button onclick="showDiffPanel(false)" class="btn btn--quiet icon-btn" title="Close patch" aria-label="Close patch">
            <i data-lucide="x" class="i"></i>
          </button>
        </div>

        <div id="diffContentArea" class="proof-body">
          <div class="diff-empty">No active diff proposal. Run a prompt or select a task session.</div>
        </div>

        <div class="proof-foot">
          <div class="evidence" id="diffEvidenceStatus" data-state="none">
            <i data-lucide="circle" class="i-s ev-none"></i>
            <i data-lucide="circle-dashed" class="i-s ev-wait"></i>
            <i data-lucide="circle-check" class="i-s ev-ok"></i>
            <i data-lucide="circle-x" class="i-s ev-fail"></i>
            <span>Oracles: Not run</span>
          </div>
          <div class="proof-actions">
            <button onclick="copyActiveDiff()" class="btn btn--quiet" title="Copy unified diff">
              <i data-lucide="copy" class="i-s"></i> Copy
            </button>
            <button onclick="rollbackAction()" id="btnRollback" disabled class="btn">
              <i data-lucide="rotate-ccw" class="i-s"></i> Rollback
            </button>
            <button onclick="applyProposalAction()" id="btnApply" disabled class="btn btn--pass" title="Apply with targeted checks (Ctrl+Enter)">
              <i data-lucide="check" class="i-s"></i> Apply <kbd>Ctrl+Enter</kbd>
            </button>
          </div>
        </div>
      </aside>
    </section>
"""


def render_help_panel() -> str:
    return """
    <section id="view-help" class="tab-view view hidden" role="tabpanel" aria-labelledby="tab-btn-help">
      <nav id="helpNav" class="queue help-nav" aria-label="Help documents"></nav>
      <div id="helpBody" class="help-body">
        <article id="helpDoc" class="copy help-doc"></article>
      </div>
    </section>
"""


def render_delegated_panel() -> str:
    return """
    <section id="view-delegated" class="tab-view view hidden" role="tabpanel" aria-labelledby="tab-btn-delegated">
      <div class="queue">
        <div class="pane-head">
          <h2 class="pane-title">Background queue</h2>
          <span class="pane-note" id="taskQueueSummary">Runs one task at a time</span>
        </div>
        <form id="taskQueueForm" onsubmit="submitQueuedTask(event)" class="queue-form">
          <div id="taskQueueRetryNote" class="queue-retry hidden" role="status"></div>
          <label class="label" for="taskQueueGoal">Task goal</label>
          <textarea id="taskQueueGoal" rows="3" class="input" placeholder="Describe one atomic coding task to delegate"></textarea>
          <label class="label" for="taskQueueFiles">Files</label>
          <input id="taskQueueFiles" type="text" class="input mono" placeholder="Files, comma-separated">
          <label class="label" for="taskQueueChecks">Checks</label>
          <input id="taskQueueChecks" type="text" class="input mono" placeholder="Checks, comma-separated commands">
          <label class="queue-check"><input id="taskQueueAllowTestEdits" type="checkbox"> Allow test edits (independent check required)</label>
          <label class="label" for="taskQueueProfile">Profile</label>
          <div class="queue-form-row">
            <input id="taskQueueProfile" type="text" class="input mono" placeholder="Profile (default)">
            <button type="submit" id="btnSubmitTask" class="btn btn--primary">Queue task</button>
            <button type="button" id="btnCancelTaskRetry" onclick="cancelTaskRetry()" class="btn hidden">Cancel retry</button>
          </div>
        </form>
        <div id="taskQueueList" class="queue-list"></div>
      </div>

      <div class="envelope-pane" id="delegatedPane" data-has-patch="false">
        <div class="envelope">
          <div class="envelope-top">
            <h2 class="pane-title">Task envelope</h2>
            <span class="tag" id="delegatedStatusTag">NO PROPOSAL</span>
          </div>
          <dl class="env-grid">
            <div>
              <dt class="label">Delegating host agent</dt>
              <dd id="delegatedAgent"><i data-lucide="bot" class="i-s"></i><span>&mdash;</span></dd>
            </div>
            <div>
              <dt class="label">Task ID</dt>
              <dd class="mono" id="delegatedTaskId">None</dd>
            </div>
            <div class="span2">
              <dt class="label">Goal</dt>
              <dd id="delegatedGoal">No delegated task selected.</dd>
            </div>
            <div>
              <dt class="label">Allowlisted files</dt>
              <dd class="mono" id="delegatedFiles">&mdash;</dd>
            </div>
            <div>
              <dt class="label">Targeted checks</dt>
              <dd class="mono" id="delegatedChecks">Not selected</dd>
            </div>
            <div>
              <dt class="label">Stage</dt>
              <dd id="delegatedStage">&mdash;</dd>
            </div>
            <div>
              <dt class="label">Backend</dt>
              <dd class="mono" id="delegatedBackend">&mdash;</dd>
            </div>
            <div>
              <dt class="label">Queue / slot</dt>
              <dd id="delegatedQueue">&mdash;</dd>
            </div>
            <div>
              <dt class="label">Outcome</dt>
              <dd class="mono" id="delegatedOutcome">&mdash;</dd>
            </div>
            <div>
              <dt class="label">Test edits</dt>
              <dd id="delegatedTestEdits">&mdash;</dd>
            </div>
            <div>
              <dt class="label">Redacted</dt>
              <dd class="mono" id="delegatedRedacted">&mdash;</dd>
            </div>
            <div class="span2">
              <dt class="label">Previous attempt</dt>
              <dd id="delegatedPrevious">&mdash;</dd>
            </div>
          </dl>
        </div>

        <div class="proof-head">
          <div class="proof-title">
            <i data-lucide="file-diff" class="i-s"></i>
            <span class="proof-file" id="delegatedFileName">No proposal selected</span>
            <span class="proof-stats" id="delegatedProposalLabel">Not applied</span>
          </div>
        </div>

        <div id="delegatedDiffContent" class="proof-body">
          <div class="diff-empty">Select an agent session in the sidebar to inspect its patch.</div>
        </div>

        <div class="proof-foot">
          <div class="evidence" id="delegatedEvidence" data-state="none">
            <i data-lucide="shield" class="i-s ev-none"></i>
            <i data-lucide="circle-dashed" class="i-s ev-wait"></i>
            <i data-lucide="shield-check" class="i-s ev-ok"></i>
            <i data-lucide="shield-alert" class="i-s ev-fail"></i>
            <span id="delegatedEvidenceTag">Evidence: Not run</span>
          </div>
          <div class="proof-actions">
            <button onclick="rollbackDelegatedAction()" id="btnDelegatedRollback" disabled class="btn">
              <i data-lucide="rotate-ccw" class="i-s"></i> Rollback
            </button>
            <button onclick="applyDelegatedAction()" id="btnDelegatedApply" disabled class="btn btn--pass" title="Apply with targeted checks (Ctrl+Enter)">
              <i data-lucide="check" class="i-s"></i> Apply proposal <kbd>Ctrl+Enter</kbd>
            </button>
          </div>
        </div>
      </div>
    </section>
"""


def render_modals() -> str:
    _HTML = """
  <div id="askModal" class="modal-dialog hidden" onclick="if(event.target===this)cancelAskDialog()">
    <div class="dialog" role="dialog" aria-modal="true" aria-labelledby="askModalTitle">
      <div class="dialog-head">
        <i data-lucide="help-circle" class="i"></i>
        <h3 id="askModalTitle">Confirmation</h3>
        <button onclick="cancelAskDialog()" class="btn btn--quiet icon-btn" aria-label="Close"><i data-lucide="x" class="i"></i></button>
      </div>
      <div class="dialog-body">
        <p id="askModalBody" class="field-help" style="margin-bottom: 12px;"></p>
        <div id="askModalInputContainer" class="field hidden">
          <input id="askModalInput" type="text" class="input mono" style="width: 100%;" onkeydown="if(event.key==='Enter'){event.preventDefault();confirmAskDialog();}">
        </div>
      </div>
      <div class="dialog-foot">
        <button onclick="cancelAskDialog()" class="btn" id="btnAskCancel">Cancel</button>
        <button onclick="confirmAskDialog()" class="btn btn--primary" id="btnAskConfirm">Confirm</button>
      </div>
    </div>
  </div>

  <div id="gpuModal" class="modal-dialog hidden" onclick="if(event.target===this)closeModals()">
    <div class="dialog" role="dialog" aria-modal="true" aria-labelledby="gpuModalTitle">
      <div class="dialog-head">
        <i data-lucide="hard-drive" class="i"></i>
        <h3 id="gpuModalTitle">GPU and VRAM</h3>
        <button onclick="closeModals()" class="btn btn--quiet icon-btn" aria-label="Close"><i data-lucide="x" class="i"></i></button>
      </div>
      <div class="dialog-body">
        <div class="kv">
          <div><span class="kv-title" id="gpuDeviceName">NVIDIA GPU</span><span class="tag">nvidia-smi</span></div>
          <div><span>VRAM usage</span><span class="num" id="gpuVramText">VRAM unavailable</span></div>
          <div class="gpu-bar"><div id="gpuVramBar" style="width: 0%"></div></div>
          <div><span>GPU load</span><span class="num" id="gpuLoadPct">&mdash;</span></div>
          <div><span>Temperature</span><span class="num" id="gpuTemp">&mdash;</span></div>
        </div>
        <div class="row-split">
          <button onclick="warmupActiveModel()" id="btnPreloadModel" class="btn">
            <i data-lucide="zap" class="i-s"></i> Preload model
          </button>
          <button onclick="unloadAllVram()" id="btnUnloadVram" class="btn btn--danger">
            <i data-lucide="power" class="i-s"></i> Eject all from VRAM
          </button>
        </div>
      </div>
      <div class="dialog-foot">
        <button onclick="closeModals()" class="btn">Done</button>
      </div>
    </div>
  </div>

  <div id="modelModal" class="modal-dialog hidden" onclick="if(event.target===this)closeModals()">
    <div class="dialog" role="dialog" aria-modal="true" aria-labelledby="modelModalTitle">
      <div class="dialog-head">
        <i data-lucide="cpu" class="i"></i>
        <h3 id="modelModalTitle">Model and profile</h3>
        <button onclick="closeModals()" class="btn btn--quiet icon-btn" aria-label="Close"><i data-lucide="x" class="i"></i></button>
      </div>
      <div class="dialog-body">
        <div class="field">
          <div class="field-top">
            <label class="label" for="modalProfileSelect">Active model profile</label>
            <button onclick="fetchAndPopulateModels()" id="btnRefreshModels" class="btn btn--quiet">
              <i data-lucide="refresh-cw" class="i-s"></i> <span>Refresh list</span>
            </button>
          </div>
          <select id="modalProfileSelect" onchange="changeProfile(this.value)" class="input mono">
            <option value="qwen2.5-coder">Loading discovered models&hellip;</option>
          </select>
        </div>

        <div class="field">
          <label class="label" for="modalCtxInput">Context window override (tokens, optional)</label>
          <input id="modalCtxInput" type="number" min="512" step="512" placeholder="Profile default" onchange="onCtxOverrideChange(this.value)" class="input mono">
          <div class="field-help">For llama-server models the backend restarts with the new -c on your next prompt. Use this when you hit "model context too small".</div>
        </div>

        <div class="kv">
          <div><span>Provider</span><span id="profProvider">ollama</span></div>
          <div><span>Context limit</span><span id="profCtx">8192 tokens</span></div>
          <div><span>Endpoint</span><span id="profEndpoint">&mdash;</span></div>
        </div>

        <div class="row-split">
          <button onclick="warmupActiveModel()" id="btnModalPreload" class="btn">
            <i data-lucide="zap" class="i-s"></i> <span>Load into VRAM</span>
          </button>
          <span class="status-line" id="labelModelLoadStatus"></span>
        </div>
      </div>
      <div class="dialog-foot">
        <button onclick="closeModals()" class="btn">Done</button>
      </div>
    </div>
  </div>

  <div id="serverModal" class="modal-dialog hidden" onclick="if(event.target===this)closeModals()">
    <div class="dialog" role="dialog" aria-modal="true" aria-labelledby="serverModalTitle">
      <div class="dialog-head">
        <i data-lucide="server" class="i"></i>
        <h3 id="serverModalTitle">Local inference servers</h3>
        <button onclick="closeModals()" class="btn btn--quiet icon-btn" aria-label="Close"><i data-lucide="x" class="i"></i></button>
      </div>
      <div class="dialog-body">
        <div class="engine">
          <div class="engine-name"><span class="dot" id="dotOllama"></span><span>Ollama engine</span><span class="mono status-line" id="ollamaEndpointLabel">&mdash;</span></div>
          <div class="engine-status" id="labelOllamaStatus">Checking&hellip;</div>
        </div>
        <div class="engine">
          <div class="engine-name"><span class="dot" id="dotLlama"></span><span>llama-server engine</span><span class="mono status-line" id="llamaEndpointLabel">&mdash;</span></div>
          <div class="engine-status" id="labelLlamaStatus">Checking&hellip;</div>
        </div>
        <p class="field-help">Servers start together with a model. Pick a model in Model and profile and press Load into VRAM; the matching engine starts automatically.</p>
      </div>
      <div class="dialog-foot">
        <button onclick="closeModals()" class="btn">Close</button>
      </div>
    </div>
  </div>

  <div id="settingsModal" class="modal-dialog hidden" onclick="if(event.target===this)closeModals()">
    <div class="dialog dialog--wide" role="dialog" aria-modal="true" aria-labelledby="settingsModalTitle">
      <div class="dialog-head">
        <i data-lucide="settings" class="i"></i>
        <h3 id="settingsModalTitle">Preferences and model registry</h3>
        <button onclick="closeModals()" class="btn btn--quiet icon-btn" aria-label="Close"><i data-lucide="x" class="i"></i></button>
      </div>
      <div class="dialog-body">
        <div class="section">
          <div class="section-title"><i data-lucide="palette" class="i-s"></i> Appearance & Theming</div>
          <div class="field-help">Choose system appearance, theme presets, or fine-tune custom surface and diff roles.</div>

          <div style="margin-top: 10px;">
            <div class="field-help" style="font-weight: 600; color: var(--text);">Color Scheme</div>
            <div class="theme-schemes">
%SCHEME_CARDS%
            </div>
          </div>

          <div style="margin-top: 12px;">
            <div class="field-help" style="font-weight: 600; color: var(--text);">Preset</div>
            <div class="preset-grid">
%PRESET_CARDS%
            </div>
          </div>

          <div id="customPaletteEditor" class="custom-palette-editor hidden">
            <div class="row-split">
              <span class="field-help" style="font-weight: 600; color: var(--text);">Custom Palette Roles</span>
              <button onclick="autoAdjustCustomBrightness()" class="btn btn--quiet btn--s" id="btnAutoAdjustBrightness" title="Adjust brightness to meet WCAG 4.5:1 text and 3:1 diff contrast">Adjust Brightness</button>
            </div>
            <div class="custom-palette-grid">
              <div style="display: flex; flex-direction: column; align-items: center; gap: 6px;">
                <canvas id="themeColorWheel" class="color-wheel-canvas" width="140" height="140"></canvas>
                <span class="field-help" style="font-size: 11px;">Hue / Saturation</span>
              </div>
              <div class="custom-palette-fields">
                <div class="color-row" data-role="surface_tint" onclick="selectCustomRole('surface_tint')" onfocusin="selectCustomRole('surface_tint')">
                  <label for="customColorSurface">Surface Tint</label>
                  <div style="display: flex; align-items: center; gap: 6px;">
                    <div id="boxColorSurface" class="color-preview-box"></div>
                    <input id="customColorSurface" type="text" class="input color-hex-input" maxlength="7" value="#0e1117" onchange="onCustomColorFieldChange('surface_tint', this.value)">
                  </div>
                </div>
                <div class="color-row" data-role="accent" onclick="selectCustomRole('accent')" onfocusin="selectCustomRole('accent')">
                  <label for="customColorAccent">Accent (Blue)</label>
                  <div style="display: flex; align-items: center; gap: 6px;">
                    <div id="boxColorAccent" class="color-preview-box"></div>
                    <input id="customColorAccent" type="text" class="input color-hex-input" maxlength="7" value="#8dbcdc" onchange="onCustomColorFieldChange('accent', this.value)">
                  </div>
                </div>
                <div class="color-row" data-role="diff_added" onclick="selectCustomRole('diff_added')" onfocusin="selectCustomRole('diff_added')">
                  <label for="customColorDiffAdd">Diff Added</label>
                  <div style="display: flex; align-items: center; gap: 6px;">
                    <div id="boxColorDiffAdd" class="color-preview-box"></div>
                    <input id="customColorDiffAdd" type="text" class="input color-hex-input" maxlength="7" value="#8dbcdc" onchange="onCustomColorFieldChange('diff_added', this.value)">
                  </div>
                </div>
                <div class="color-row" data-role="diff_removed" onclick="selectCustomRole('diff_removed')" onfocusin="selectCustomRole('diff_removed')">
                  <label for="customColorDiffDel">Diff Removed</label>
                  <div style="display: flex; align-items: center; gap: 6px;">
                    <div id="boxColorDiffDel" class="color-preview-box"></div>
                    <input id="customColorDiffDel" type="text" class="input color-hex-input" maxlength="7" value="#ec6a53" onchange="onCustomColorFieldChange('diff_removed', this.value)">
                  </div>
                </div>
              </div>
            </div>
            <div id="themeContrastWarning" class="contrast-warning hidden">
              <i data-lucide="alert-triangle" class="i-s"></i>
              <span>Low contrast detected. Click 'Adjust Brightness' before saving.</span>
            </div>
          </div>
        </div>

        <div class="section">
          <div class="row-split">
            <span class="section-title"><i data-lucide="search" class="i-s"></i> Universal Model Scanner</span>
            <button onclick="triggerModelScan(true)" id="btnDeepScan" class="btn btn--primary">Deep drive scan</button>
          </div>
          <p class="field-help">Scans all system drives for local GGUF models. Discovered models are saved to <code>~/.local_coding_agent/models.json</code> and never leave this machine.</p>
          <div class="queue-form-row">
            <input id="inputCustomDir" type="text" placeholder="Add a folder, e.g. D:/my_models" class="input mono">
            <button onclick="addCustomModelFolder()" class="btn"><i data-lucide="folder-plus" class="i-s"></i> Add</button>
          </div>
        </div>

        <div class="section">
          <div class="row-split">
            <div>
              <div class="section-title"><i data-lucide="stethoscope" class="i-s"></i> Doctor</div>
              <div class="field-help">Runs doctor --fix: syncs MCP configs and IDE skills.</div>
            </div>
            <button onclick="runDoctorCheck()" id="btnDoctor" class="btn">Run doctor</button>
          </div>
        </div>

        <div class="kv">
          <div><span class="kv-title">Workspace</span><span></span></div>
          <div><span>Path</span><span id="setWorkspacePath">.</span></div>
          <div><span>Harness core</span><span>v%VERSION%</span></div>
        </div>
      </div>
      <div class="dialog-foot">
        <button onclick="closeModals()" class="btn">Done</button>
      </div>
    </div>
  </div>
"""
    return _with_version(_HTML.replace("%SCHEME_CARDS%", _scheme_cards()).replace("%PRESET_CARDS%", _preset_cards()))


def render_toast() -> str:
    return """
  <div id="toast" class="toast" role="status" aria-live="polite" data-tone="info">
    <span class="toast-mark" aria-hidden="true"></span>
    <span id="toastText">Action completed</span>
  </div>
"""
