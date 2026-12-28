FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 TZ=UTC
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY astra/ astra/
USER 10001:10001
ENTRYPOINT ["python", "-m", "astra"]
CMD ["run"]
