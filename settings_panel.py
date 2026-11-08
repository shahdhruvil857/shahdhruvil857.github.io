"""
One-page Settings panel with server-side credential configuration
rendered inside the Streamlit dashboard. Import and call render_settings_panel()
from dashboard.py.

Design notes:
- Broker/AI credentials are server-side only in secure_credentials.py.
- No access-token/API-key/PIN/TOTP fields are rendered in the frontend.
- Upstox tokens are generated automatically and held in process memory.
"""

import streamlit as st

from gemini_engine import test_gemini_api
from token_manager import ensure_token, validate_token, get_last_auth_error

from settings_store import (
    load_sideways_scalping, save_sideways_scalping,
    load_risk_management, save_risk_management, RISK_MANAGEMENT_DEFAULTS,
    load_ntfy_settings, save_ntfy_settings, NTFY_DEFAULTS,
)

_CSS = """
<style>
.settings-card {
    background: linear-gradient(135deg, #12181f 0%, #1a2230 100%);
    border: 1px solid #2a3444;
    border-radius: 16px;
    padding: 28px 30px 22px 30px;
    margin-bottom: 28px;
    box-shadow: 0 8px 24px rgba(0,0,0,0.25);
}
.settings-card h2 {
    margin-top: 0;
    margin-bottom: 4px;
    font-size: 1.4rem;
    color: #f2f5f9;
}
.settings-sub {
    color: #8b97a8;
    font-size: 0.92rem;
    margin-bottom: 22px;
}
.cred-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    background: #0f151c;
    border: 1px solid #232d3a;
    border-radius: 10px;
    padding: 10px 16px;
    margin-bottom: 14px;
}
.cred-label {
    font-weight: 600;
    color: #d8dee8;
    font-size: 0.95rem;
}
.cred-preview {
    font-family: "SFMono-Regular", Consolas, monospace;
    color: #7fd3a3;
    font-size: 0.88rem;
}
.badge {
    display: inline-block;
    padding: 3px 10px;
    border-radius: 999px;
    font-size: 0.75rem;
    font-weight: 600;
    letter-spacing: 0.02em;
}
.badge-ok {
    background: rgba(52, 199, 89, 0.15);
    color: #34c759;
    border: 1px solid rgba(52, 199, 89, 0.35);
}
.badge-missing {
    background: rgba(255, 149, 0, 0.15);
    color: #ff9f0a;
    border: 1px solid rgba(255, 149, 0, 0.35);
}
</style>
"""


def _status_badge(is_set: bool) -> str:
    if is_set:
        return '<span class="badge badge-ok">● Configured</span>'
    return '<span class="badge badge-missing">● Not set</span>'


