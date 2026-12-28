FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 ASTRA_DATA=/data TZ=UTC
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && mkdir /data && chown 10001:10001 /data
COPY astra/ astra/
USER 10001:10001
ENTRYPOINT ["python", "-m", "astra"]
CMD ["run"]
