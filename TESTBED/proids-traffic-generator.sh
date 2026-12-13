#!/usr/bin/env bash

set -euo pipefail

# ============================================================
# PRO-IDS TRAFFIC GENERATOR
# ============================================================

NS="gen"

GEN_IF="v-gen"
EDGE_IF="v-ein"

GEN_IP="192.0.2.1/30"
EDGE_IP="192.0.2.2/30"

# Create network namespace if missing.
if [ ! -e "/run/netns/$NS" ]; then
    ip netns add "$NS"
fi

# Create veth pair if missing.
if ! ip link show "$EDGE_IF" >/dev/null 2>&1; then

    ip link add "$GEN_IF" type veth peer name "$EDGE_IF"

    ip link set "$GEN_IF" netns "$NS"

fi

# Configure Edge interface.
ip addr replace "$EDGE_IP" dev "$EDGE_IF"

ip link set "$EDGE_IF" up

ip link set "$EDGE_IF" promisc on

# Configure generator namespace.
ip -n "$NS" addr replace "$GEN_IP" dev "$GEN_IF"

ip -n "$NS" link set "$GEN_IF" up

ip -n "$NS" link set lo up

echo "PRO-IDS traffic generator initialized successfully."
# Configure MTU for CICIDS2017 traffic replay.
ip link set dev "$EDGE_IF" mtu 30000
ip -n "$NS" link set dev "$GEN_IF" mtu 30000
