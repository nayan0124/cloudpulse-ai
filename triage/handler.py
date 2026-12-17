"""AWS Lambda adapter: deduplicate stored reports by the producer's event ID."""
import json
import os
if __package__:
    from .engine import triage
else:
    from engine import triage


def process(event, table, client=None, model_id=None):
    if event.get("source") != "cloudpulse.demo" or event.get("detail-type") != "Service state changed":
        raise ValueError("Unsupported event")
    result = triage(event["detail"], client, model_id)
    try:
        table.put_item(Item={"event_id": result["event_id"], "severity": result["severity"],
                             "report": json.dumps(result)},
                       ConditionExpression="attribute_not_exists(event_id)")
    except table.meta.client.exceptions.ConditionalCheckFailedException:
        return {"outcome": "duplicate", "event_id": result["event_id"]}
    return {"outcome": "stored", **result}


def lambda_handler(event, context):
    import boto3
    from botocore.config import Config
    table = boto3.resource("dynamodb").Table(os.environ["TABLE_NAME"])
    model_id = os.environ.get("BEDROCK_MODEL_ID", "")
    client = boto3.client("bedrock-runtime", config=Config(
        connect_timeout=2, read_timeout=7, retries={"total_max_attempts": 1}
    )) if model_id else None
    return process(event, table, client, model_id)
