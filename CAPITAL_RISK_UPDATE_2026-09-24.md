
## Capital / first-trade risk update — 2026-09-24
- Starting capital in `capital.csv`: ₹25,000.
- Default starting capital: ₹25,000 (used only if `capital.csv` is missing).
- First trade has a ₹600 maximum rupee risk budget when no prior profitable trade recovery anchor exists.
- After a profitable trade, the existing profit-recovery rule remains: that trade's NET profit becomes the next trade's recovery risk budget.
- The ₹600 value is a maximum loss/risk budget, not a guarantee that the option premium SL will be exactly ₹600 away; actual SL distance is calculated from the selected lot size and live entry price so the total risk stays within the budget.
