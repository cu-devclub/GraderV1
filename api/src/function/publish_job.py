"""Publish grading jobs to RabbitMQ and re-enqueue submissions that were never graded."""
import json
import threading
import time
from datetime import datetime, timedelta

import pika
import pytz

from function.db import get_puredb
from function.loadconfig import config
from function.tracing import inject_traceparent

BANGKOK = pytz.timezone('Asia/Bangkok')
ORPHAN_AFTER = timedelta(minutes=10)
SWEEP_ATTEMPTS = 5
SWEEP_RETRY_SECONDS = 30


def build_grading_message(uid, lid, qid, csyid, source_path, submission_path,
                          addfile_paths, max_score, upload_time, original_name):
    """upload_time is an aware Asia/Bangkok datetime."""
    return {
        "uid": uid,
        "lid": int(lid),
        "qid": int(qid),
        "csyid": csyid,
        "source_path": source_path,
        "submission_path": submission_path,
        "addfile_paths": addfile_paths,
        "max_score": max_score,
        "check_keyword": "ok",
        "inner_timeout": 2,
        "upload_time": upload_time.isoformat(),
        "original_name": original_name,
    }


def publish_grading_job(message: dict):
    """Publish one persistent job, raising if the broker does not confirm it."""
    url = config.get("RABBITMQ_URL")
    if not url:
        raise RuntimeError("RABBITMQ_URL is not configured")
    queue = config.get("RABBITMQ_QUEUE") or "grading"
    body = json.dumps(inject_traceparent(message)).encode("utf-8")

    params = pika.URLParameters(url)
    # this runs inside the upload request, so do not hang on an unreachable or blocked broker
    params.socket_timeout = 5
    params.stack_timeout = 10
    params.blocked_connection_timeout = 5

    connection = pika.BlockingConnection(params)
    try:
        channel = connection.channel()
        channel.queue_declare(queue=queue, durable=True)
        channel.confirm_delivery()
        channel.basic_publish(
            exchange="", routing_key=queue, body=body, mandatory=True,
            properties=pika.BasicProperties(delivery_mode=2, content_type="application/json"),
        )
    finally:
        try:
            connection.close()
        except Exception:
            # a failed close must not turn a confirmed publish into a failure
            pass


def find_orphan_jobs():
    """Messages for submissions still marked 'grading' after ORPHAN_AFTER."""
    # Timestamp is stored as naive Bangkok time, so compare with the same, not the DB's NOW()
    cutoff = datetime.now(BANGKOK).replace(tzinfo=None) - ORPHAN_AFTER
    conn = get_puredb()
    try:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT s.UID, s.LID, s.QID, s.CSYID, q.SourcePath, s.SummitedFile,
                   q.MaxScore, s.Timestamp, s.OriginalName
            FROM submitted s
            JOIN question q ON q.QID = s.QID AND q.LID = s.LID
            WHERE s.status = 'grading' AND s.Timestamp < %s
            ORDER BY s.Timestamp
        """, (cutoff,))
        rows = cursor.fetchall()

        messages = []
        for uid, lid, qid, csyid, source, filepath, max_score, timestamp, original in rows:
            cursor.execute("SELECT Path FROM addfile WHERE LID = %s", (int(lid),))
            addfiles = [row[0] for row in cursor.fetchall()]
            messages.append(build_grading_message(
                uid, lid, qid, csyid, source, filepath, addfiles, max_score,
                BANGKOK.localize(timestamp), original))
        return messages
    finally:
        conn.close()


def sweep_orphans():
    """Best effort: retries while the database or broker is still starting, never raises."""
    for attempt in range(1, SWEEP_ATTEMPTS + 1):
        try:
            messages = find_orphan_jobs()
            for message in messages:
                publish_grading_job(message)
            if messages:
                print(f"Orphan sweep re-enqueued {len(messages)} submission(s)", flush=True)
            return
        except Exception as e:
            # the exception text may contain the broker URL, log the type only
            print(f"Orphan sweep attempt {attempt}/{SWEEP_ATTEMPTS} failed: {type(e).__name__}", flush=True)
            if attempt < SWEEP_ATTEMPTS:
                time.sleep(SWEEP_RETRY_SECONDS)


def start_orphan_sweep():
    threading.Thread(target=sweep_orphans, name="orphan-sweep", daemon=True).start()
