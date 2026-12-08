#!/usr/bin/env python3
"""Export the public order contract ``docs/order.schema.json`` from the Pydantic ``Order`` model.

Decision: the schema is generated from the same model the cart uses to build orders, so the published
contract and the code can never disagree (FR-11, DL-A). Run after changing ``telecaller.domain.outcomes``.
"""

from __future__ import annotations

import json
from pathlib import Path

from telecaller.domain.outcomes import Order


def main() -> None:
    """Write the JSON Schema with a title and description."""
    schema = Order.model_json_schema()
    schema["title"] = "Marico GT telecalling order"
    schema["description"] = ("A confirmed order captured by the AI telecalling agent after a versioned read-back. "
                             "Sent to the order-management system with Idempotency-Key = idempotency_key.")
    out = Path(__file__).resolve().parents[1] / "docs" / "order.schema.json"
    out.write_text(json.dumps(schema, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {out}")


if __name__ == "__main__":
    main()