def render_settings_panel():
    st.markdown(_CSS, unsafe_allow_html=True)
    st.markdown('<div class="settings-card">', unsafe_allow_html=True)
    st.markdown(
        """
        <h2>🔐 API Connections</h2>
        <div class="settings-sub">
            Upstox and Gemini credentials are configured in the server-side
            <code>secure_credentials.py</code> file. They are not entered, stored,
            or displayed in the Streamlit frontend. Upstox access tokens are generated
            automatically from the configured TOTP secret.
        </div>
        """,
        unsafe_allow_html=True,
    )

    # ------------------------------------------------------------
    # UPSTOX CONNECTION STATUS
    # ------------------------------------------------------------
    # Verify the real broker connection (not merely whether credentials exist).
    # Cache the result briefly so Streamlit reruns do not hammer the Upstox API.
    if "upstox_connection_status" not in st.session_state:
        st.session_state["upstox_connection_status"] = None

    if "upstox_status_checked_at" not in st.session_state:
        st.session_state["upstox_status_checked_at"] = 0.0

    import time as _time
    _status_age = _time.time() - float(st.session_state["upstox_status_checked_at"])

    if _status_age > 60 or st.session_state["upstox_connection_status"] is None:
        try:
            token = ensure_token()
            connected = bool(token) and validate_token()
            st.session_state["upstox_connection_status"] = connected
        except Exception as exc:
            st.session_state["upstox_connection_status"] = False
            st.session_state["upstox_connection_error"] = str(exc)
        else:
            st.session_state["upstox_connection_error"] = get_last_auth_error()
        st.session_state["upstox_status_checked_at"] = _time.time()

    if st.session_state["upstox_connection_status"]:
        st.success("🟢 Upstox Connected — API authentication verified successfully.")
    else:
        st.error("🔴 Upstox Not Connected — automatic authentication could not be verified.")
        _auth_error = st.session_state.get("upstox_connection_error") or get_last_auth_error()
        if _auth_error:
            st.caption(f"Diagnostic: {_auth_error}")

    if st.button("🔄 Check Upstox Connection", key="check_upstox_connection", width="stretch"):
        with st.spinner("Verifying Upstox connection..."):
            try:
                token = ensure_token(force=True)
                connected = bool(token) and validate_token()
                st.session_state["upstox_connection_status"] = connected
                st.session_state["upstox_connection_error"] = get_last_auth_error()
                st.session_state["upstox_status_checked_at"] = _time.time()
                if connected:
                    st.success("🟢 Upstox Connected — authentication and API validation successful.")
                else:
                    st.error("🔴 Upstox Not Connected — API validation failed.")
            except Exception as exc:
                st.session_state["upstox_connection_status"] = False
                st.session_state["upstox_connection_error"] = str(exc)
                st.session_state["upstox_status_checked_at"] = _time.time()
                st.error(f"🔴 Upstox connection failed: {exc}")

    st.info("Gemini: two server-side API keys rotate sequentially after 18 API calls per key.")

    # ------------------------------------------------------------
    # GEMINI CONNECTION TEST
    # ------------------------------------------------------------
    st.markdown("#### 🧪 Test Gemini API connection")
    st.caption("Sends a tiny non-trading request to Google. It does not use market data or place orders.")
    if st.button("Test Gemini API", key="test_gemini_api", width="stretch"):
        with st.spinner("Testing Gemini API..."):
            result = test_gemini_api()
        if result.get("ok"):
            st.success(f"Gemini API is working — {result.get('model')} returned: {result.get('response')}")
        else:
            st.error(result.get("error", "Gemini API test failed."))
            if result.get("http_status"):
                st.caption(f"HTTP status: {result['http_status']} · stage: {result.get('stage', 'unknown')}")

    st.markdown("</div>", unsafe_allow_html=True)


def render_ntfy_topic_field():
    """Render a compact single-field ntfy topic/key control for the main dashboard."""
    ncfg = load_ntfy_settings()
    st.markdown("""
    <style>
    .ntfy-mini-card {
        border: 1px solid rgba(103,169,255,.18);
        border-radius: 20px;
        padding: 18px 22px 16px;
        background: linear-gradient(145deg, rgba(18,29,45,.96), rgba(9,15,25,.98));
        box-shadow: 0 16px 40px rgba(0,0,0,.18);
        margin-top: 10px;
    }
    .ntfy-mini-title { font-size: 1.02rem; font-weight: 900; color: #f4f7fb; margin-bottom: 4px; }
    .ntfy-mini-sub { color: #8492a7; font-size: .80rem; margin-bottom: 12px; }
    </style>
    """, unsafe_allow_html=True)

    st.markdown(
        '<div class="ntfy-mini-card">'
        '<div class="ntfy-mini-title">🔔 ntfy Notifications</div>'
        '<div class="ntfy-mini-sub">Enter your ntfy topic/key. Trade entry and exit alerts will use this topic.</div>'
        '</div>',
        unsafe_allow_html=True,
    )

    with st.form("trade_master_ntfy_topic_form", clear_on_submit=False):
        topic = st.text_input(
            "ntfy Topic / Key",
            value=ncfg.get("topic", ""),
            type="password",
            placeholder="Enter your ntfy topic/key",
            help="Enter the ntfy topic you subscribed to on your phone.",
        )
        saved = st.form_submit_button("💾 SAVE NTFY", width="stretch", type="primary")
        if saved:
            try:
                save_ntfy_settings(
                    enabled=bool(topic.strip()),
                    server=ncfg.get("server") or NTFY_DEFAULTS["server"],
                    topic=topic.strip(),
                )
                st.success("ntfy notification topic saved.")
                st.rerun()
            except Exception as e:
                st.error(f"Could not save ntfy topic: {e}")


