"""Consume grading jobs from RabbitMQ, grade each in a throwaway container, store the Score.

Retry / dead-letter scheme (no queue arguments, so producers only declare a plain durable queue):
a failed attempt is republished to the same queue with header x-attempt incremented; after
MAX_ATTEMPTS it is published to "<queue>.dlq". The original delivery is acked only after that
publish is confirmed.
"""
import contextlib
import functools
import json
import logging
import math
import os
import shutil
import signal
import stat
import subprocess
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

from prometheus_client import Counter, Gauge, Histogram, start_http_server

log = logging.getLogger("grader-worker")

MAX_ATTEMPTS = 3
ATTEMPT_HEADER = "x-attempt"
RUNNER_UID = 10001
RESULT_MAX_BYTES = 1024 * 1024
# seconds between tries while the runner image is missing, the last one repeats
PULL_BACKOFF = (10, 30, 60)
PULL_TIMEOUT = 600
SOURCE_NAME = "__source__.ipynb"
SUBMISSION_NAME = "__submission__.ipynb"
RESERVED_NAMES = ("job.json", "result.json", SOURCE_NAME, SUBMISSION_NAME)
# `docker run` exit codes meaning the container never ran the job
DOCKER_INFRA_CODES = (125, 126, 127)
# upload_time and submitted.Timestamp are naive Bangkok wall-clock time (no DST)
BANGKOK = timezone(timedelta(hours=7))
METRICS_PORT = 9308

# graded/failed: score saved; skipped: no row or superseded; error: gave up after MAX_ATTEMPTS
JOBS = Counter("grader_jobs_total", "Grading jobs finished, by outcome", ["outcome"])
for _outcome in ("graded", "failed", "skipped", "error"):
    JOBS.labels(_outcome)
DURATION = Histogram("grader_job_duration_seconds", "Time spent on one grading attempt",
                     buckets=(1, 2, 5, 10, 20, 30, 60, 90, 120, 180, 300))
IN_FLIGHT = Gauge("grader_jobs_in_flight", "Deliveries being handled right now")
RETRIES = Counter("grader_job_retries_total", "Messages republished for another attempt")
DEAD_LETTERED = Counter("grader_job_dead_lettered_total", "Messages published to the DLQ")


# ---------------------------------------------------------------- tracing
# stays None unless OTEL_ENABLED=true, then every helper below does nothing

_tracer = None


def init_tracing(env=os.environ):
    """Start OTLP/HTTP trace export. Never raises."""
    global _tracer
    if (env.get("OTEL_ENABLED") or "").strip().lower() != "true":
        return
    try:
        from opentelemetry import trace
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor
        from opentelemetry.sdk.trace.sampling import ParentBased, TraceIdRatioBased

        try:
            ratio = min(max(float(env.get("OTEL_SAMPLE_RATIO") or 1.0), 0.0), 1.0)
        except ValueError:
            ratio = 1.0
        # Resource.create also merges OTEL_RESOURCE_ATTRIBUTES
        provider = TracerProvider(
            resource=Resource.create(
                {"service.name": env.get("OTEL_SERVICE_NAME") or "grader-worker"}),
            sampler=ParentBased(TraceIdRatioBased(ratio)),
        )
        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
        trace.set_tracer_provider(provider)
        _tracer = provider.get_tracer("grader-worker")
    except Exception as e:
        log.warning("tracing not started: %s", type(e).__name__)


def span_attribute(key, value):
    """Set an attribute on the current span."""
    if _tracer is not None:
        from opentelemetry import trace
        trace.get_current_span().set_attribute(key, value)


@contextlib.contextmanager
def traced(name, **options):
    """A span under the current one, or under options["context"]."""
    if _tracer is None:
        yield
        return
    from opentelemetry.trace import Status, StatusCode

    # exception text may hold connection details, record the type only
    with _tracer.start_as_current_span(
            name, record_exception=False, set_status_on_exception=False, **options) as span:
        try:
            yield
        except BaseException as e:
            span.set_status(Status(StatusCode.ERROR, type(e).__name__))
            raise


