FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1
# the host daemon is only reachable through the restricted socket proxy
ENV DOCKER_HOST=tcp://docker-socket-proxy:2375

WORKDIR /app

# client only, no daemon
COPY --from=docker:29-cli /usr/local/bin/docker /usr/local/bin/docker

COPY requirements.txt requirements.txt

RUN pip install --no-cache-dir -r requirements.txt

COPY worker.py .

# same uid as the api and the runner: job files need no chown.
# The host directory mounted at /jobs must be owned by (or writable for) uid 10001.
RUN useradd --system --create-home --uid 10001 grader

USER grader

CMD ["python", "worker.py"]