# ============================================================
# Sideways Scalping — optional mean-reversion strategy panel
# ============================================================
def render_sideways_scalping_panel():
    """
    Renders the Sideways Scalping toggle + 10 user-configurable parameters.
    All values are persisted to .env via settings_store.save_sideways_scalping,
    and take effect on the next bot start (config.py reads them at import).
    """
    st.markdown(_CSS, unsafe_allow_html=True)
    params = load_sideways_scalping()

    st.markdown('<div class="settings-card">', unsafe_allow_html=True)
    st.markdown(
        """
        <h2>🎯 Sideways Scalping (optional)</h2>
        <div class="settings-sub">
            A mean-reversion strategy that runs <b>only in sideways markets</b>
            (ADX &lt; threshold). When enabled, it takes over <i>only</i> when the
            existing strategy would have WAIT-ed and no position is open — your
            existing entries, exits, alerts, plots, and toggles are <b>unchanged</b>.
            Trades flow through the same risk management + execution + logging path
            as AI-validated trades. Default is <b>OFF</b>.
        </div>
        """,
        unsafe_allow_html=True,
    )

    # ---- Toggle ----
    enabled_now = bool(params["enabled"])
    new_enabled = st.toggle(
        "Enable Sideways Scalping",
        value=enabled_now,
        help="When ON, the strategy evaluates every candle close (when no position "
             "is open and the local score would otherwise WAIT). When OFF, this "
             "strategy is never invoked — the existing behaviour is fully preserved.",
    )
    if new_enabled != enabled_now:
        try:
            save_sideways_scalping(enabled=new_enabled)
            st.success(f"Sideways Scalping {'enabled' if new_enabled else 'disabled'}. "
                       f"Restart the bot (Bot Control tab) to apply.")
            st.rerun()
        except PermissionError as e:
            st.error(f"Could not save to .env: {e}. The file may be locked by OneDrive sync "
                     f"or antivirus. Try again in a moment, or move the project out of OneDrive.")
        except Exception as e:
            st.error(f"Could not save settings: {e}")

    st.markdown(
        f'<div class="cred-row"><div class="cred-label">Strategy status</div>'
        f'{_status_badge(new_enabled)}</div>',
        unsafe_allow_html=True,
    )

    # ---- Parameters ----
    with st.form("sideways_scalping_form", clear_on_submit=False):
        st.markdown("#### Market Filter")
        c1, c2 = st.columns(2)
        adx_length = c1.number_input(
            "ADX Length", min_value=5, max_value=50,
            value=int(params["adx_length"]), step=1,
            help="Number of candles used to compute ADX. Higher = smoother but laggier.",
        )
        adx_threshold = c2.number_input(
            "ADX Threshold (sideways cutoff)", min_value=5.0, max_value=50.0,
            value=float(params["adx_threshold"]), step=1.0,
            help="Only trade when ADX < this value. Lower = stricter sideways filter.",
        )

        st.markdown("#### Entry Conditions")
        c3, c4, c5 = st.columns(3)
        vwap_distance = c3.number_input(
            "VWAP Distance (points)", min_value=0.0, max_value=500.0,
            value=float(params["vwap_distance"]), step=1.0,
            help="Price must be at least this many points away from VWAP (above for sells, "
                 "below for buys) before the strategy can fire.",
        )
        rsi_length = c4.number_input(
            "RSI Length", min_value=2, max_value=50,
            value=int(params["rsi_length"]), step=1,
        )
        # RSI buy/sell levels shown side by side
        rsi_buy_level = c5.number_input(
            "RSI Buy Level (oversold)", min_value=1.0, max_value=99.0,
            value=float(params["rsi_buy_level"]), step=1.0,
            help="Buy (CALL) only fires when RSI < this value.",
        )
        rsi_sell_level = c5.number_input(
            "RSI Sell Level (overbought)", min_value=1.0, max_value=99.0,
            value=float(params["rsi_sell_level"]), step=1.0,
            help="Sell (PUT) only fires when RSI > this value.",
        )

        st.markdown("#### Strategy Exit Management")
        st.caption(
            "Stop Loss and T1/T2/T3 are calculated automatically by the strategy from "
            "live option premium, volatility, structure, delta/IV and option-chain data. "
            "They are not user-editable. T1/T2 protect the position; T3 is the final target. "
            "An open trade closes only on its strategy SL or final T3 target."
        )

        st.markdown("#### Risk Management")
        c8, c9 = st.columns(2)
        max_trades_per_day = c8.number_input(
            "Max Trades Per Day", min_value=0, max_value=1000,
            value=int(params["max_trades_per_day"]), step=1,
            help="0 = unlimited trade count. Quality, technical, liquidity and risk gates still apply.",
        )
        daily_loss_limit = c9.number_input(
            "Daily Loss Limit (₹)", min_value=0.0, max_value=1000000.0,
            value=float(params["daily_loss_limit"]), step=100.0,
            help="Strategy halts when realized daily loss reaches this ₹ amount. "
                 "0 = fall back to the global MAX_DAILY_LOSS_PCT% of capital.",
        )

        col_save, col_reset = st.columns([1, 1])
        saved = col_save.form_submit_button("💾 Save parameters", type="primary")
        reset = col_reset.form_submit_button("↩️ Reset to defaults")

        if saved:
            # Sanity checks
            errors = []
            if rsi_buy_level >= rsi_sell_level:
                errors.append(f"RSI Buy Level ({rsi_buy_level}) must be less than RSI Sell Level ({rsi_sell_level}).")
            if errors:
                for e in errors:
                    st.error(e)
                st.warning("Parameters NOT saved — fix the errors above and click Save again.")
            else:
                try:
                    save_sideways_scalping(
                        enabled=new_enabled,
                        adx_length=int(adx_length),
                        adx_threshold=float(adx_threshold),
                        vwap_distance=float(vwap_distance),
                        rsi_length=int(rsi_length),
                        rsi_buy_level=float(rsi_buy_level),
                        rsi_sell_level=float(rsi_sell_level),
                        max_trades_per_day=int(max_trades_per_day),
                        daily_loss_limit=float(daily_loss_limit),
                    )
                    st.success("Saved. Restart the bot (Bot Control tab) to apply the new values.")
                    st.rerun()
                except PermissionError as e:
                    st.error(f"Could not save to .env: {e}. The file may be locked by OneDrive "
                             f"sync or antivirus. Try again in a moment, or move the project out "
                             f"of OneDrive.")
                except Exception as e:
                    st.error(f"Could not save settings: {e}")

        if reset:
            try:
                from settings_store import SIDEWAYS_SCALPING_DEFAULTS
                save_sideways_scalping(**SIDEWAYS_SCALPING_DEFAULTS)
                st.info("Reset to defaults. Restart the bot to apply.")
                st.rerun()
            except PermissionError as e:
                st.error(f"Could not reset .env: {e}. The file may be locked by OneDrive sync "
                         f"or antivirus.")
            except Exception as e:
                st.error(f"Could not reset settings: {e}")

    st.markdown("</div>", unsafe_allow_html=True)


