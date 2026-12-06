# The runner needs the Docker CLI/SDK to drive sibling sandbox containers via
# the host socket mounted at deploy time (custom_docker_run_options -v).
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1

COPY requirements.txt /srv/requirements.txt
RUN pip install --no-cache-dir -r /srv/requirements.txt

COPY app/app.py /srv/app.py

# Non-root: the socket talks to the host docker daemon over an HTTP API and
# needs no root in THIS container; the sibling sandboxes run as uid 1000.
RUN useradd --uid 1000 --create-home runner && chown -R runner:runner /srv
USER runner
WORKDIR /srv

EXPOSE 8000
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8000"]