def grade_span(body, attributes):
    """CONSUMER span continuing the trace of the message's optional traceparent field."""
    if _tracer is None:
        return contextlib.nullcontext()
    from opentelemetry.trace import SpanKind
    from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

    try:
        traceparent = json.loads(body.decode("utf-8"))["traceparent"]
    except (ValueError, KeyError, TypeError, RecursionError):
        traceparent = None
    carrier = {"traceparent": traceparent} if isinstance(traceparent, str) else {}
    return traced("grade_submission", kind=SpanKind.CONSUMER,
                  context=TraceContextTextMapPropagator().extract(carrier),
                  attributes=attributes)


class BadMessage(ValueError):
    """A message that can never be processed, so it is not retried."""


class Config:
    def __init__(self, env=os.environ):
        self.rabbitmq_url = env["RABBITMQ_URL"]
        self.queue = env.get("RABBITMQ_QUEUE") or "grading"
        self.concurrency = int(env.get("GRADER_CONCURRENCY") or 4)
        self.image = env.get("GRADER_IMAGE") or "grader-runner:latest"
        self.memory = env.get("GRADER_MEM") or "1g"
        self.cpus = env.get("GRADER_CPUS") or "1"
        self.pids = int(env.get("GRADER_PIDS") or 256)
        self.timeout = float(env.get("GRADER_TIMEOUT") or 120)
        self.host_jobs_path = env["HOST_JOBS_PATH"]
        self.jobs_dir = env.get("JOBS_DIR") or "/jobs"
        self.files_dir = env.get("FILES_DIR") or "/files"
        self.db = {
            "host": env["DBHOST"],
            "user": env["DBUSER"],
            "password": env["DBPASS"],
            "database": env["DBNAME"],
        }
        # a relative -v source would silently become a named volume
        if not (self.host_jobs_path.startswith("/") or self.host_jobs_path[1:3] in (":\\", ":/")):
            raise ValueError("HOST_JOBS_PATH must be an absolute host path")
        if self.concurrency < 1:
            raise ValueError("GRADER_CONCURRENCY must be at least 1")


# ---------------------------------------------------------------- pure helpers

def parse_upload_time(value):
    """ISO8601 -> naive Bangkok time, rounded to seconds as MySQL does for DATETIME."""
    moment = datetime.fromisoformat(value)
    if moment.tzinfo is not None:
        moment = moment.astimezone(BANGKOK).replace(tzinfo=None)
    return (moment + timedelta(microseconds=500000)).replace(microsecond=0)


def is_superseded(db_timestamp, upload_time):
    return db_timestamp is not None and db_timestamp > upload_time


def compute_score(result, max_score):
    """(Score, status) for a validated result, None meaning it could not be read."""
    if result is None or result["err"]:
        return 0.0, "failed"
    s = sum(pair[0] for pair in result["data"])
    m = sum(pair[1] for pair in result["data"])
    return (0.0 if m == 0 else round((s / m) * max_score, 2)), "graded"


def _is_number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def read_result(path):
    """Read the untrusted result.json. Returns None for anything suspicious."""
    try:
        if not stat.S_ISREG(os.lstat(path).st_mode):
            return None
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        with os.fdopen(os.open(path, flags), "rb") as f:
            if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                return None
            raw = f.read(RESULT_MAX_BYTES + 1)
        if len(raw) > RESULT_MAX_BYTES:
            return None
        result = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError, RecursionError):
        return None

    if not isinstance(result, dict) or not isinstance(result.get("err"), bool):
        return None
    error = result.get("error")
    if error is not None and not isinstance(error, str):
        return None
    if result["err"]:
        return {"err": True, "data": None, "error": error}

    data = result.get("data")
    if not isinstance(data, list):
        return None
    for pair in data:
        if not (isinstance(pair, list) and len(pair) == 2 and all(map(_is_number, pair))):
            return None
        if not 0 <= pair[0] <= pair[1]:
            return None
    return {"err": False, "data": data, "error": error}


