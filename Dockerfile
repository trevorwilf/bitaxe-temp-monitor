# Use a supported, compact Python runtime for the headless controller.
FROM python:3.12-alpine

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    BITAXE_CONFIG_FILE=/data/config.json \
    BITAXE_LOGS_DIR=/data/logs

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# Keep this explicit so runtime configuration, logs, tests, and desktop-only
# dependencies cannot accidentally become part of the image.
COPY autotune.py capabilities.py config.py environment.py hardened_profiles.py ./
COPY headless.py hypertune.py live_limits.py notifications.py recovery.py run_logging.py ./
COPY timing_margin.py safety_governor.py performance.py silicon.py cpu_voltage_scaling_safeguards.csv ./
COPY recovery_planner.py recovery_routes.py profile_tiers.py rapid_ramp.py handoff.py tuning_report.py ./
COPY templates ./templates
COPY static ./static

EXPOSE 5050
VOLUME ["/data"]

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:5050/api/autotune/status', timeout=3)" || exit 1

# A single worker is intentional: the process also owns one set of background
# monitoring/tuning threads, while threads handle concurrent UI requests.
# Its heartbeat file stays in memory. On disk, a stalled storage pool would freeze the
# web API, and after --timeout seconds gunicorn would kill a healthy controller.
CMD ["gunicorn", "--workers", "1", "--worker-tmp-dir", "/dev/shm", "--threads", "8", "--bind", "0.0.0.0:5050", "--timeout", "60", "--graceful-timeout", "30", "--access-logfile", "-", "--error-logfile", "-", "headless:create_app()"]
