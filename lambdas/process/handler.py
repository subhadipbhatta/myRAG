"""
SQS-triggered processing Lambda: for each changed/new file, extract text,
chunk it, embed each chunk with Bedrock Titan Embed v2, and upsert into the
S3 Vectors index. For deleted files, remove their vectors instead.

Cost note: this is the only place embedding tokens get spent on an ongoing
basis, and it only runs for files the sync Lambda determined had actually
changed - so the monthly embedding bill tracks your edit volume, not your
total corpus size.
"""
import io
import json
import logging
import os

import boto3

logger = logging.getLogger()
logger.setLevel(logging.INFO)

RAW_BUCKET = os.environ["RAW_BUCKET"]
VECTOR_BUCKET = os.environ["VECTOR_BUCKET"]
VECTOR_INDEX = os.environ["VECTOR_INDEX"]
STATE_TABLE = os.environ["STATE_TABLE"]
EMBEDDING_MODEL_ID = os.environ["EMBEDDING_MODEL_ID"]
EMBEDDING_DIMENSION = int(os.environ["EMBEDDING_DIMENSION"])
CHUNK_SIZE_TOKENS = int(os.environ["CHUNK_SIZE_TOKENS"])
CHUNK_OVERLAP_TOKENS = int(os.environ["CHUNK_OVERLAP_TOKENS"])

# Rough chars-per-token used only to size chunks; we don't need exact
# tokenization here, just consistently-sized chunks.
CHARS_PER_TOKEN = 4

# Hard safety caps - independent of whatever the sync Lambda already
# filtered. If content somehow gets here that's much bigger than any real
# personal document should be, we truncate/refuse rather than silently
# embedding an unbounded number of chunks and burning Bedrock spend. This is
# what was missing before: sync filtered what it *downloads*, but process
# had no equivalent limit on what it would *embed*.
MAX_EXTRACTED_CHARS = 2_000_000       # ~500k tokens of extracted text, per file
MAX_CHUNKS_PER_FILE = 400             # hard ceiling on embed calls per file

# Only these content types are ever extracted. Anything else (images,
# video, zip, or any type we don't have a real parser for) is skipped
# entirely - no blind "decode as UTF-8 and hope" fallback. That fallback is
# exactly what turned binary files into thousands of garbage embedding
# calls previously.
SUPPORTED_CONTENT_TYPES = {
    "application/pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "text/plain",
    "text/csv",
}

s3 = boto3.client("s3")
bedrock = boto3.client("bedrock-runtime")
s3vectors = boto3.client("s3vectors")
dynamodb = boto3.resource("dynamodb")
table = dynamodb.Table(STATE_TABLE)


# ---------------- text extraction ----------------
def extract_text(raw_bytes, content_type, file_name):
    content_type = (content_type or "").lower()
    if content_type not in SUPPORTED_CONTENT_TYPES:
        logger.info("Skipping %s - unsupported content type %r, not attempting extraction", file_name, content_type)
        return ""

    try:
        if content_type == "application/pdf":
            from pypdf import PdfReader

            reader = PdfReader(io.BytesIO(raw_bytes))
            text = "\n".join(page.extract_text() or "" for page in reader.pages)

        elif content_type == "application/vnd.openxmlformats-officedocument.wordprocessingml.document":
            from docx import Document

            doc = Document(io.BytesIO(raw_bytes))
            text = "\n".join(p.text for p in doc.paragraphs)

        elif content_type == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet":
            from openpyxl import load_workbook

            wb = load_workbook(io.BytesIO(raw_bytes), read_only=True, data_only=True)
            lines = []
            for ws in wb.worksheets:
                for row in ws.iter_rows(values_only=True):
                    lines.append(",".join("" if c is None else str(c) for c in row))
            text = "\n".join(lines)

        else:  # text/plain, text/csv
            text = raw_bytes.decode("utf-8", errors="ignore")

        if len(text) > MAX_EXTRACTED_CHARS:
            logger.warning("Truncating %s - extracted %d chars exceeds %d cap", file_name, len(text), MAX_EXTRACTED_CHARS)
            text = text[:MAX_EXTRACTED_CHARS]
        return text
    except Exception:
        logger.exception("Text extraction failed for %s (%s)", file_name, content_type)
        return ""