def parse_message(body):
    try:
        msg = json.loads(body.decode("utf-8"))
        job = {
            "uid": str(msg["uid"]),
            "lid": int(msg["lid"]),
            "qid": int(msg["qid"]),
            "source_path": msg["source_path"],
            "submission_path": msg["submission_path"],
            "addfile_paths": msg.get("addfile_paths") or [],
            "max_score": float(msg["max_score"]),
            "check_keyword": msg.get("check_keyword", "ok"),
            "inner_timeout": msg.get("inner_timeout", 2),
            "upload_time": parse_upload_time(msg["upload_time"]),
        }
        paths = [job["source_path"], job["submission_path"], *job["addfile_paths"]]
        if not job["uid"] or not all(isinstance(p, str) and p for p in paths):
            raise ValueError("empty uid or path")
        if not math.isfinite(job["max_score"]):
            raise ValueError("max_score is not finite")
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError) as e:
        raise BadMessage(f"{type(e).__name__}: {e}") from None
    return job


def resolve_file(files_dir, stored_path):
    """Map a DB path ('files/UploadFile/...') onto the worker's files mount."""
    parts = [p for p in stored_path.replace("\\", "/").split("/") if p not in ("", ".")]
    if parts and parts[0] == "files":
        parts = parts[1:]
    root = os.path.realpath(files_dir)
    path = os.path.realpath(os.path.join(root, *parts))
    if not path.startswith(root + os.sep):
        raise ValueError("path escapes the files volume")
    return path


def unique_name(name, taken):
    stem, ext = os.path.splitext(name)
    candidate, n = name, 1
    # case-insensitive so it also holds on dev filesystems
    while candidate.lower() in taken:
        candidate = f"{stem}_{n}{ext}"
        n += 1
    taken.add(candidate.lower())
    return candidate


def _give_to_runner(path, is_dir):
    """Make a staged entry usable by uid 10001."""
    if not hasattr(os, "geteuid"):
        return
    euid = os.geteuid()
    if euid == 0:
        os.chown(path, RUNNER_UID, RUNNER_UID)
        os.chmod(path, 0o700 if is_dir else 0o600)
    elif euid == RUNNER_UID:
        os.chmod(path, 0o700 if is_dir else 0o600)
    else:
        os.chmod(path, 0o777 if is_dir else 0o666)


def stage_job(job, job_dir, files_dir):
    """Copy the job's files into job_dir and write job.json. Originals are never touched."""
    os.mkdir(job_dir, 0o700)

    def copy(source_path, name):
        target = os.path.join(job_dir, name)
        shutil.copyfile(source_path, target)
        _give_to_runner(target, False)

    copy(resolve_file(files_dir, job["source_path"]), SOURCE_NAME)
    copy(resolve_file(files_dir, job["submission_path"]), SUBMISSION_NAME)

    taken = {name.lower() for name in RESERVED_NAMES}
    addfiles = []
    for stored in dict.fromkeys(job["addfile_paths"]):
        path = resolve_file(files_dir, stored)
        if not os.path.isfile(path):
            log.warning("addfile missing, skipped: %s", stored)
            continue
        original = stored.replace("\\", "/").rsplit("/", 1)[-1]
        name = unique_name(original, taken)
        if name != original:
            log.warning("addfile renamed: %s -> %s", original, name)
        copy(path, name)
        addfiles.append(name)

    manifest = os.path.join(job_dir, "job.json")
    with open(manifest, "w", encoding="utf-8") as f:
        json.dump({
            "source": SOURCE_NAME,
            "submission": SUBMISSION_NAME,
            "addfiles": addfiles,
            "check_keyword": job["check_keyword"],
            "timeout": job["inner_timeout"],
        }, f)
    _give_to_runner(manifest, False)
    _give_to_runner(job_dir, True)


