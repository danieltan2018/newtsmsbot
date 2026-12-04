"""Single shared DynamoDB resource and environment-aware table names.

TABLE_PREFIX is "tsms_" in production and "tsms_staging_" in staging, so both
stacks can live side by side in one account.
"""

import os
from contextvars import ContextVar

import boto3
from botocore.config import Config

TABLE_PREFIX = os.getenv("TABLE_PREFIX", "tsms_")

dynamodb = boto3.resource("dynamodb")

# Best-effort telemetry uses a short, single-attempt policy.
# Membership operations and existing action logs retain their normal policy.
bounded_log_write = ContextVar("bounded_log_write", default=False)
BOUNDED_LOG_CONFIG = Config(
    connect_timeout=0.5, read_timeout=0.5, retries={"total_max_attempts": 1},
)
bounded_log_dynamodb = boto3.resource("dynamodb", config=BOUNDED_LOG_CONFIG)


def table(name):
    """Returns the DynamoDB Table for a logical name such as "users"."""
    resource = bounded_log_dynamodb if name == "logs" and bounded_log_write.get() else dynamodb
    return resource.Table(TABLE_PREFIX + name)