# ============================================================
# Global Risk Management — editable from the dashboard
# ============================================================
def render_risk_management_panel():
    """
    Renders the Global Risk Management parameters (max risk/trade %, hard
    rupee loss ceiling, min reward:risk ratio, daily loss cap, max trades/day,
    enforce-%-cap toggle).

    IMPORTANT: these values are saved to .env via settings_store.save_risk_management
    and read LIVE (no caching) by risk_management.py on every single trade
    evaluation. Whatever is set here on the dashboard is what the bot actually
    enforces -- NOT the hardcoded defaults in config.py. Those defaults are only
    used as a fallback until you save something here for the first time. No
    restart is needed -- a change here applies to the very next trade check.
    """
    st.markdown(_CSS, unsafe_allow_html=True)
    rp = load_risk_management()

    st.markdown('<div class="settings-card">', unsafe_allow_html=True)
    st.markdown(
        """
        <h2>⚖️ Global Risk Management</h2>
        <div class="settings-sub">
            These limits are enforced on every trade, across NIFTY/BANKNIFTY/SENSEX
            combined. <b>Values saved here take effect immediately on the next trade
            check</b> — they override the hardcoded defaults in <code>config.py</code>,
            not the other way around.
        </div>
        """,
        unsafe_allow_html=True,
    )

    with st.form("risk_management_form", clear_on_submit=False):
        c1, c2 = st.columns(2)
        max_risk_per_trade_pct = c1.number_input(
            "Max Risk Per Trade (%, normal mode)", min_value=0.1, max_value=50.0,
            value=float(rp["max_risk_per_trade_pct"]), step=0.5,
            help="% of current capital allowed to be risked on a single trade when "
                 "Scalp Mode (Bot Control tab) is OFF. Only binding when "
                 "'Enforce Risk % Cap' below is ON.",
        )
        scalp_risk_per_trade_pct = c2.number_input(
            "Scalp Risk Per Trade (%)", min_value=0.1, max_value=50.0,
            value=float(rp["scalp_risk_per_trade_pct"]), step=0.5,
            help="% of current capital risked per trade when Scalp Mode (Bot Control "
                 "tab) is ON -- this is the default mode, and the one actually driving "
                 "the risk-per-lot check most of the time. Usually kept lower than the "
                 "normal-mode % above since scalp mode trades more often.",
        )

        c3, c4 = st.columns(2)
        max_loss_per_trade_rupees = c3.number_input(
            "Max Loss Per Trade (₹, normal mode)", min_value=50.0, max_value=1000000.0,
            value=float(rp["max_loss_per_trade_rupees"]), step=50.0,
            help="Hard rupee ceiling on a single trade's risk when Scalp Mode is OFF. "
                 "ALWAYS enforced, independent of the 'Enforce Risk % Cap' toggle below "
                 "-- controlled losses first.",
        )
        scalp_max_loss_per_trade_rupees = c4.number_input(
            "Max Loss Per Trade (₹, scalp mode)", min_value=50.0, max_value=1000000.0,
            value=float(rp["scalp_max_loss_per_trade_rupees"]), step=50.0,
            help="Hard rupee ceiling on a single trade's risk when Scalp Mode (Bot "
                 "Control tab) is ON -- this is the one actually enforced most of the "
                 "time, since scalp mode is the default.",
        )

        c3b, c4b = st.columns(2)
        min_reward_risk_ratio = c3b.number_input(
            "Min Reward:Risk Ratio (normal mode)", min_value=0.1, max_value=10.0,
            value=float(rp["min_reward_risk_ratio"]), step=0.1,
            help="Reject a trade if (target − entry) is less than this multiple "
                 "of (entry − stop-loss), when Scalp Mode is OFF.",
        )
        scalp_min_reward_risk_ratio = c4b.number_input(
            "Min Reward:Risk Ratio (scalp mode)", min_value=0.1, max_value=10.0,
            value=float(rp["scalp_min_reward_risk_ratio"]), step=0.1,
            help="Same check, but the value used when Scalp Mode is ON.",
        )

        c5, c6 = st.columns(2)
        max_daily_loss_pct = c5.number_input(
            "Max Daily Loss (%, normal mode)", min_value=0.5, max_value=100.0,
            value=float(rp["max_daily_loss_pct"]), step=0.5,
            help="Combined realized loss cap across all indices for the day when "
                 "Scalp Mode is OFF. Trading halts for the rest of the day once hit.",
        )
        scalp_max_daily_loss_pct = c6.number_input(
            "Max Daily Loss (%, scalp mode)", min_value=0.5, max_value=100.0,
            value=float(rp["scalp_max_daily_loss_pct"]), step=0.5,
            help="Same cap, but the value used when Scalp Mode is ON.",
        )

        c5b, c6b = st.columns(2)
        max_trades_per_day = c5b.number_input(
            "Max Trades Per Day (normal mode)", min_value=0, max_value=1000,
            value=int(rp["max_trades_per_day"]), step=1,
            help="0 = unlimited trade count. Quality, confidence, liquidity, risk, daily-loss and other safety gates still apply.",
        )
        scalp_max_trades_per_day = c6b.number_input(
            "Max Trades Per Day (scalp mode)", min_value=0, max_value=1000,
            value=int(rp["scalp_max_trades_per_day"]), step=1,
            help="0 = unlimited trade count. Quality, confidence, liquidity, risk, daily-loss and other safety gates still apply.",
        )

        c7, c8 = st.columns(2)
        daily_target_amount = c7.number_input(
            "Today's Targeted Amount (₹) — fallback only", min_value=0.0, max_value=1000000.0,
            value=float(rp["daily_target_amount"]), step=100.0,
            help="Compound Target Mode is ON in this build: the bot ignores this fixed rupee field and calculates two sequential 3% NET targets from the day's opening capital. "
                 "Stage 1 = 3% of opening capital; Stage 2 = 3% of the capital after Stage 1; brokerage/fees are then added to the gross requirement. "
                 "This fixed amount is only used if COMPOUND_DAILY_TARGET_ENABLED is turned off. Once the dynamic NET target is reached, the bot force-closes open positions and stops for the day. "
                 "positions, same figure as the Overview page's 'Total Live P&L' card) "
                 "reaches this amount, the bot force-closes every open position at the "
                 "current price and then STOPS ITSELF for the day -- not just new "
                 "entries, the whole running bot process turns off. Checked on every "
                 "live tick plus once a second. Set to 0 to disable (no auto-stop on "
                 "profit).",
        )
        st.caption("🎯 **Active target mode:** 2-stage compounding — 3% of opening capital, then 3% of the updated capital (6.09% total NET for two stages). The bot waits for high-confidence setups; it never creates trades just to hit the target.")

        daily_max_loss_amount = c8.number_input(
            "Today's Max Loss Amount (₹)", min_value=0.0, max_value=1000000.0,
            value=float(rp["daily_max_loss_amount"]), step=100.0,
            help="Once today's TOTAL LIVE P&L (realized + unrealized on any open "
                 "positions, same figure as the Overview page's 'Total Live P&L' card) "
                 "reaches this loss, the bot force-closes every open position at the "
                 "current price and then STOPS ITSELF for the day -- not just new "
                 "entries, the whole running bot process turns off. Checked on every "
                 "live tick plus once a second. Set to 0 to disable (no auto-stop on "
                 "loss).",
        )

        enforce_risk_pct_cap = st.checkbox(
            "Enforce Risk % Cap",
            value=bool(rp["enforce_risk_pct_cap"]),
            help="When ON, a trade is also rejected if risk-per-lot exceeds the "
                 "Max Risk Per Trade % above (in addition to the always-on ₹ ceiling). "
                 "When OFF, lot sizing falls back to whatever capital can afford, "
                 "with only the ₹ ceiling enforced.",
        )

        col_save, col_reset = st.columns([1, 1])
        saved = col_save.form_submit_button("💾 Save risk settings", type="primary")
        reset = col_reset.form_submit_button("↩️ Reset to defaults")

        if saved:
            errors = []
            if max_loss_per_trade_rupees <= 0:
                errors.append("Max Loss Per Trade (₹, normal mode) must be > 0.")
            if scalp_max_loss_per_trade_rupees <= 0:
                errors.append("Max Loss Per Trade (₹, scalp mode) must be > 0.")
            if min_reward_risk_ratio <= 0:
                errors.append("Min Reward:Risk Ratio (normal mode) must be > 0.")
            if scalp_min_reward_risk_ratio <= 0:
                errors.append("Min Reward:Risk Ratio (scalp mode) must be > 0.")
            if errors:
                for e in errors:
                    st.error(e)
                st.warning("Risk settings NOT saved — fix the errors above and click Save again.")
            else:
                try:
                    save_risk_management(
                        max_risk_per_trade_pct=float(max_risk_per_trade_pct),
                        scalp_risk_per_trade_pct=float(scalp_risk_per_trade_pct),
                        max_loss_per_trade_rupees=float(max_loss_per_trade_rupees),
                        scalp_max_loss_per_trade_rupees=float(scalp_max_loss_per_trade_rupees),
                        min_reward_risk_ratio=float(min_reward_risk_ratio),
                        scalp_min_reward_risk_ratio=float(scalp_min_reward_risk_ratio),
                        max_daily_loss_pct=float(max_daily_loss_pct),
                        scalp_max_daily_loss_pct=float(scalp_max_daily_loss_pct),
                        max_trades_per_day=int(max_trades_per_day),
                        scalp_max_trades_per_day=int(scalp_max_trades_per_day),
                        enforce_risk_pct_cap=bool(enforce_risk_pct_cap),
                        daily_target_amount=float(daily_target_amount),
                        daily_max_loss_amount=float(daily_max_loss_amount),
                    )
                    st.success("Saved. These limits apply starting with the very next trade check "
                               "— no restart needed.")
                    st.rerun()
                except PermissionError as e:
                    st.error(f"Could not save to .env: {e}. The file may be locked by OneDrive "
                             f"sync or antivirus. Try again in a moment, or move the project out "
                             f"of OneDrive.")
                except Exception as e:
                    st.error(f"Could not save risk settings: {e}")

        if reset:
            try:
                save_risk_management(**RISK_MANAGEMENT_DEFAULTS)
                st.info("Reset to defaults.")
                st.rerun()
            except PermissionError as e:
                st.error(f"Could not reset .env: {e}. The file may be locked by OneDrive sync "
                         f"or antivirus.")
            except Exception as e:
                st.error(f"Could not reset risk settings: {e}")

    st.markdown("</div>", unsafe_allow_html=True)


