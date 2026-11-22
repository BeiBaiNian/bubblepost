FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONIOENCODING=utf-8 \
    PYTHONDONTWRITEBYTECODE=1 \
    TZ=Asia/Shanghai

WORKDIR /app
COPY requirements-qq.txt ./
RUN pip install --no-cache-dir -r requirements-qq.txt
COPY bubblepost_pet/ ./bubblepost_pet/
RUN groupadd --gid 10001 bubblepost \
    && useradd --uid 10001 --gid bubblepost --no-create-home bubblepost \
    && mkdir -p /app/data \
    && chown -R bubblepost:bubblepost /app

USER 10001:10001
VOLUME ["/app/data"]
EXPOSE 5800 5700
CMD ["python", "-m", "bubblepost_pet"]