# ---------------- chunking ----------------
def chunk_text(text):
    chunk_chars = CHUNK_SIZE_TOKENS * CHARS_PER_TOKEN
    overlap_chars = CHUNK_OVERLAP_TOKENS * CHARS_PER_TOKEN
    text = " ".join(text.split())  # normalize whitespace
    if not text:
        return []

    chunks = []
    start = 0
    while start < len(text):
        end = min(start + chunk_chars, len(text))
        # try not to cut mid-word
        if end < len(text):
            last_space = text.rfind(" ", start, end)
            if last_space > start:
                end = last_space
        chunks.append(text[start:end].strip())
        if end >= len(text):
            break
        start = max(end - overlap_chars, start + 1)
    return [c for c in chunks if c]


# ---------------- embeddings ----------------
def embed(text):
    resp = bedrock.invoke_model(
        modelId=EMBEDDING_MODEL_ID,
        body=json.dumps({"inputText": text, "dimensions": EMBEDDING_DIMENSION, "normalize": True}),
        contentType="application/json",
        accept="application/json",
    )
    payload = json.loads(resp["body"].read())
    return payload["embedding"]


# ---------------- vector index maintenance ----------------
def _file_state_key(account_id, file_id):
    return {"pk": account_id, "sk": f"FILE#{file_id}"}


def _delete_existing_vectors(account_id, file_id):
    resp = table.get_item(Key=_file_state_key(account_id, file_id))
    item = resp.get("Item")
    if not item or not item.get("chunk_keys"):
        return
    s3vectors.delete_vectors(
        vectorBucketName=VECTOR_BUCKET,
        indexName=VECTOR_INDEX,
        keys=item["chunk_keys"],
    )


def handle_delete(account_id, file_id):
    _delete_existing_vectors(account_id, file_id)
    table.delete_item(Key=_file_state_key(account_id, file_id))
    logger.info("Removed vectors for deleted file %s/%s", account_id, file_id)


def handle_upsert(msg):
    account_id = msg["account_id"]
    file_id = msg["file_id"]
    s3_key = msg["s3_key"]

    raw = s3.get_object(Bucket=RAW_BUCKET, Key=s3_key)["Body"].read()
    text = extract_text(raw, msg.get("stored_content_type"), msg.get("name") or "")
    chunks = chunk_text(text)
    if len(chunks) > MAX_CHUNKS_PER_FILE:
        logger.warning("Truncating %s - %d chunks exceeds %d cap", msg.get("name"), len(chunks), MAX_CHUNKS_PER_FILE)
        chunks = chunks[:MAX_CHUNKS_PER_FILE]

    # Always clear old vectors first - S3 Vectors upserts by key, so if a
    # file shrank (fewer chunks than before) stale trailing chunks would
    # otherwise stick around forever.
    _delete_existing_vectors(account_id, file_id)

    if not chunks:
        logger.info("No extractable text for %s/%s (%s) - nothing to index", account_id, file_id, msg.get("name"))
        table.put_item(Item={
            **_file_state_key(account_id, file_id),
            "md5_checksum": msg.get("md5_checksum"),
            "modified_time": msg.get("modified_time"),
            "chunk_keys": [],
        })
        return

    vectors = []
    chunk_keys = []
    for i, chunk in enumerate(chunks):
        key = f"{account_id}#{file_id}#{i}"
        chunk_keys.append(key)
        vectors.append({
            "key": key,
            "data": {"float32": embed(chunk)},
            "metadata": {
                "account_id": account_id,
                "file_id": file_id,
                "file_name": msg.get("name"),
                "web_view_link": msg.get("web_view_link"),
                "s3_key": s3_key,
                "chunk_index": i,
                "chunk_text": chunk,
            },
        })

    # Batch in groups to keep individual PutVectors calls small.
    batch_size = 50
    for i in range(0, len(vectors), batch_size):
        s3vectors.put_vectors(
            vectorBucketName=VECTOR_BUCKET,
            indexName=VECTOR_INDEX,
            vectors=vectors[i:i + batch_size],
        )

    table.put_item(Item={
        **_file_state_key(account_id, file_id),
        "md5_checksum": msg.get("md5_checksum"),
        "modified_time": msg.get("modified_time"),
        "chunk_keys": chunk_keys,
    })
    logger.info("Indexed %d chunks for %s/%s (%s)", len(chunks), account_id, file_id, msg.get("name"))


def lambda_handler(event, context):
    for record in event["Records"]:
        msg = json.loads(record["body"])
        try:
            if msg.get("deleted"):
                handle_delete(msg["account_id"], msg["file_id"])
            else:
                handle_upsert(msg)
        except Exception:
            logger.exception("Failed to process message: %s", msg)
            raise  # let SQS retry / DLQ handle it
