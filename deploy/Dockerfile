FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONIOENCODING=utf-8 \
    PYTHONDONTWRITEBYTECODE=1 \
    TZ=Asia/Shanghai

WORKDIR /app
ARG WITH_PG_CHECK=true
ARG WITH_ARTICLE_RAG=false
COPY requirements/qq.txt requirements/pg.txt requirements/rag.txt ./requirements/
RUN if [ "$WITH_ARTICLE_RAG" = true ]; then pip install --no-cache-dir -r requirements/rag.txt; \
    elif [ "$WITH_PG_CHECK" = true ]; then pip install --no-cache-dir -r requirements/pg.txt; \
    else pip install --no-cache-dir -r requirements/qq.txt; fi
COPY bubblepost_pet/ ./bubblepost_pet/
COPY deploy/01_init.sql ./deploy/01_init.sql
RUN groupadd --gid 10001 bubblepost \
    && useradd --uid 10001 --gid bubblepost --no-create-home bubblepost \
    && mkdir -p /app/data \
    && chown -R bubblepost:bubblepost /app

USER 10001:10001
VOLUME ["/app/data"]
EXPOSE 5800 5700
CMD ["python", "-m", "bubblepost_pet"]