# ============================================================
# ntfy.sh Push Notifications — editable from the dashboard
# ============================================================
def render_ntfy_panel():
    """
    Renders the ntfy.sh push notification settings: server, topic, optional
    auth token, and per-event toggles (trade entry, trade exit, order
    rejected, trading halted).

    Values are saved to .env via settings_store.save_ntfy_settings and read
    LIVE (no caching) by ntfy_notifier.py on every send -- a change here
    applies to the very next notification, no restart needed.

    Get a topic at https://ntfy.sh (pick any unguessable name, e.g.
    "krish-tttttt-a1b2c3") and subscribe to it in the ntfy app on your phone.
    """
    st.markdown(_CSS, unsafe_allow_html=True)
    ncfg = load_ntfy_settings()

    st.markdown('<div class="settings-card">', unsafe_allow_html=True)
    st.markdown(
        """
        <h2>🔔 Push Notifications (ntfy)</h2>
        <div class="settings-sub">
            Get a push notification on your phone/desktop for trade entries, exits,
            rejections, and trading-halt events. Uses <a href="https://ntfy.sh"
            target="_blank" style="color:#7aa2f7;">ntfy.sh</a> (free, no account
            needed) or your own self-hosted ntfy server. Pick any unguessable topic
            name and subscribe to it in the ntfy app.
        </div>
        """,
        unsafe_allow_html=True,
    )

    with st.form("ntfy_settings_form", clear_on_submit=False):
        enabled = st.checkbox(
            "Enable push notifications", value=bool(ncfg["enabled"]),
            help="Master switch. When OFF, no notifications are sent regardless of "
                 "the toggles below.",
        )

        c1, c2 = st.columns(2)
        server = c1.text_input(
            "ntfy Server", value=ncfg["server"],
            help="Use https://ntfy.sh (default, free) or your own self-hosted "
                 "ntfy server URL.",
        )
        topic = c2.text_input(
            "Topic", value=ncfg["topic"], placeholder="e.g. krish-tttttt-a1b2c3",
            help="Pick any unguessable topic name -- anyone who knows it can read "
                 "your notifications, so avoid something guessable like 'trading'.",
        )
        auth_token = st.text_input(
            "Auth Token (optional)", value=ncfg["auth_token"], type="password",
            help="Only needed if your topic is access-controlled (self-hosted "
                 "server or a reserved ntfy.sh topic). Leave blank for a normal "
                 "public ntfy.sh topic.",
        )

        st.markdown("**Notify me when:**")
        e1, e2 = st.columns(2)
        notify_entry = e1.checkbox("Trade entry (BUY/SELL filled)", value=bool(ncfg["notify_entry"]))
        notify_exit = e2.checkbox("Trade exit (position closed)", value=bool(ncfg["notify_exit"]))
        e3, e4 = st.columns(2)
        notify_reject = e3.checkbox("Order rejected by risk management", value=bool(ncfg["notify_reject"]))
        notify_halt = e4.checkbox("Trading halted (daily loss / max trades)", value=bool(ncfg["notify_halt"]))

        col_save, col_test, col_reset = st.columns([1, 1, 1])
        saved = col_save.form_submit_button("💾 Save notification settings", type="primary")
        test = col_test.form_submit_button("📨 Send test notification")
        reset = col_reset.form_submit_button("↩️ Reset to defaults")

        if saved:
            if enabled and not topic.strip():
                st.error("Enter a topic name before enabling notifications.")
            else:
                try:
                    save_ntfy_settings(
                        enabled=bool(enabled),
                        server=server.strip() or NTFY_DEFAULTS["server"],
                        topic=topic.strip(),
                        auth_token=auth_token.strip(),
                        notify_entry=bool(notify_entry),
                        notify_exit=bool(notify_exit),
                        notify_reject=bool(notify_reject),
                        notify_halt=bool(notify_halt),
                    )
                    st.success("Saved. Takes effect on the very next notification -- no restart needed.")
                    st.rerun()
                except PermissionError as e:
                    st.error(f"Could not save to .env: {e}. The file may be locked by OneDrive "
                             f"sync or antivirus. Try again in a moment.")
                except Exception as e:
                    st.error(f"Could not save notification settings: {e}")

        if test:
            if not topic.strip():
                st.error("Enter a topic name first.")
            else:
                try:
                    # Save first so the test uses whatever's currently in the form,
                    # even if the user hasn't clicked "Save" yet.
                    save_ntfy_settings(
                        enabled=True, server=server.strip() or NTFY_DEFAULTS["server"],
                        topic=topic.strip(), auth_token=auth_token.strip(),
                    )
                    from ntfy_notifier import send_ntfy
                    ok = send_ntfy("test", "Trade Master test notification",
                                    "If you can see this, ntfy is set up correctly.",
                                    priority="default", tags=["white_check_mark"])
                    if ok:
                        st.success("Test notification sent -- check your phone/ntfy app.")
                    else:
                        st.error("Test notification failed to send -- check server/topic/auth token, "
                                 f"and see {ncfg.get('server', '')} logs or failed_notifications.csv.")
                except Exception as e:
                    st.error(f"Could not send test notification: {e}")

        if reset:
            try:
                save_ntfy_settings(**NTFY_DEFAULTS)
                st.info("Reset to defaults.")
                st.rerun()
            except PermissionError as e:
                st.error(f"Could not reset .env: {e}. The file may be locked by OneDrive sync "
                         f"or antivirus.")
            except Exception as e:
                st.error(f"Could not reset notification settings: {e}")

    st.markdown("</div>", unsafe_allow_html=True)



# ============================================================
# Compact API credential card for the main Trade Master dashboard
# ============================================================
def render_credentials_panel():
    """Backward-compatible dashboard entry point: GEMINI + Upstox only."""
    return render_settings_panel()
