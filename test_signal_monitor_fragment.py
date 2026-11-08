"""
Test that the Signal Monitor fragment in dashboard.py:
  1. Defines _render_signal_monitor as an @st.fragment(run_every=4)
  2. Calls it inside `with tab_signal_monitor:`
  3. Has the same display fields as before (Time/Index/Action/Option Type/
     Strike/Option Instrument/Entry Premium/Confidence/Reason)

This is a static-source check (not a Streamlit runtime test) because
running Streamlit headlessly requires a real browser to verify the
auto-refresh behaviour. The runtime behaviour of @st.fragment(run_every=N)
is itself guaranteed by Streamlit's own test suite.
"""

import re
import sys
import os
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

DASHBOARD = Path(__file__).parent / "dashboard.py"
src = DASHBOARD.read_text(encoding="utf-8")

failures = []
def check(cond, msg):
    if cond:
        print(f"  PASS  {msg}")
    else:
        print(f"  FAIL  {msg}")
        failures.append(msg)

print("\n=== ISSUE 2: Signal Monitor auto-refresh fragment checks ===\n")

# 1. The fragment decorator is present
check(
    re.search(r"@st\.fragment\(\s*run_every\s*=\s*4\s*\)", src) is not None,
    "@st.fragment(run_every=4) decorator exists",
)

# 2. The fragment function is defined
check(
    "def _render_signal_monitor():" in src,
    "_render_signal_monitor() function is defined",
)

# 3. The body function is defined (separated so errors don't kill the loop)
check(
    "def _render_signal_monitor_body():" in src,
    "_render_signal_monitor_body() function is defined (isolates errors)",
)

# 4. The function is called inside the tab
check(
    re.search(r"with tab_signal_monitor:\s*\n\s*_render_signal_monitor\(\)", src) is not None,
    "_render_signal_monitor() is called inside `with tab_signal_monitor:`",
)

# 5. The try/except in _render_signal_monitor guards against crashes
check(
    re.search(r"def _render_signal_monitor\(\):\s*\n\s*try:\s*\n\s*_render_signal_monitor_body\(\)\s*\n\s*except Exception as exc:", src, re.DOTALL) is not None,
    "fragment wraps body in try/except so a failed poll never stops the loop",
)

# 6. All required display fields are still present in the table
required_fields = [
    '"Time":',
    '"Index":',
    '"Action":',
    '"Option Type":',
    '"Strike":',
    '"Option Instrument":',
    '"Entry Premium":',
    '"Confidence":',
    '"Reason":',
]
for field in required_fields:
    check(field in src, f"table still includes {field} column")

# 7. Latest Real Signal card still present
check(
    'st.subheader("Latest Real Signal")' in src,
    "Latest Real Signal card still present",
)

# 8. The auto-refresh hint is shown to the user
check(
    "Auto-refreshing every 4s" in src,
    "user-visible 'Auto-refreshing every 4s' hint added to LIVE mode banner",
)

# 9. No new API endpoint was created (we reuse safe_read_csv + DECISION_LOG_CSV)
check(
    "safe_read_csv(DECISION_LOG_CSV)" in src,
    "reuses existing safe_read_csv(DECISION_LOG_CSV) -- no new API endpoint",
)

# 10. No new state was added (no st.session_state for signal rows)
check(
    "st.session_state" not in src.split("_render_signal_monitor_body")[1].split("with tab_signal_monitor")[0],
    "no st.session_state introduced inside the fragment (rows always rebuilt from disk)",
)

if failures:
    print(f"\n{len(failures)} CHECK(S) FAILED:")
    for f in failures:
        print(f"  - {f}")
    sys.exit(1)
else:
    print("\nAll Signal Monitor fragment checks PASSED.\n")
