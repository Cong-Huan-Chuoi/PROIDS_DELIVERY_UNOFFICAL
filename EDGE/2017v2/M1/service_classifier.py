"""
M1/service_classifier.py

PRO-IDS M1 - Service-aware flow classification.

Classify network services using:
    - Raw IP protocol number
    - Source port
    - Destination port

Classification is based on transport protocol and
well-known service ports.

This is heuristic service identification, not DPI.

No attack labels, model predictions or standardized
features are used.
"""

from __future__ import annotations

import math

from dataclasses import dataclass
from typing import Any, Mapping


# ============================================================
# PROTOCOL CONSTANTS
# ============================================================

TCP = 6
UDP = 17

OTHER_SERVICE = "other"


# ============================================================
# CLASSIFICATION RESULT
# ============================================================

@dataclass(frozen=True, slots=True)
class ServiceClassification:
    """
    Result of service classification.

    matched_endpoint:
        src
        dst
        both
        ambiguous
        none
    """

    service: str

    protocol: int | None

    src_port: int | None
    dst_port: int | None

    matched_port: int | None

    matched_endpoint: str

    reason: str


# ============================================================
# SERVICE CLASSIFIER
# ============================================================

class ServiceClassifier:
    """
    Deterministic, protocol-aware port classifier.

    Classification rules:

    1. Check both source and destination ports.

    2. If only one endpoint matches a known service,
       select that service.

    3. If both endpoints match the same service,
       select that service.

    4. If both endpoints match different services,
       classify as other because the server direction
       cannot be determined reliably.

    5. If metadata is missing or unsupported,
       classify as other.
    """

    DEFAULT_RULES = {

        "dns": {
            TCP: (53,),
            UDP: (53,),
        },

        "ntp": {
            UDP: (123,),
        },

        "mdns": {
            UDP: (5353,),
        },

        "llmnr": {
            TCP: (5355,),
            UDP: (5355,),
        },

        "kerberos": {
            TCP: (88, 464),
            UDP: (88, 464),
        },

        "ssh": {
            TCP: (22,),
        },

        "telnet": {
            TCP: (23,),
        },

        "web": {
            TCP: (80, 443, 8080),
            UDP: (443,),
        },

        "ldap": {
            TCP: (389, 636, 3268, 3269),
            UDP: (389,),
        },

        "netbios": {
            TCP: (139,),
            UDP: (137, 138),
        },

        "rpc": {
            TCP: (135,),
            UDP: (135,),
        },

        "smb": {
            TCP: (445,),
        },

        "database": {
            TCP: (1433, 3306, 5432),
        },

        "mail": {
            TCP: (
                25,
                110,
                143,
                465,
                587,
                993,
                995,
            ),
        },

        "ftp": {
            TCP: (20, 21),
        },
    }

    # ========================================================
    # INITIALIZATION
    # ========================================================

    def __init__(
        self,
        rules: Mapping | None = None
    ):

        active_rules = (
            self.DEFAULT_RULES
            if rules is None
            else rules
        )

        self._lookup: dict[
            tuple[int, int], str
        ] = {}

        for service, protocol_rules in active_rules.items():

            service_name = str(service).strip().lower()

            if not service_name:
                raise ValueError(
                    "service name cannot be empty"
                )

            if service_name == OTHER_SERVICE:
                raise ValueError(
                    "'other' is reserved for fallback"
                )

            for protocol, ports in protocol_rules.items():

                protocol = self._parse_integer(
                    protocol,
                    minimum=0,
                    maximum=255,
                    field_name="protocol"
                )

                if protocol not in (TCP, UDP):
                    raise ValueError(
                        f"unsupported service protocol: "
                        f"{protocol}"
                    )

                for port in ports:

                    port = self._parse_integer(
                        port,
                        minimum=1,
                        maximum=65535,
                        field_name="port"
                    )

                    key = (protocol, port)

                    existing = self._lookup.get(key)

                    if (
                        existing is not None
                        and existing != service_name
                    ):

                        raise ValueError(
                            f"conflicting service rules: "
                            f"protocol={protocol}, "
                            f"port={port}, "
                            f"services={existing},"
                            f"{service_name}"
                        )

                    self._lookup[key] = service_name

    # ========================================================
    # INTEGER PARSING
    # ========================================================

    @staticmethod
    def _parse_integer(
        value: Any,
        *,
        minimum: int,
        maximum: int,
        field_name: str
    ) -> int | None:

        if value is None:
            return None

        if isinstance(value, bool):
            raise ValueError(
                f"{field_name} cannot be boolean"
            )

        if isinstance(value, str):

            value = value.strip()

            if not value:
                return None

        try:

            numeric = float(value)

        except (
            TypeError,
            ValueError,
            OverflowError
        ) as exc:

            raise ValueError(
                f"invalid {field_name}: {value!r}"
            ) from exc

        if not math.isfinite(numeric):
            raise ValueError(
                f"{field_name} must be finite"
            )

        if not numeric.is_integer():
            raise ValueError(
                f"{field_name} must be an integer"
            )

        result = int(numeric)

        if not minimum <= result <= maximum:
            raise ValueError(
                f"{field_name} outside valid range: "
                f"{result}"
            )

        return result

    # ========================================================
    # SERVICE LOOKUP
    # ========================================================

    def _lookup_service(
        self,
        protocol: int,
        port: int | None
    ) -> str | None:

        if port is None:
            return None

        return self._lookup.get(
            (protocol, port)
        )

    # ========================================================
    # CLASSIFICATION
    # ========================================================

    def classify(
        self,
        *,
        protocol: Any,
        src_port: Any = None,
        dst_port: Any = None
    ) -> ServiceClassification:

        proto = self._parse_integer(
            protocol,
            minimum=0,
            maximum=255,
            field_name="protocol"
        )

        src = self._parse_integer(
            src_port,
            minimum=0,
            maximum=65535,
            field_name="src_port"
        )

        dst = self._parse_integer(
            dst_port,
            minimum=0,
            maximum=65535,
            field_name="dst_port"
        )

        def result(
            service: str,
            matched_port: int | None,
            matched_endpoint: str,
            reason: str
        ) -> ServiceClassification:

            return ServiceClassification(
                service=service,
                protocol=proto,
                src_port=src,
                dst_port=dst,
                matched_port=matched_port,
                matched_endpoint=matched_endpoint,
                reason=reason
            )

        # ----------------------------------------------------
        # Missing protocol
        # ----------------------------------------------------

        if proto is None:

            return result(
                OTHER_SERVICE,
                None,
                "none",
                "missing_protocol"
            )

        # ----------------------------------------------------
        # Unsupported protocol
        # ----------------------------------------------------

        if proto not in (TCP, UDP):

            return result(
                OTHER_SERVICE,
                None,
                "none",
                "unsupported_protocol"
            )

        # ----------------------------------------------------
        # Missing port metadata
        # ----------------------------------------------------

        if src is None and dst is None:

            return result(
                OTHER_SERVICE,
                None,
                "none",
                "missing_port_metadata"
            )

        # ----------------------------------------------------
        # Match both endpoints
        # ----------------------------------------------------

        src_service = self._lookup_service(
            proto,
            src
        )

        dst_service = self._lookup_service(
            proto,
            dst
        )

        # Both endpoints match known services.

        if (
            src_service is not None
            and dst_service is not None
        ):

            # Same service on both endpoints.

            if src_service == dst_service:

                return result(
                    src_service,
                    src if src == dst else None,
                    "both",
                    "same_service_both_endpoints"
                )

            # Different services on the two endpoints.
            # Do not assume that destination is the server.

            return result(
                OTHER_SERVICE,
                None,
                "ambiguous",
                "conflicting_endpoint_services"
            )

        # Destination endpoint only.

        if dst_service is not None:

            return result(
                dst_service,
                dst,
                "dst",
                "destination_port_match"
            )

        # Source endpoint only.

        if src_service is not None:

            return result(
                src_service,
                src,
                "src",
                "source_port_match"
            )

        # No known service.

        return result(
            OTHER_SERVICE,
            None,
            "none",
            "unknown_service_ports"
        )

    # ========================================================
    # CLASSIFICATION FROM RAW FLOW ROW
    # ========================================================

    def classify_row(
        self,
        row: Mapping[str, Any]
    ) -> ServiceClassification:
        """
        Classify a raw row from M1 input sources.

        Supported metadata names:
            Live NDJSON:
                src_port
                dst_port

            CICFlowMeter CSV:
                Src Port
                Dst Port

        Protocol must be raw, not standardized.
        """

        protocol = row.get(
            "Protocol",
            row.get("protocol")
        )

        src_port = row.get(
            "src_port",
            row.get("Src Port")
        )

        dst_port = row.get(
            "dst_port",
            row.get("Dst Port")
        )

        return self.classify(
            protocol=protocol,
            src_port=src_port,
            dst_port=dst_port
        )