def remove_job_dir(job_dir):
    # student code may have revoked permissions on directories it created
    for root, dirs, _ in os.walk(job_dir):
        for name in dirs:
            path = os.path.join(root, name)
            if not os.path.islink(path):
                try:
                    os.chmod(path, 0o700)
                except OSError:
                    pass
    shutil.rmtree(job_dir, ignore_errors=True)
    if os.path.exists(job_dir):
        log.warning("could not fully remove job dir %s", job_dir)


# ---------------------------------------------------------------- runner

def build_run_command(config, job_id, name):
    bind = f"{config.host_jobs_path.rstrip('/')}/{job_id}:/work"
    return [
        "docker", "run",
        "--name", name,
        "--network", "none",
        "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges",
        "--read-only",
        # matplotlib and student code need a temp dir
        "--tmpfs", "/tmp:rw,noexec,nosuid,size=64m",
        "--pull=never",
        "--pids-limit", str(config.pids),
        "--memory", config.memory,
        "--memory-swap", config.memory,
        "--cpus", str(config.cpus),
        "--user", str(RUNNER_UID),
        "-v", bind,
        "--rm",
        config.image,
    ]


def remove_container(name):
    try:
        subprocess.run(["docker", "rm", "-f", name], stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as e:
        log.error("could not remove container %s: %s", name, type(e).__name__)


def reap_orphans():
    """Remove runners left by a hard-killed worker. Assumes one worker per Docker daemon."""
    try:
        found = subprocess.run(["docker", "ps", "-aq", "--filter", "name=grader-job-"],
                               stdin=subprocess.DEVNULL, capture_output=True, text=True,
                               timeout=60, check=True)
    except (OSError, subprocess.SubprocessError) as e:
        log.warning("could not look for orphaned runners: %s", type(e).__name__)
        return
    ids = found.stdout.split()
    for container_id in ids:
        remove_container(container_id)
    log.info("startup reaper removed %s orphaned runner(s)", len(ids))


def ensure_image(image, stopping=lambda: False):
    """Block until the runner image is usable, since `docker run` uses --pull=never.

    Consuming without it would fail every job into the DLQ. Only done at startup: after
    publishing a new runner image alone, restart grader-worker.
    Returns False if a stop was requested first.
    """
    delays = iter(PULL_BACKOFF)
    delay = 0
    while not stopping():
        try:
            subprocess.run(["docker", "pull", "--quiet", image], stdin=subprocess.DEVNULL,
                           capture_output=True, text=True, timeout=PULL_TIMEOUT, check=True)
            log.info("pulled runner image %s", image)
            return True
        except (OSError, subprocess.SubprocessError) as e:
            reason = str(getattr(e, "stderr", None) or type(e).__name__).strip()[-300:]
        try:
            subprocess.run(["docker", "image", "inspect", image], stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=60, check=True)
            log.warning("could not pull %s (%s), using the local copy", image, reason)
            return True
        except (OSError, subprocess.SubprocessError):
            pass
        delay = next(delays, delay)
        log.warning("runner image %s is not available (%s), not consuming, retrying in %ss",
                    image, reason, delay)
        for _ in range(delay):
            if stopping():
                break
            time.sleep(1)
    return False


def run_container(config, job_id):
    """True if the runner exited cleanly, False on timeout/crash, raises if docker itself failed."""
    name = f"grader-job-{job_id}"
    try:
        # container output is student controlled, never buffer it here
        done = subprocess.run(build_run_command(config, job_id, name), stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              timeout=config.timeout)
    except subprocess.TimeoutExpired:
        log.warning("runner %s exceeded %ss, killing", name, config.timeout)
        span_attribute("sandbox.timed_out", True)
        remove_container(name)
        return False
    except BaseException:
        remove_container(name)
        raise
    span_attribute("sandbox.exit_code", done.returncode)
    if done.returncode in DOCKER_INFRA_CODES:
        remove_container(name)
        raise RuntimeError(f"docker run failed with exit code {done.returncode}")
    if done.returncode != 0:
        log.warning("runner %s exited with code %s", name, done.returncode)
        return False
    return True


# ---------------------------------------------------------------- database

def db_connect(config):
    import mysql.connector
    return mysql.connector.connect(connection_timeout=10, **config.db)


def fetch_timestamp(config, job):
    """(row_exists, Timestamp) of the submitted row."""
    conn = db_connect(config)
    try:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT `Timestamp` FROM submitted WHERE UID=%s AND LID=%s AND QID=%s",
            (job["uid"], str(job["lid"]), str(job["qid"])),
        )
        rows = cursor.fetchall()
        return (True, rows[0][0]) if rows else (False, None)
    finally:
        conn.close()


