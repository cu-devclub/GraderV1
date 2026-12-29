FROM python:3.13

ENV PYTHONUNBUFFERED=1
# headless matplotlib, never needs a display
ENV MPLBACKEND=Agg

WORKDIR /app

COPY requirements.txt requirements.txt

RUN pip install --upgrade setuptools && pip install -r requirements.txt

COPY grader.py run_job.py ./

# run as non-root; the worker prepares ownership of the /work bind mount
RUN useradd --system --create-home --uid 10001 grader

USER grader

# build the matplotlib font cache now, not inside every fresh container
RUN python -c "import matplotlib.pyplot"

ENTRYPOINT ["python", "/app/run_job.py"]
