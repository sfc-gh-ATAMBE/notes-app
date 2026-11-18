# Meeting Notes + Slack bot for SPCS (linux/amd64). Recording/transcription stay on the Mac.
FROM python:3.11-slim
WORKDIR /app
COPY deploy/requirements-spcs.txt /app/requirements.txt
RUN pip install --no-cache-dir -r requirements.txt
COPY mn /app/mn
COPY deploy/entrypoint.sh /app/entrypoint.sh
ENV MN_RUNTIME=spcs MN_BIND_HOST=0.0.0.0 PYTHONUNBUFFERED=1 HOME=/data
# /data is a block-storage volume (see service.yaml) holding ~/MeetingNotes, restored from the stage backup.
VOLUME /data
EXPOSE 8765
ENTRYPOINT ["/bin/bash", "/app/entrypoint.sh"]