def save_score(config, job, score, status):
    conn = db_connect(config)
    try:
        cursor = conn.cursor()
        # the Timestamp guard covers a resubmission that arrived while we were grading
        cursor.execute(
            "UPDATE submitted SET Score=%s, status=%s WHERE UID=%s AND LID=%s AND QID=%s "
            "AND (`Timestamp` IS NULL OR `Timestamp` <= %s)",
            (score, status, job["uid"], str(job["lid"]), str(job["qid"]), job["upload_time"]),
        )
        conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------- job

def process_job(config, job):
    label = f"uid={job['uid']} lid={job['lid']} qid={job['qid']}"
    exists, stored = fetch_timestamp(config, job)
    if not exists:
        log.warning("no submitted row, skipping %s", label)
        span_attribute("outcome", "skipped")
        JOBS.labels("skipped").inc()
        return
    if is_superseded(stored, job["upload_time"]):
        log.info("superseded by a newer submission, skipping %s", label)
        span_attribute("outcome", "skipped")
        JOBS.labels("skipped").inc()
        return

    job_id = uuid.uuid4().hex
    job_dir = os.path.join(config.jobs_dir, job_id)
    started = time.monotonic()
    try:
        stage_job(job, job_dir, config.files_dir)
        result = None
        with traced("sandbox_run"):
            if run_container(config, job_id):
                result = read_result(os.path.join(job_dir, "result.json"))
            score, status = compute_score(result, job["max_score"])
            span_attribute("sandbox.score", score)
        span_attribute("outcome", status)
        if status == "failed":
            reason = result["error"] if result else "no usable result"
            log.warning("grading failed %s job=%s: %r", label, job_id, (reason or "")[:300])
        save_score(config, job, score, status)
        JOBS.labels(status).inc()
        log.info("done %s job=%s status=%s score=%s seconds=%.1f",
                 label, job_id, status, score, time.monotonic() - started)
    finally:
        DURATION.observe(time.monotonic() - started)
        remove_job_dir(job_dir)


@IN_FLIGHT.track_inprogress()
def handle_delivery(config, body, attempt):
    """Run on a pool thread. Returns 'ack', 'retry' or 'dead'."""
    try:
        job = parse_message(body)
    except BadMessage as e:
        log.error("invalid message, dead-lettering: %s", e)
        with grade_span(body, {"outcome": "invalid"}):
            pass
        return "dead"
    try:
        attributes = {"uid": job["uid"], "lid": job["lid"], "qid": job["qid"], "attempt": attempt}
        with grade_span(body, attributes):
            try:
                process_job(config, job)
            except Exception:
                span_attribute("outcome", "retry" if attempt < MAX_ATTEMPTS else "error")
                raise
        return "ack"
    except Exception:
        log.exception("attempt %s/%s failed uid=%s lid=%s qid=%s",
                      attempt, MAX_ATTEMPTS, job["uid"], job["lid"], job["qid"])
    if attempt < MAX_ATTEMPTS:
        # brief pause so a short DB/daemon outage does not burn every attempt at once
        time.sleep(5 * attempt)
        return "retry"
    JOBS.labels("error").inc()
    try:
        save_score(config, job, 0.0, "failed")
    except Exception:
        log.exception("could not mark the submission failed")
    return "dead"


# ---------------------------------------------------------------- broker

