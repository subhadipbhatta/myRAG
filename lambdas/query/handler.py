"""
Query Lambda, invoked via an IAM-authenticated Lambda Function URL.

Request body:  {"question": "..."}
Response body: {
  "answer": "...",
  "sources": [
    {"file_name": "...", "account_id": "...", "web_view_link": "...",
     "download_url": "<presigned S3 URL, expires in PRESIGNED_URL_EXPIRY seconds>"}
  ]
}
"""
import base64
import hashlib
import hmac
import json
import logging
import os
import time

import boto3
from boto3.dynamodb.conditions import Key

logger = logging.getLogger()
logger.setLevel(logging.INFO)

RAW_BUCKET = os.environ["RAW_BUCKET"]
VECTOR_BUCKET = os.environ["VECTOR_BUCKET"]
VECTOR_INDEX = os.environ["VECTOR_INDEX"]
EMBEDDING_MODEL_ID = os.environ["EMBEDDING_MODEL_ID"]
GENERATION_MODEL_ID = os.environ["GENERATION_MODEL_ID"]
TOP_K = int(os.environ["TOP_K"])
PRESIGNED_URL_EXPIRY = int(os.environ["PRESIGNED_URL_EXPIRY"])
SESSION_SIGNING_KEY = os.environ["SESSION_SIGNING_KEY"]
LINKED_ACCOUNTS_TABLE = os.environ["LINKED_ACCOUNTS_TABLE"]

s3 = boto3.client("s3")
bedrock = boto3.client("bedrock-runtime")
s3vectors = boto3.client("s3vectors")
dynamodb = boto3.resource("dynamodb")
linked_accounts_table = dynamodb.Table(LINKED_ACCOUNTS_TABLE)


def embed(text):
    resp = bedrock.invoke_model(
        modelId=EMBEDDING_MODEL_ID,
        body=json.dumps({"inputText": text, "normalize": True}),
        contentType="application/json",
        accept="application/json",
    )
    return json.loads(resp["body"].read())["embedding"]


def _verify_session_token(token):
    try:
        payload_b64, sig = token.split(".", 1)
        expected_sig = hmac.new(SESSION_SIGNING_KEY.encode(), payload_b64.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected_sig):
            return None
        padded = payload_b64 + "=" * (-len(payload_b64) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded))
        if payload.get("exp", 0) < time.time():
            return None
        return payload
    except Exception:
        return None


def _authorized_user(event):
    headers = {k.lower(): v for k, v in (event.get("headers") or {}).items()}
    token = headers.get("x-session-token")
    if not token:
        return None
    return _verify_session_token(token)


def _linked_account_ids(user_id):
    resp = linked_accounts_table.query(KeyConditionExpression=Key("user_id").eq(user_id))
    return [f"{user_id}#{item['linked_account_id']}" for item in resp.get("Items", [])]


def search(question_vector, user_id):
    # Critical isolation boundary: without this filter, any authenticated
    # caller's query would retrieve chunks from every indexed user, since it
    # is all one shared vector index. account_id holds whichever identifier
    # the file was indexed under - a fixed label for the original 5
    # accounts, or "<user_id>#<linked_account_id>" for self-service users, so
    # a query fans out across every Drive account this person has linked.
    account_ids = _linked_account_ids(user_id)
    if not account_ids:
        return []

    resp = s3vectors.query_vectors(
        vectorBucketName=VECTOR_BUCKET,
        indexName=VECTOR_INDEX,
        topK=TOP_K,
        queryVector={"float32": question_vector},
        returnMetadata=True,
        returnDistance=True,
        filter={"account_id": {"$in": account_ids}},
    )
    return resp.get("vectors", [])


def build_prompt(question, results):
    context_blocks = []
    for i, r in enumerate(results, start=1):
        meta = r.get("metadata", {})
        context_blocks.append(f"[{i}] (source: {meta.get('file_name')})\n{meta.get('chunk_text', '')}")
    context = "\n\n".join(context_blocks)
    return (
        "Answer the question using only the context below. Cite sources by their "
        "[n] number. If the context doesn't contain the answer, say so plainly.\n\n"
        f"Context:\n{context}\n\nQuestion: {question}"
    )


def generate_answer(question, results):
    prompt = build_prompt(question, results)
    resp = bedrock.converse(
        modelId=GENERATION_MODEL_ID,
        messages=[{"role": "user", "content": [{"text": prompt}]}],
        inferenceConfig={"maxTokens": 500, "temperature": 0.2},
    )
    return resp["output"]["message"]["content"][0]["text"]


def sources_with_links(results):
    seen_files = {}
    for r in results:
        meta = r.get("metadata", {})
        file_id = meta.get("file_id")
        if file_id in seen_files:
            continue
        s3_key = meta.get("s3_key")
        download_url = None
        if s3_key:
            download_url = s3.generate_presigned_url(
                "get_object",
                Params={"Bucket": RAW_BUCKET, "Key": s3_key},
                ExpiresIn=PRESIGNED_URL_EXPIRY,
            )
        seen_files[file_id] = {
            "file_name": meta.get("file_name"),
            "account_id": meta.get("account_id"),
            "web_view_link": meta.get("web_view_link"),
            "download_url": download_url,
        }
    return list(seen_files.values())


def lambda_handler(event, context):
    try:
        user = _authorized_user(event)
        if not user:
            return _response(401, {"error": "Missing or invalid session - please reconnect your Google account."})

        raw_body = event.get("body", "{}") or "{}"
        body = json.loads(raw_body)
        question = (body.get("question") or "").strip()
        if not question:
            return _response(400, {"error": "Request body must include a non-empty 'question' field."})

        results = search(embed(question), user["user_id"])
        answer = generate_answer(question, results)
        return _response(200, {"answer": answer, "sources": sources_with_links(results)})
    except Exception:
        logger.exception("Query failed")
        return _response(500, {"error": "Internal error - check CloudWatch Logs for details."})


def _response(status_code, body_dict):
    return {
        "statusCode": status_code,
        "headers": {"content-type": "application/json"},
        "body": json.dumps(body_dict),
    }
