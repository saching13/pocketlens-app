# Finance MCP server. Build context: finance-backend/mcp-server/
FROM python:3.12-alpine AS build
COPY requirements.txt .
RUN pip install --no-cache-dir --no-compile --target /deps -r requirements.txt \
 && rm -rf /deps/bin \
 && find /deps -type d \( -name tests -o -name test \) -prune -exec rm -rf {} +

FROM python:3.12-alpine
# tzdata: "today" must follow TZ. pip is not needed once the packages are copied in.
RUN apk add --no-cache tzdata \
 && rm -rf /usr/local/lib/python3.12/site-packages/pip* /usr/local/lib/python3.12/ensurepip \
           /usr/local/bin/pip* \
 && adduser -D -H -u 10001 app \
 && mkdir /data && chown app /data && chmod 700 /data
ENV PYTHONPATH=/deps PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 TZ=UTC
WORKDIR /app
COPY --from=build /deps /deps
COPY *.py ./
COPY templates ./templates
USER app
VOLUME /data
EXPOSE 8000
HEALTHCHECK --interval=60s --timeout=5s --start-period=20s \
  CMD wget -q -O /dev/null http://127.0.0.1:8000/health || exit 1
CMD ["python", "server.py"]