class Worker:
    def __init__(self, config):
        self.config = config
        self.dlq = f"{config.queue}.dlq"
        self.pool = ThreadPoolExecutor(max_workers=config.concurrency, thread_name_prefix="grade")
        self.stopping = False
        self.in_flight = 0  # touched only by the connection thread

    def stop(self, *_):
        self.stopping = True

    def on_message(self, connection, channel, method, properties, body):
        headers = dict(properties.headers or {})
        try:
            attempt = max(1, int(headers.get(ATTEMPT_HEADER, 1)))
        except (TypeError, ValueError):
            attempt = 1
        self.in_flight += 1
        future = self.pool.submit(handle_delivery, self.config, body, attempt)

        def done(f):
            try:
                connection.add_callback_threadsafe(functools.partial(
                    self.settle, channel, method.delivery_tag, headers, attempt, body, f))
            except Exception:
                log.warning("connection lost before ack, the broker will redeliver")

        future.add_done_callback(done)

    def settle(self, channel, tag, headers, attempt, body, future):
        import pika
        if not channel.is_open:
            return
        self.in_flight -= 1
        outcome = "retry" if future.exception() else future.result()
        if outcome != "ack":
            if outcome == "retry":
                queue, next_attempt = self.config.queue, attempt + 1
            else:
                queue, next_attempt = self.dlq, attempt
            # confirmed publish: raises if the broker refuses, leaving the original unacked
            channel.basic_publish(
                exchange="", routing_key=queue, body=body, mandatory=True,
                properties=pika.BasicProperties(
                    delivery_mode=2, content_type="application/json",
                    headers={**headers, ATTEMPT_HEADER: next_attempt}),
            )
            (RETRIES if outcome == "retry" else DEAD_LETTERED).inc()
        channel.basic_ack(tag)

    def consume(self):
        """One broker session; returns after a requested stop, raises if the connection drops."""
        import pika
        connection = pika.BlockingConnection(pika.URLParameters(self.config.rabbitmq_url))
        try:
            channel = connection.channel()
            channel.queue_declare(queue=self.config.queue, durable=True)
            channel.queue_declare(queue=self.dlq, durable=True)
            channel.confirm_delivery()
            channel.basic_qos(prefetch_count=self.config.concurrency)
            self.in_flight = 0
            tag = channel.basic_consume(
                queue=self.config.queue,
                on_message_callback=lambda ch, m, p, b: self.on_message(connection, ch, m, p, b))
            log.info("consuming %s with concurrency %s", self.config.queue, self.config.concurrency)
            while not self.stopping:
                connection.process_data_events(time_limit=1)
                if not channel.is_open or not channel.consumer_tags:
                    raise RuntimeError("consumer was cancelled")
            log.info("stopping, waiting for %s job(s)", self.in_flight)
            channel.basic_cancel(tag)
            while self.in_flight > 0 and channel.is_open:
                connection.process_data_events(time_limit=1)
        finally:
            if connection.is_open:
                connection.close()

    def run(self):
        delay = 1
        while not self.stopping:
            started = time.monotonic()
            try:
                self.consume()
            except Exception as e:
                if self.stopping:
                    break
                if time.monotonic() - started > 60:
                    delay = 1
                # the message may contain the broker URL, log the type only
                log.error("broker session ended (%s), reconnecting in %ss", type(e).__name__, delay)
                for _ in range(delay):
                    if self.stopping:
                        break
                    time.sleep(1)
                delay = min(delay * 2, 30)
        self.pool.shutdown(wait=True)
        log.info("stopped")


def main():
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(threadName)s %(message)s")
    # pika logs connection parameters at INFO
    logging.getLogger("pika").setLevel(logging.CRITICAL)
    init_tracing()
    worker = Worker(Config())
    signal.signal(signal.SIGTERM, worker.stop)
    signal.signal(signal.SIGINT, worker.stop)
    try:
        start_http_server(METRICS_PORT)
    except OSError as e:
        log.warning("metrics server not started: %s", e)
    reap_orphans()
    ensure_image(worker.config.image, lambda: worker.stopping)
    # returns at once without consuming if a stop arrived while waiting
    worker.run()


if __name__ == "__main__":
    main()
