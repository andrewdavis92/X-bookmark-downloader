FROM python:3.13-slim

WORKDIR /app
COPY setup.py README.md ./
COPY src ./src
RUN pip install --no-cache-dir ".[onepassword]"

ENV PYTHONUNBUFFERED=1 \
    HOME=/tmp \
    BOOKMARK_DOWNLOADER_PATHS_DOWNLOADS_DIRECTORY=/downloads \
    BOOKMARK_DOWNLOADER_PATHS_LOGS_DIRECTORY=/state

# docker-compose.yml replaces this with the user that owns the NAS folder
USER 1000:1000

ENTRYPOINT ["bookmark-downloader"]
CMD ["serve"]
