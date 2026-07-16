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
import json
import logging
import os

import boto3

logger = logging.getLogger()
logger.setLevel(logging.INFO)

RAW_BUCKET = os.environ["RAW_BUCKET"]
VECTOR_BUCKET = os.environ["VECTOR_BUCKET"]
VECTOR_INDEX = os.environ["VECTOR_INDEX"]
EMBEDDING_MODEL_ID = os.environ["EMBEDDING_MODEL_ID"]
GENERATION_MODEL_ID = os.environ["GENERATION_MODEL_ID"]
TOP_K = int(os.environ["TOP_K"])
PRESIGNED_URL_EXPIRY = int(os.environ["PRESIGNED_URL_EXPIRY"])

s3 = boto3.client("s3")
bedrock = boto3.client("bedrock-runtime")
s3vectors = boto3.client("s3vectors")


def embed(text):
    resp = bedrock.invoke_model(
        modelId=EMBEDDING_MODEL_ID,
        body=json.dumps({"inputText": text, "normalize": True}),
        contentType="application/json",
        accept="application/json",
    )
    return json.loads(resp["body"].read())["embedding"]


def search(question_vector):
    resp = s3vectors.query_vectors(
        vectorBucketName=VECTOR_BUCKET,
        indexName=VECTOR_INDEX,
        topK=TOP_K,
        queryVector={"float32": question_vector},
        returnMetadata=True,
        returnDistance=True,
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
        raw_body = event.get("body", "{}") or "{}"
        body = json.loads(raw_body)
        question = (body.get("question") or "").strip()
        if not question:
            return _response(400, {"error": "Request body must include a non-empty 'question' field."})

        results = search(embed(question))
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
