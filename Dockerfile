FROM python:3.12-slim
WORKDIR /app
RUN mkdir /data && chown 10001:10001 /data
COPY cloudpulse.py index.html ./
COPY triage/ ./triage/
USER 10001:10001
ENV PYTHONUNBUFFERED=1
EXPOSE 8080
CMD ["python", "cloudpulse.py", "--host", "0.0.0.0", "--db", "/data/cloudpulse.sqlite3"]
