# M4 Policy Modes

## What changes when you start PRO-IDS

The normal two terminal startup stays the same: run `proids-cloud-on` on Cloud, then `proids-edge-on` on Edge. Cloud serves inference requests and does not choose the M4 modes; configure modes on **Edge**, where M4 runs. With defaults (`auto` / `auto`), existing behavior is retained.

## Modes

`m4.policy.decision_mode` selects predictors: `auto` (P) calls risk and latency; `risk_only` (R) calls risk only; `latency_only` (L) calls latency only. `m4.force_route` selects `auto` (M4 chooses), `edge`, or `cloud` (always choose that route when available). Forced routing skips prediction and policy scoring. If the forced route is unavailable at admission, M4 rejects the request with `forced_edge_unavailable` or `forced_cloud_unavailable`.

| Predictor mode | Route mode | Result |
|---|---|---|
| `auto` (P) | `auto` | Current adaptive risk + latency policy |
| `risk_only` (R) | `auto` | Risk predictor only; latency and byte weights are zero |
| `latency_only` (L) | `auto` | Latency predictor only; risk and byte weights are zero |
| Any | `edge` / `cloud` | Force route if available; predictors are skipped |

`lambda_r` weights normalized risk (default 1.0); `lambda_t` weights predicted latency; `lambda_b` weights transfer bytes. R and L automatically zero the weights for disabled criteria. In P, YAML values are used.

## Using the normal launch commands

Keep Cloud startup unchanged:

```bash
proids-cloud-on
```

On Edge, set environment overrides on the same command that launches the live pipeline. These are one-run settings and take precedence over YAML:

```bash
PROIDS_DECISION_MODE=risk_only PROIDS_FORCE_ROUTE=auto proids-edge-on
PROIDS_DECISION_MODE=latency_only PROIDS_FORCE_ROUTE=auto proids-edge-on
PROIDS_DECISION_MODE=auto PROIDS_FORCE_ROUTE=edge proids-edge-on
PROIDS_DECISION_MODE=auto PROIDS_FORCE_ROUTE=cloud proids-edge-on
```

Use `auto` / `auto` for the existing adaptive behavior. `proids-edge-on` does not forward command-line arguments to M5; use environment variables above or edit `config.edge.yaml` for the standard live launcher.

## Persistent YAML settings and precedence

Edit `m4.policy.decision_mode`, `m4.force_route`, and the `m4.policy.lambda_*` keys in `config.edge.yaml`, then start with the usual `proids-edge-on`. Resolution is CLI argument > environment > YAML > default (`auto`). `PROIDS_DECISION_MODE` and `PROIDS_FORCE_ROUTE` are the environment names. The direct `python -m M5.run_m5` runner accepts `--decision-mode {auto,risk_only,latency_only}` and `--force-route {auto,edge,cloud}`; the `proids-edge-on` script itself does not accept these flags.

## Checking the selected mode

Look at the M5 log created by `proids-edge-on` and the per-run `m4_decisions.jsonl` under `~/proids/2017v2/results/runtime/edge/<run>/m5/`. Each decision's `decision_context.policy_runtime` records the resolved modes, predictors invoked, skip status, effective lambdas, and whether the route was forced. For a forced route, confirm the reason is `forced_edge` or `forced_cloud`; an unavailable target must show the corresponding rejection reason.

The risk-only and latency-only paths call the selected sub-predictor directly. If that predictor is not exposed by PredictorManager, startup/decision fails closed; auto retains the combined PredictorManager call.
