FROM alpine:latest

ENV PYTHONUNBUFFERED=1 \
    TZ=Asia/Shanghai \
    DATA_DIR=/data \
    PORT=7788

WORKDIR /app

RUN sed -i 's|dl-cdn.alpinelinux.org|mirrors.aliyun.com|g' /etc/apk/repositories \
 && apk add --no-cache python3 py3-pip tzdata \
 && cp /usr/share/zoneinfo/Asia/Shanghai /etc/localtime \
 && echo "Asia/Shanghai" > /etc/timezone \
 && pip install --no-cache-dir --break-system-packages \
        -i https://mirrors.aliyun.com/pypi/simple/ \
        --trusted-host mirrors.aliyun.com \
        flask==3.0.3 requests==2.32.3 \
 && rm -rf /root/.cache

COPY server.py run.py /app/
COPY templates/ /app/templates/

RUN mkdir -p /data

EXPOSE 7788

CMD ["python3", "run.py"]
