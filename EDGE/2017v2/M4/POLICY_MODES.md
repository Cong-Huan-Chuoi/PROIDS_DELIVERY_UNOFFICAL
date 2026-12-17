# M4 Policy Modes

- `m4.policy.decision_mode`: `auto` (P, default), `risk_only` (R), or `latency_only` (L).
- `m4.force_route`: `auto` (default), `edge`, or `cloud`.
- Weights: `lambda_r` (risk, default 1.0), `lambda_t` (latency), `lambda_b` (transmitted bytes).
- Resolution precedence for each mode: CLI argument > environment > YAML > default.
- CLI: `--decision-mode {auto,risk_only,latency_only}` and `--force-route {auto,edge,cloud}` on `python -m M5.run_m5`.
- Environment: `PROIDS_DECISION_MODE`, `PROIDS_FORCE_ROUTE`.
- Auto calls the PredictorManager and uses configured lambdas. Risk only calls the risk predictor and sets `lambda_t=lambda_b=0`. Latency only calls the latency predictor and sets `lambda_r=lambda_b=0`.
- `decision_context.policy_runtime` records selected modes, predictors called, whether skipping was applied, effective lambdas, and whether a route was forced.
- Forced routing occurs after state freshness and initial route admission checks. An unavailable forced target is rejected; predictors are skipped.
- Missing skipped predictor outputs are normalized to zero for scoring and marked in the normalized prediction record.
- True skipping requires the selected sub-predictor to be exposed on PredictorManager. Auto retains the combined manager call; forced routing skips predictors entirely.

| Predictor mode | Route mode | Behavior |
|---|---|---|
| P / auto | auto | Predict risk and latency, score both available routes |
| R / risk_only | auto | Risk prediction only, risk score selects among available routes |
| L / latency_only | auto | Latency prediction only, latency score selects among available routes |
| P / R / L | edge or cloud | Force the available requested route; skip predictors |
