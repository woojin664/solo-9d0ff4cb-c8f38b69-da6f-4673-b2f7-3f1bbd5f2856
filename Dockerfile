FROM python:3.11-slim

# No third-party dependencies: everything here is the standard library.
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONPATH=/app

RUN useradd --create-home --uid 10001 preview \
    && mkdir -p /app /data && chown preview:preview /data

WORKDIR /app
COPY app/ /app/
RUN chown -R preview:preview /app

USER preview
VOLUME ["/data"]
EXPOSE 8080

# One container, four independent processes (runner / manager / web / foreign)
# supervised by supervisor.py.  Preview HTTP servers are grandchildren of
# supervisor and live in their own sessions.
CMD ["python", "-I", "/app/supervisor.py"]
